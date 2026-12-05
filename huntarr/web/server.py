"""HTTP server + request context. stdlib only, threaded, bounded concurrency.

Hardened for internet exposure behind a reverse proxy:
  * Short idle/header timeout, per-request concurrency cap, total and per-IP
    connection caps (idle sockets cannot starve service) + queue size 32
  * HTTP/1.1 keep-alive safety (close_connection on invalid/oversize body,
    truncated stream, or a response sent with the body unread)
  * Body read only after authentication + authorization (public routes aside)
  * Optional Host allowlist (HUNTARR_ALLOWED_HOSTS), checked before routing
  * Trusted-proxy-aware right-to-left X-Forwarded-For + HTTPS / HSTS
  * Constant-time HUNTARR_UI_TOKEN with IP lockout and query-token log redaction
  * Strict CSRF validation (Sec-Fetch-Site, scheme+host Origin, JSON Content-Type,
    fail-closed on cookie POSTs missing origin headers, login/setup covered)
  * must_change_pw blocks ALL non-auth GET & POST routes
  * Symlink-confined static file serving + RFC-compliant Range 200/206/416
"""
from __future__ import annotations

import hashlib
import hmac
import io
import ipaddress
import json
import logging
import mimetypes
import os
import re
import socket
import sqlite3
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from huntarr import auth as authmod, domain
from huntarr.auth import Auth, Principal
from huntarr.config import HuntarrConfig
from huntarr.web import router
from huntarr.web.context import Ctx, Response, _content_disposition, _json_default

log = logging.getLogger("huntarr.webui")

STATIC_DIR = Path(__file__).parent / "static"
_ETAGS: dict[str, tuple[int, str]] = {}
_ETAGS_LOCK = threading.Lock()

_MAX_BODY_BYTES = 1_048_576
_IDLE_TIMEOUT_S = 10.0          # whole request line + headers (incl. keep-alive idle)
_SOCKET_TIMEOUT_S = 30.0        # whole body read; each response write
_LINGER_S = 2.0                 # draining a refused body before closing
_MAX_INFLIGHT = 64              # requests being handled at once
_MAX_INFLIGHT_PER_IP = 16
_MAX_CONNECTIONS = 256          # open sockets, idle keep-alive included
_MAX_CONNECTIONS_PER_IP = 32    # per-IP caps key on the TCP peer: a proxy is one peer
_MAX_FORWARDER_NOTES = 16       # untrusted peers warned about for sending X-Forwarded-*
_FORWARDED_HEADERS = ("X-Forwarded-For", "X-Forwarded-Proto", "X-Forwarded-Host")
_MUST_CHANGE_ALLOW = frozenset({
    "/api/auth/me",
    "/api/auth/password",
    "/api/auth/logout",
})
# Only calendar feeds and browser-initiated file downloads may authenticate via ?token=
_QUERY_TOKEN_PATHS = frozenset({
    "/calendar.ics",
    "/api/downloads/file",
    "/api/dl/track",
})
_TOKEN_REDACT_RE = re.compile(r"([?&]token=)[^&\s]*", re.IGNORECASE)

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data: https:; "
        "style-src 'self' 'unsafe-inline'; "
        "frame-ancestors 'none'; base-uri 'self'"
    ),
}


def _sanitize_path(raw: str) -> str:
    return _TOKEN_REDACT_RE.sub(r"\1***", raw or "")


def _norm_host(netloc: str, scheme: str) -> str:
    h = (netloc or "").strip().lower()
    if not h:
        return ""
    default_port = ":443" if scheme == "https" else ":80" if scheme == "http" else ""
    if default_port and h.endswith(default_port):
        prefix = h[: -len(default_port)]
        if prefix and (":" not in prefix or prefix.endswith("]")):
            return prefix
    return h


def _parse_ip(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip = ipaddress.ip_address((raw or "").strip())
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


def _ip_in_nets(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None,
    nets: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
) -> bool:
    if ip is None:
        return False
    return any(ip in net for net in nets)


def _split_host_port(raw: str) -> tuple[str, str]:
    """``"Host.Example.:8080"`` → ``("host.example", "8080")``;
    ``"[::1]:80"`` → ``("::1", "80")``; a bare IPv6 literal has no port."""
    h = raw.strip().lower()
    if h.startswith("["):
        host, _, rest = h[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
    else:
        host, sep, port = h.rpartition(":")
        if not sep or ":" in host:
            host, port = h, ""
    return host.rstrip("."), port


def _host_allowed(raw_host: str, allowed: tuple[str, ...]) -> bool:
    """An entry without a port admits any port; with one, only that port."""
    host, port = _split_host_port(raw_host)
    for entry in allowed:
        a_host, a_port = _split_host_port(entry)
        if host == a_host and (not a_port or a_port == port):
            return True
    return False


class _DeadlineReader(io.RawIOBase):
    """A socket's read side with a deadline for a whole phase (headers, body).

    A socket timeout bounds each recv(), so a peer trickling one byte at a time
    never trips it; this bounds the phase as a whole. The socket's own timeout,
    which bounds writes, is left as found.
    """

    def __init__(self, sock: socket.socket):
        self._sock = sock
        self._deadline = 0.0

    def start_phase(self, seconds: float) -> None:
        self._deadline = time.monotonic() + seconds

    def readable(self) -> bool:
        return True

    def readinto(self, buf) -> int:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("read deadline passed")
        write_timeout = self._sock.gettimeout()
        self._sock.settimeout(left)
        try:
            return self._sock.recv_into(buf)
        finally:
            self._sock.settimeout(write_timeout)


class _RequestReader(io.BufferedReader):
    """Buffered request input that notes a bare CR in any line it reads.

    Lines are the request line and headers (bodies are read with ``read``).
    Python's header parser takes a bare CR as a line break where a proxy in
    front may not, so the two would see different headers.
    """

    bare_cr = False

    def readline(self, size: int | None = -1) -> bytes:
        line = super().readline(size)
        end = 2 if line.endswith(b"\r\n") else 1 if line.endswith(b"\n") else 0
        if b"\r" in line[: len(line) - end]:
            self.bare_cr = True
        return line


class _BodyError(Exception):
    def __init__(self, code: int, msg: str, close: bool = False):
        super().__init__(msg)
        self.code = code
        self.msg = msg
        self.close = close


class _Handler(BaseHTTPRequestHandler):
    server_version = "huntarr"
    protocol_version = "HTTP/1.1"
    _unread_body = 0  # declared Content-Length not yet consumed for this request
    _continue_due = False  # client awaits "100 Continue" before sending the body

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(_SOCKET_TIMEOUT_S)  # each write
        self.rfile.close()
        self._reader = _DeadlineReader(self.connection)
        self.rfile = _RequestReader(self._reader)

    def handle_one_request(self) -> None:
        # The request line and headers must all arrive within the idle timeout,
        # so silent and slowloris sockets are dropped before a request counts.
        self._reader.start_phase(_IDLE_TIMEOUT_S)
        self._continue_due = False
        self.rfile.bare_cr = False
        super().handle_one_request()
        if self._unread_body:
            self._linger()

    def handle_expect_100(self) -> bool:
        self._continue_due = True  # sent by _read_body, once the body is wanted
        return True

    def _dispatch(self, method: str) -> None:
        """Run one parsed request within the server's in-flight caps."""
        self._reader.start_phase(_SOCKET_TIMEOUT_S)  # for the body, if it is read
        try:
            self._unread_body = self._validate_framing(method)
        except _BodyError as exc:
            self.close_connection = True
            self._write(Ctx.error(exc.code, exc.msg))
            return
        peer = self.client_address[0]
        if not self.server.inflight.admit(peer):
            self.close_connection = True
            self._write(Ctx.error(503, "server overloaded"))
            return
        try:
            self._handle(method)
        finally:
            self.server.inflight.release(peer)

    def _linger(self) -> None:
        """Swallow, unparsed, the body of a request refused without reading it.

        Closing a socket with unread input resets the connection, which can
        destroy the response before the client reads it.
        """
        try:
            self.connection.shutdown(socket.SHUT_WR)
            self._reader.start_phase(_LINGER_S)
            self.rfile.read(self._unread_body)
        except OSError:
            pass
        self._unread_body = 0

    def log_message(self, fmt: str, *args: Any) -> None:
        try:
            msg = fmt % args if args else fmt
        except Exception:                             # noqa: BLE001
            msg = f"{fmt} {args!r}"
        log.debug("ui: %s", _sanitize_path(msg))

    # ---- identity / proxy --------------------------------------------------

    def _peer_trusted(self, cfg: HuntarrConfig) -> tuple[str, bool]:
        peer_raw = (self.client_address[0] if self.client_address else "").strip()
        peer_ip = _parse_ip(peer_raw)
        return peer_raw, _ip_in_nets(peer_ip, cfg.trusted_proxies)

    def _forwarded(self, name: str) -> list[str]:
        """Header *name*'s comma-separated values across all its lines, in order
        (a proxy may append a line of its own instead of extending the last)."""
        return [
            v.strip()
            for line in self.headers.get_all(name) or []
            for v in line.split(",")
            if v.strip()
        ]

    def _client_ip(self, cfg: HuntarrConfig) -> str:
        peer_raw, trusted = self._peer_trusted(cfg)
        if not trusted:
            return peer_raw[:64]
        for hop in reversed(self._forwarded("X-Forwarded-For")):
            parsed = _parse_ip(hop)
            if parsed is None:
                break  # an unparsable hop: nothing to its left can be trusted
            if not _ip_in_nets(parsed, cfg.trusted_proxies):
                return str(parsed)[:64]
        return peer_raw[:64]

    def _is_https(self, cfg: HuntarrConfig) -> bool:
        if isinstance(getattr(self, "connection", None), ssl.SSLSocket):
            return True
        _peer_raw, trusted = self._peer_trusted(cfg)
        if not trusted:
            return False
        return next(iter(self._forwarded("X-Forwarded-Proto")), "").lower() == "https"

    def _hosts_allowed(self, allowed: tuple[str, ...], trusted_peer: bool) -> bool:
        """Every host the request names must be allowed: its one Host header
        and, from a trusted proxy, each X-Forwarded-Host value."""
        hosts = list(self.headers.get_all("Host") or [])
        if len(hosts) != 1:
            return False
        if trusted_peer:
            hosts.extend(self._forwarded("X-Forwarded-Host"))
        return all(_host_allowed(h, allowed) for h in hosts)

    def _effective_host(self, trusted_peer: bool) -> str:
        """The host the client addressed: a trusted proxy's X-Forwarded-Host, else Host."""
        if trusted_peer:
            xfh = next(iter(self._forwarded("X-Forwarded-Host")), "")
            if xfh:
                return xfh
        return (self.headers.get("Host") or "").strip()

    def _token_supplied(
        self, method: str, path: str, query: dict[str, list[str]]
    ) -> str:
        supplied = (
            self.headers.get("X-Huntarr-Token", "")
            or self.headers.get("X-Hunter-Token", "")
        )
        if supplied:
            return supplied
        if method in ("GET", "HEAD") and path in _QUERY_TOKEN_PATHS:
            return query.get("token", [""])[0]
        return ""

    def _principal(
        self,
        cfg: HuntarrConfig,
        method: str,
        path: str,
        query: dict[str, list[str]],
        ip: str,
        auth: Auth,
    ) -> tuple[Principal | None, bool]:
        """Returns ``(principal, token_locked_out)``."""
        tok = self._token_supplied(method, path, query)
        if tok:
            if authmod.reserve_token_attempt(ip):
                return None, True
            if cfg.ui_token and hmac.compare_digest(
                tok.encode("utf-8"), cfg.ui_token.encode("utf-8")
            ):
                authmod.clear_token_failure(ip)
                return authmod.token_principal(), False
            return None, False

        cookies = authmod.parse_cookies(self.headers.get("Cookie", ""))
        raw = cookies.get(authmod.SESSION_COOKIE, "") or cookies.get("hunter_session", "")
        if raw:
            return auth.principal_for_token(raw, ip=ip, lifetime=cfg.session_lifetime), False
        return None, False

    def _same_origin(
        self,
        *,
        is_https: bool,
        trusted_peer: bool = False,
        allow_absent_headers: bool = False,
    ) -> bool:
        expected_scheme = "https" if is_https else "http"
        host = _norm_host(self._effective_host(trusted_peer), expected_scheme)

        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs not in ("same-origin", "none"):
            return False

        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            parsed = urlparse(origin)
            ps = parsed.scheme.lower()
            return (
                ps == expected_scheme
                and bool(host)
                and _norm_host(parsed.netloc, ps) == host
            )

        referer = (self.headers.get("Referer") or "").strip()
        if referer:
            parsed = urlparse(referer)
            ps = parsed.scheme.lower()
            return (
                ps == expected_scheme
                and bool(host)
                and _norm_host(parsed.netloc, ps) == host
            )

        if sfs in ("same-origin", "none"):
            return True
        return allow_absent_headers

    # ---- plumbing ----------------------------------------------------------

    def _write(self, resp: Response, *, is_https: bool = False) -> None:
        if self._unread_body:
            # The declared body is still on the wire; the stream can't be reused.
            self.close_connection = True
        self.send_response(resp.code)
        self.send_header("Content-Type", resp.ctype)
        self.send_header(
            "Content-Length",
            str(resp.length if resp.stream is not None else len(resp.body)),
        )
        if "Cache-Control" not in resp.headers:
            self.send_header("Cache-Control", "no-store")
        for k, v in _SECURITY_HEADERS.items():
            self.send_header(k, v)
        if is_https:
            self.send_header(
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains",
            )
        for k, v in resp.headers.items():
            self.send_header(k, v)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command == "HEAD":
            close = getattr(resp.stream, "close", None)
            if close:
                close()
            return
        if resp.stream is None:
            self.wfile.write(resp.body)
            return
        sent = 0
        try:
            for chunk in resp.stream:
                self.wfile.write(chunk)
                sent += len(chunk)
            if sent != resp.length:
                self.close_connection = True
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True
        finally:
            close = getattr(resp.stream, "close", None)
            if close:
                close()

    def _validate_framing(self, method: str) -> int:
        # A header block the parser had to guess at (bare CR, a line without a
        # colon) may frame differently in a proxy in front: refuse it.
        if self.rfile.bare_cr or self.headers.defects:
            raise _BodyError(400, "malformed request headers", close=True)
        te_vals = [
            v.strip() for v in self.headers.get_all("Transfer-Encoding", []) if v.strip()
        ]
        if te_vals:
            raise _BodyError(411, "Transfer-Encoding not supported", close=True)

        cl_vals = [v.strip() for v in self.headers.get_all("Content-Length", [])]
        if len(cl_vals) > 1:
            raise _BodyError(400, "multiple Content-Length headers", close=True)
        if not cl_vals or not cl_vals[0]:
            return 0
        # Digits only: int() would also take "+5", "1_0" and non-ASCII digits,
        # which a proxy in front may frame differently.
        if not (cl_vals[0].isascii() and cl_vals[0].isdigit()):
            raise _BodyError(400, "invalid Content-Length", close=True)
        length = int(cl_vals[0])
        if method not in ("POST", "PUT", "PATCH"):
            if length > 0:
                raise _BodyError(400, f"{method} body not supported", close=True)
            return 0
        if length > _MAX_BODY_BYTES:
            raise _BodyError(413, "request body too large", close=True)
        return length

    def _read_body(self, method: str) -> dict[str, Any]:
        """Consume and parse the body ``_validate_framing`` admitted."""
        length = self._unread_body
        if length == 0:
            return {}

        if method == "POST":
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                raise _BodyError(
                    415, "Content-Type must be application/json", close=True
                )

        if self._continue_due:
            self._continue_due = False
            self.send_response_only(100)
            self.end_headers()
        try:
            raw = self.rfile.read(length)
        except TimeoutError as exc:
            raise _BodyError(408, "request body timed out", close=True) from exc
        finally:
            self._unread_body = 0  # read, or the stream is abandoned: never drain it
        if len(raw) != length:
            raise _BodyError(400, "incomplete request body", close=True)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _BodyError(400, "invalid JSON body") from exc
        return data if isinstance(data, dict) else {"_": data}

    def _handle(self, method: str) -> None:
        cfg = HuntarrConfig.from_env()
        is_https = False
        try:
            is_https = self._is_https(cfg)
            peer_raw, trusted_peer = self._peer_trusted(cfg)
            if not trusted_peer and any(map(self.headers.get, _FORWARDED_HEADERS)):
                self.server.note_untrusted_forwarder(peer_raw)
            url = urlparse(self.path)
            path, query = url.path, parse_qs(url.query)
            # The body (framing checked in _dispatch) is read once the caller is authorized.
            if cfg.allowed_hosts and not self._hosts_allowed(
                cfg.allowed_hosts, trusted_peer
            ):
                return self._write(Ctx.error(400, "unknown host"), is_https=is_https)

            is_static_path = (
                path == "/healthz"
                or path == "/"
                or path == "/index.html"
                or path.startswith("/static/")
            )
            if method == "OPTIONS":
                allowed = router.allowed_methods(path)
                if is_static_path:
                    allowed = sorted(set(allowed) | {"GET", "HEAD"})
                if not allowed:
                    return self._write(Ctx.error(404, "not found"), is_https=is_https)
                return self._write(
                    Response(204, b"", "text/plain", {"Allow": ", ".join(allowed)}),
                    is_https=is_https,
                )
            if is_static_path:
                if method != "GET":
                    return self._write(
                        Ctx.json(
                            405,
                            {"error": "method not allowed"},
                            {"Allow": "GET, HEAD"},
                        ),
                        is_https=is_https,
                    )
                if path == "/healthz":
                    return self._write(Ctx.json(200, {"ok": True}), is_https=is_https)
                if path == "/" or path == "/index.html":
                    return self._write(
                        self._static("index.html", shell=True), is_https=is_https
                    )
                return self._write(
                    self._static(path[len("/static/"):]), is_https=is_https
                )

            hit = router.resolve(method, path)
            if hit is None:
                allowed = router.allowed_methods(path)
                if allowed:
                    return self._write(
                        Ctx.json(
                            405,
                            {"error": "method not allowed"},
                            {"Allow": ", ".join(allowed)},
                        ),
                        is_https=is_https,
                    )
                return self._write(Ctx.error(404, "not found"), is_https=is_https)
            fn, perm = hit
            ip = self._client_ip(cfg)
            with Auth(cfg.state_db) as auth:
                user, tok_locked = self._principal(cfg, method, path, query, ip, auth)
                if tok_locked:
                    return self._write(
                        Ctx.error(429, "too many invalid token attempts"),
                        is_https=is_https,
                    )
                setup = auth.setup_required
                has_cookie = bool(
                    authmod.parse_cookies(self.headers.get("Cookie", "")).get(
                        authmod.SESSION_COOKIE
                    )
                )
                if method == "POST" and (
                    (user is not None and user.via == "cookie")
                    or path in ("/api/auth/login", "/api/auth/setup")
                ):
                    allow_absent = (
                        user is None
                        and not has_cookie
                        and path in ("/api/auth/login", "/api/auth/setup")
                    )
                    if not self._same_origin(
                        is_https=is_https,
                        trusted_peer=trusted_peer,
                        allow_absent_headers=allow_absent,
                    ):
                        auth.audit(
                            user,
                            f"{method} {path}",
                            "",
                            "cross-origin refused",
                            ip,
                            ok=False,
                        )
                        return self._write(
                            Ctx.error(403, "cross-origin request refused"),
                            is_https=is_https,
                        )
                if not perm.is_public:
                    if setup:
                        return self._write(
                            Ctx.json(
                                401,
                                {"error": "setup required", "setup_required": True},
                            ),
                            is_https=is_https,
                        )
                    if user is None:
                        return self._write(
                            Ctx.json(
                                401,
                                {"error": "sign in required", "setup_required": False},
                            ),
                            is_https=is_https,
                        )
                    if not user.can(perm.role):
                        auth.audit(
                            user,
                            f"{method} {path}",
                            "",
                            f"needs {perm.role}",
                            ip,
                            ok=False,
                        )
                        return self._write(
                            Ctx.error(
                                403,
                                f"this action needs the {perm.role} role"
                                f" (you are {user.role})",
                                role=user.role,
                                needs=perm.role,
                            ),
                            is_https=is_https,
                        )
                    if user.must_change_pw and path not in _MUST_CHANGE_ALLOW:
                        return self._write(
                            Ctx.error(
                                403,
                                "password change required",
                                must_change_pw=True,
                            ),
                            is_https=is_https,
                        )

            body = self._read_body(method)
            ctx = Ctx(
                self,
                cfg,
                method,
                path,
                query,
                body,
                user,
                ip,
                is_https=is_https,
            )
            resp = fn(ctx)
            if not isinstance(resp, Response):
                resp = Ctx.json(
                    200, resp if resp is not None else {"ok": True}
                )
            if perm.audit and 200 <= resp.code < 300 and user is not None:
                try:
                    with Auth(cfg.state_db) as auth:
                        auth.audit(
                            user,
                            f"{method} {path}",
                            authmod.target_of(body),
                            authmod.summarize_body(body),
                            ip,
                            ok=True,
                        )
                except (sqlite3.Error, OSError):
                    # Auth.audit absorbs write failures; this is the store failing
                    # to open. The action already happened: a 500 would invite a retry.
                    log.exception("audit store unavailable for %s %s", method, path)
            self._write(resp, is_https=is_https)
        except _BodyError as exc:
            if exc.close:
                self.close_connection = True
            self._write(Ctx.error(exc.code, exc.msg), is_https=is_https)
        except Exception:                             # noqa: BLE001
            log.exception("%s %s failed", method, _sanitize_path(self.path))
            self.close_connection = True  # the request's stream state is unknown
            try:
                self._write(
                    Ctx.error(500, "internal server error"),
                    is_https=is_https,
                )
            except Exception:                         # noqa: BLE001
                self.close_connection = True

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_HEAD(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_OPTIONS(self) -> None:
        self._dispatch("OPTIONS")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    # ---- static -------------------------------------------------------------

    def _static(self, rel: str, shell: bool = False) -> Response:
        if "\x00" in rel:
            return Ctx.error(404, "not found")
        rel_norm = os.path.normpath(rel).lstrip("/")
        if rel_norm.startswith(".."):
            return Ctx.error(404, "not found")
        p = domain.resolve_under(STATIC_DIR, STATIC_DIR / rel_norm)
        if p is None or not p.is_file():
            return Ctx.error(404, "not found")
        try:
            st = p.stat()
        except OSError:
            return Ctx.error(404, "not found")
        ver = ""
        if shell:
            from huntarr import __version__

            ver = __version__
        etag_key = f"{rel_norm}:shell:{ver}" if shell else rel_norm
        with _ETAGS_LOCK:
            cached = _ETAGS.get(etag_key)
            if cached and cached[0] == st.st_mtime_ns:
                etag = cached[1]
            else:
                etag = (
                    '"'
                    + hashlib.md5(
                        f"{st.st_mtime_ns}:{st.st_size}:{ver}".encode(),
                        usedforsecurity=False,
                    ).hexdigest()[:16]
                    + '"'
                )
                _ETAGS[etag_key] = (st.st_mtime_ns, etag)
        if self.headers.get("If-None-Match") == etag:
            return Response(
                304, b"", "text/plain", {"ETag": etag, "Cache-Control": "no-cache"}
            )
        ctype = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
        if p.suffix == ".js":
            ctype = "text/javascript"
        body = p.read_bytes()
        if shell:
            body = body.replace(b"{{VERSION}}", ver.encode())
        return Response(
            200,
            body,
            f"{ctype}; charset=utf-8" if ctype.startswith("text/") else ctype,
            {"ETag": etag, "Cache-Control": "no-cache"},
        )


class _Admission:
    """Admission control with a total cap and a per-peer cap.

    ``_Server`` holds one for open sockets (accept to close, idle keep-alive
    included) and one for requests in flight, so no single peer can hold every
    handler thread or every request slot.
    """

    def __init__(self, total: int, per_ip: int):
        self._total = total
        self._per_ip = per_ip
        self._lock = threading.Lock()
        self._open = 0
        self._by_ip: dict[str, int] = {}

    def admit(self, ip: str) -> bool:
        with self._lock:
            n = self._by_ip.get(ip, 0)
            if self._open >= self._total or n >= self._per_ip:
                return False
            self._open += 1
            self._by_ip[ip] = n + 1
            return True

    def release(self, ip: str) -> None:
        with self._lock:
            self._open -= 1
            n = self._by_ip[ip] - 1
            if n:
                self._by_ip[ip] = n
            else:
                del self._by_ip[ip]


class _Server(ThreadingHTTPServer):
    request_queue_size = 32
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], RequestHandlerClass):
        self.inflight = _Admission(_MAX_INFLIGHT, _MAX_INFLIGHT_PER_IP)
        self.connections = _Admission(_MAX_CONNECTIONS, _MAX_CONNECTIONS_PER_IP)
        self._untrusted_forwarders: set[str] = set()
        self._untrusted_forwarders_lock = threading.Lock()
        super().__init__(server_address, RequestHandlerClass)

    def note_untrusted_forwarder(self, peer: str) -> None:
        """Say, once per peer (for the first few), that its X-Forwarded-* headers
        are ignored: a reverse proxy missing from HUNTARR_TRUSTED_PROXIES
        otherwise only shows up as refused HTTPS sign-ins."""
        with self._untrusted_forwarders_lock:
            if (
                peer in self._untrusted_forwarders
                or len(self._untrusted_forwarders) >= _MAX_FORWARDER_NOTES
            ):
                return
            self._untrusted_forwarders.add(peer)
        log.warning(
            "ignoring X-Forwarded-* headers from %s: it is not in HUNTARR_TRUSTED_PROXIES."
            " If it is your reverse proxy, add it there (until then HTTPS sign-ins"
            " through it are refused as cross-origin)",
            peer[:64],
        )

    def process_request(self, request, client_address) -> None:
        peer = client_address[0]
        if not self.connections.admit(peer):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: 29\r\n"
                    b"Connection: close\r\n\r\n"
                    b'{"error":"server overloaded"}'
                )
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.connections.release(peer)
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release(client_address[0])


def start_ui(
    cfg: HuntarrConfig, *, host: str = "0.0.0.0", port: int | None = None
) -> ThreadingHTTPServer | None:
    """Launch the UI server on a daemon thread and return its handle."""
    bind_port = cfg.ui_port if port is None else port
    if bind_port is None or (port is None and not cfg.ui_port):
        return None
    from huntarr.web import routes  # noqa: F401
    try:
        server = _Server((host, bind_port), _Handler)
    except OSError as exc:
        log.error("webui failed to bind :%d — %s (UI disabled)", bind_port, exc)
        return None
    threading.Thread(
        target=server.serve_forever, name="webui", daemon=True
    ).start()
    try:
        with Auth(cfg.state_db) as a:
            n_users = a.user_count()
    except Exception as exc:                          # noqa: BLE001
        log.warning("auth store unavailable: %s", exc)
        n_users = -1
    actual_port = server.server_address[1]
    log.info(
        "webui listening on :%d (%d routes, %d users, api token %s)",
        actual_port,
        len(router.routes()),
        n_users,
        "set" if cfg.ui_token else "not set",
    )
    setup_token = authmod.SetupToken(cfg.state_dir)
    if n_users == 0:
        try:
            token = setup_token.issue()
        except OSError as exc:
            log.error(
                "no users yet, and the setup token could not be written to %s"
                " (%s) — first-run setup is unavailable until it can be",
                setup_token.path,
                exc,
            )
        else:
            log.warning(
                "no users yet — the UI is in SETUP mode. Open port %d and create"
                " the admin account with this one-time setup token: %s"
                " (also in %s; valid until setup completes)",
                actual_port,
                token,
                setup_token.path,
            )
    elif n_users > 0:
        setup_token.discard()
    return server


__all__ = ["Ctx", "Response", "STATIC_DIR", "start_ui"]
