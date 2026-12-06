"""HTTP server + request context. stdlib only, threaded, bounded concurrency.

Hardened for internet exposure behind a reverse proxy:
  * Short idle/header timeout; request line, header lines and header block
    bounded (414/431); total and per-peer connection caps (a trusted proxy
    counts toward the total only), per-client request slots, global caps
    on handlers running at once and on refusals draining unread input
    (web/admission.py) + queue size 32
  * HTTP/1.1 keep-alive safety (close_connection on invalid/oversize body,
    truncated stream, or a response sent with the body unread; web/framing.py)
  * Body read only after authentication + authorization (public routes aside)
  * Optional Host allowlist (HUNTARR_ALLOWED_HOSTS), checked before routing
  * Trusted-proxy-aware right-to-left X-Forwarded-For + HTTPS / HSTS
    (web/identity.py, resolved once per request)
  * Constant-time HUNTARR_UI_TOKEN with per-client lockout (and one for all
    clients while the token is under 32 characters) and query-token log redaction
  * Strict CSRF validation (Sec-Fetch-Site, scheme+host Origin, JSON Content-Type,
    fail-closed on cookie POSTs missing origin headers, login/setup covered)
  * must_change_pw blocks ALL non-auth GET & POST routes
  * Symlink-confined static file serving + RFC-compliant Range 200/206/416
"""
from __future__ import annotations

import hashlib
import logging
import mimetypes
import os
import re
import socket
import sqlite3
import ssl
import sys
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import ParseResult, parse_qs, urlparse

from huntarr import auth as authmod, db, domain, netaddr, throttle
from huntarr.throttle import Throttle
from huntarr.audit import RefusalTally, note_refusal, summarize_body, target_of, write_refusal_tally
from huntarr.auth import Auth, Principal
from huntarr.config import HuntarrConfig
from huntarr.web import cookies, framing, router
from huntarr.web.admission import Admission
from huntarr.web.context import Ctx, Response, answer
from huntarr.web.identity import RequestIdentity, peer_is_trusted, same_origin
from huntarr.web.router import Perm

log = logging.getLogger("huntarr.webui")

STATIC_DIR = Path(__file__).parent / "static"
_ETAGS: dict[str, tuple[int, str]] = {}
_ETAGS_LOCK = threading.Lock()

_MAX_BODY_BYTES = 1_048_576
_MAX_DRAIN_BYTES = 4 * 1_048_576  # refused input swallowed before closing; past it, reset
_IDLE_TIMEOUT_S = 10.0          # whole request line + headers (incl. keep-alive idle)
_SOCKET_TIMEOUT_S = 30.0        # whole body read; each response write
_LINGER_S = 2.0                 # draining a refused body before closing
_BUSY_RETRY_AFTER_S = "2"       # a route that met a busy state DB: when to try again
_MAX_INFLIGHT = 64              # route handlers running at once (response writes excluded)
_MAX_REQUESTS_PER_CLIENT = 16   # per client (its /64 if IPv6), headers read to response sent
_MAX_CONNECTIONS = 256          # open sockets, idle keep-alive included
_MAX_CONNECTIONS_PER_IP = 32    # per TCP peer; a trusted proxy is exempt (it carries many clients)
_MAX_LINGERING = 32             # refusals draining unread input at once; past it, close at once
_MAX_FORWARDER_NOTES = 16       # untrusted peers warned about for sending X-Forwarded-*
_FORWARDED_HEADERS = ("X-Forwarded-For", "X-Forwarded-Proto", "X-Forwarded-Host")
_CSRF_CHECKED_PUBLIC = ("/api/auth/login", "/api/auth/setup")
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


class _Handler(BaseHTTPRequestHandler):
    server_version = "huntarr"
    protocol_version = "HTTP/1.1"
    rfile: framing.RequestReader
    server: _Server
    _unread_input = 0  # request input still on the wire, to drain before closing
    _continue_due = False  # client awaits "100 Continue" before sending the body

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(_SOCKET_TIMEOUT_S)  # each write
        self.rfile.close()
        self._reader = framing.DeadlineReader(self.connection)
        self.rfile = framing.RequestReader(self._reader)

    def handle_one_request(self) -> None:
        # The request line and headers must all arrive within the idle timeout,
        # so silent and slowloris sockets are dropped before a request counts.
        self._reader.start_phase(_IDLE_TIMEOUT_S)
        self._continue_due = False
        self.rfile.start_request()
        super().handle_one_request()
        if self._unread_input:
            self._linger()

    def parse_request(self) -> bool:
        if self.rfile.line_too_long:
            # As the stdlib does for a request line past its own limit.
            self.requestline, self.request_version, self.command, self.path = "", "", "", ""
            self._refuse_unread(414, "request line too long")
            return False
        return super().parse_request()

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """The stdlib's own refusals (a bad request line or version, an unknown
        method) read nothing further either: drain what follows, as for ours."""
        self._unread_input = _MAX_DRAIN_BYTES
        super().send_error(code, message, explain)

    def handle_expect_100(self) -> bool:
        self._continue_due = True  # sent by _read_body, once the body is wanted
        return True

    def _refuse_unread(self, code: int, msg: str) -> None:
        """Refuse a request without reading the rest of its input: answer, then
        drain what follows (its length may be unknown) and close."""
        self.close_connection = True
        self._unread_input = _MAX_DRAIN_BYTES
        self._send(Ctx.error(code, msg))

    def _dispatch(self, method: str) -> None:
        """Frame, identify and admit one parsed request, then answer it."""
        if self.rfile.overflow:
            return self._refuse_unread(431, "request header fields too large")
        self._reader.start_phase(_SOCKET_TIMEOUT_S)  # for the body, if it is read
        try:
            self._unread_input = framing.declared_length(
                self.headers, self.rfile, method, _MAX_BODY_BYTES
            )
        except framing.BodyError as exc:
            return self._refuse_unread(exc.code, exc.msg)
        try:
            url = urlparse(self.path)
        except ValueError:  # e.g. "http://[/x": the client's error, not ours
            self.close_connection = True
            return self._send(Ctx.error(400, "invalid request target"))
        cfg = self.server.config()
        who = RequestIdentity.resolve(
            self.headers,
            self.client_address[0] if self.client_address else "",
            tls=isinstance(self.connection, ssl.SSLSocket),
            cfg=cfg,
        )
        if not who.peer_trusted and any(map(self.headers.get, _FORWARDED_HEADERS)):
            self.server.note_untrusted_forwarder(who.peer)
        if not self.server.requests.admit(who.client_key):
            self.close_connection = True
            return self._send(Ctx.error(503, "too many requests in progress"), who.https)
        try:
            self._send(self._respond(method, url, cfg, who), who.https)
        finally:
            self.server.requests.release(who.client_key)

    def _linger(self) -> None:
        """Swallow, unparsed, the input left by a request refused without reading it.

        Closing a socket with unread input resets the connection, which can
        destroy the response before the client reads it. A drain holds its
        connection (but no request slot) for up to _LINGER_S, so drains have a
        global cap of their own, which also covers refusals made before the
        client is known: past it the connection closes undrained, as the
        accept-time 503 does.
        """
        if self.server.lingering.admit():
            try:
                self.connection.shutdown(socket.SHUT_WR)
                self._reader.start_phase(_LINGER_S)
                framing.drain(self.rfile, self._unread_input)
            except OSError:
                pass
            finally:
                self.server.lingering.release()
        self._unread_input = 0

    def log_message(self, fmt: str, *args: Any) -> None:
        try:
            msg = fmt % args if args else fmt
        except Exception:                             # noqa: BLE001
            msg = f"{fmt} {args!r}"
        log.debug("ui: %s", _sanitize_path(msg))

    # ---- authentication ----------------------------------------------------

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
        session: str,
        ip: str,
        auth: Auth,
    ) -> tuple[Principal | None, bool]:
        """Returns ``(principal, token_locked_out)``; *session* is the session
        cookie's token ("" if none)."""
        tok = self._token_supplied(method, path, query)
        if tok:
            matched, locked = self.server.throttle.verify_ui_token(ip, tok, cfg.ui_token)
            return (authmod.token_principal() if matched else None), locked
        if session:
            return auth.principal_for_token(session, ip=ip), False
        return None, False

    def _authorize(
        self,
        cfg: HuntarrConfig,
        method: str,
        path: str,
        query: dict[str, list[str]],
        perm: Perm,
        who: RequestIdentity,
    ) -> tuple[Principal | None, Response | None]:
        """The caller and, when the request is refused, the refusal: UI-token
        lockout, cross-origin POST, setup or sign-in required, role, or a
        required password change. A refusal is counted, not written as a row:
        it costs the sender nothing to repeat."""
        action = f"{method} {path}"
        session = cookies.session_token(self.headers.get("Cookie", ""))
        with Auth(cfg.state_db, session_lifetime=cfg.session_lifetime) as auth:
            user, tok_locked = self._principal(
                cfg, method, path, query, session, who.client_ip, auth
            )
            if tok_locked:
                self._note_refusal(cfg, "ui-token 429")
                return None, Ctx.error(429, "too many invalid token attempts")
            if method == "POST" and (
                (user is not None and user.via == "cookie") or path in _CSRF_CHECKED_PUBLIC
            ):
                allow_absent = user is None and not session and path in _CSRF_CHECKED_PUBLIC
                if not same_origin(self.headers, who, allow_absent=allow_absent):
                    if user is None:
                        self._note_refusal(cfg, "cross-origin refused")
                    else:
                        self._note_refusal(cfg, f"{action} cross-origin refused", user)
                    return user, Ctx.error(403, "cross-origin request refused")
            if perm.is_public:
                return user, None
            if auth.setup_required:
                return user, Ctx.json(401, {"error": "setup required", "setup_required": True})
            if user is None:
                return None, Ctx.json(401, {"error": "sign in required", "setup_required": False})
            if not user.can(perm.role):
                self._note_refusal(cfg, f"{action} needs {perm.role}", user)
                return user, Ctx.error(
                    403,
                    f"this action needs the {perm.role} role (you are {user.role})",
                    role=user.role,
                    needs=perm.role,
                )
            if user.must_change_pw and path not in _MUST_CHANGE_ALLOW:
                return user, Ctx.error(403, "password change required", must_change_pw=True)
        return user, None

    def _note_refusal(self, cfg: HuntarrConfig, reason: str, user: Principal | None = None) -> None:
        note_refusal(cfg.state_db, self.server.refusals, reason, user)

    # ---- plumbing ----------------------------------------------------------

    def _send(self, resp: Response | None, https: bool = False) -> None:
        """Write *resp* (None: the client is gone, so nothing). A failed write
        is the client's doing: one WARNING, and the connection is closed
        without another write."""
        if resp is None:
            self.close_connection = True
            return
        try:
            self._write(resp, is_https=https)
        except OSError as exc:
            self.close_connection = True
            log.warning(
                "%s %s: response not delivered: %s",
                self.command,
                _sanitize_path(self.path),
                exc or type(exc).__name__,
            )

    def _write(self, resp: Response, *, is_https: bool = False) -> None:
        if self._unread_input:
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

    def _read_body(self, method: str) -> dict[str, Any]:
        """Consume and parse the body ``framing.declared_length`` admitted."""
        length = self._unread_input
        if length == 0:
            return {}
        if method == "POST":
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                raise framing.BodyError(415, "Content-Type must be application/json", close=True)
        try:
            if self._continue_due:
                self._continue_due = False
                self._send_continue()
            raw = framing.read_body(self.rfile, length)
        finally:
            self._unread_input = 0  # read, or the stream is abandoned: never drain it
        return framing.parse_json(raw)

    def _send_continue(self) -> None:
        """The interim 100 the client awaits before it sends the body."""
        try:
            self.send_response_only(100)
            self.end_headers()
        except OSError as exc:
            raise framing.BodyError(
                400, f"connection lost: {exc}", close=True, peer_gone=True
            ) from exc

    # ---- routing -----------------------------------------------------------

    def _respond(
        self, method: str, url: ParseResult, cfg: HuntarrConfig, who: RequestIdentity
    ) -> Response | None:
        """The response to one admitted request; None if the client is gone."""
        try:
            return self._route(method, url, cfg, who)
        except framing.BodyError as exc:
            if exc.close:
                self.close_connection = True
            if exc.peer_gone:
                log.warning("%s %s: %s", method, _sanitize_path(self.path), exc.msg)
                return None
            return Ctx.error(exc.code, exc.msg)
        except Exception as exc:                      # noqa: BLE001
            if db.is_busy(exc):
                log.warning("%s %s: state DB busy: %s", method, _sanitize_path(self.path), exc)
                return Ctx.json(
                    503, {"error": "state DB busy; retry"}, {"Retry-After": _BUSY_RETRY_AFTER_S}
                )
            log.exception("%s %s failed", method, _sanitize_path(self.path))
            self.close_connection = True  # the request's stream state is unknown
            return Ctx.error(500, "internal server error")

    def _route(
        self, method: str, url: ParseResult, cfg: HuntarrConfig, who: RequestIdentity
    ) -> Response:
        path, query = url.path, parse_qs(url.query)
        # The body (framing checked in _dispatch) is read once the caller is authorized.
        if not who.hosts_allowed:
            return Ctx.error(400, "unknown host")
        is_static_path = path in ("/healthz", "/", "/index.html") or path.startswith("/static/")
        if method == "OPTIONS":
            allowed = router.allowed_methods(path)
            if is_static_path:
                allowed = sorted(set(allowed) | {"GET", "HEAD"})
            if not allowed:
                return Ctx.error(404, "not found")
            return Response(204, b"", "text/plain", {"Allow": ", ".join(allowed)})
        if is_static_path:
            if method != "GET":
                return Ctx.json(405, {"error": "method not allowed"}, {"Allow": "GET, HEAD"})
            if path == "/healthz":
                return Ctx.json(200, {"ok": True})
            if path in ("/", "/index.html"):
                return self._static("index.html", shell=True)
            return self._static(path[len("/static/"):])

        hit = router.resolve(method, path)
        if hit is None:
            allowed = router.allowed_methods(path)
            if allowed:
                return Ctx.json(
                    405, {"error": "method not allowed"}, {"Allow": ", ".join(allowed)}
                )
            return Ctx.error(404, "not found")
        fn, perm = hit
        user, refusal = self._authorize(cfg, method, path, query, perm, who)
        if refusal is not None:
            return refusal
        body = self._read_body(method)
        ctx = Ctx(
            self, cfg, method, path, query, body, user, who.client_ip, is_https=who.https,
            throttle=self.server.throttle, refusals=self.server.refusals,
        )
        return self._run(fn, perm, ctx)

    def _run(self, fn: Callable[[Ctx], Response], perm: Perm, ctx: Ctx) -> Response:
        """Run the route handler in a global in-flight slot, released before
        the response is written (a client that never reads holds none)."""
        if not self.server.inflight.admit():
            self.close_connection = True
            return Ctx.error(503, "server overloaded")
        try:
            resp = answer(fn, ctx)
            if not isinstance(resp, Response):
                raise TypeError(f"{fn.__qualname__} returned {type(resp).__name__}, not a Response")
            if perm.audit and 200 <= resp.code < 300 and ctx.user is not None:
                self._audit_success(ctx)
            return resp
        finally:
            self.server.inflight.release()

    def _audit_success(self, ctx: Ctx) -> None:
        try:
            with ctx.audit() as trail:
                trail.record(
                    ctx.user,
                    f"{ctx.method} {ctx.path}",
                    target_of(ctx.body),
                    summarize_body(ctx.body),
                    ctx.ip,
                    ok=True,
                )
        except (sqlite3.Error, OSError):
            # AuditLog.record absorbs write failures; this is the store failing to
            # open. The action already happened: a 500 would invite a retry.
            log.exception("audit store unavailable for %s %s", ctx.method, ctx.path)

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


class _Server(ThreadingHTTPServer):
    request_queue_size = 32
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass,
        config: Callable[[], HuntarrConfig],
        state_db: Path,
    ):
        self.config = config  # every request's configuration, read afresh
        self._state_db = state_db  # for the refusal tally left at shutdown
        self.refusals = RefusalTally()  # refusals counted, not written a row each
        self.throttle = Throttle()  # failed sign-ins and UI tokens, per client
        self.connections = Admission(_MAX_CONNECTIONS, _MAX_CONNECTIONS_PER_IP)
        self.requests = Admission(None, _MAX_REQUESTS_PER_CLIENT)
        self.inflight = Admission(_MAX_INFLIGHT, None)
        self.lingering = Admission(_MAX_LINGERING, None)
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
            peer,
        )

    def process_request(self, request, client_address) -> None:
        peer = client_address[0]
        proxy = peer_is_trusted(peer, self.config())
        if not self.connections.admit(netaddr.client_key(peer), exempt=proxy):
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
            self.connections.release(netaddr.client_key(peer))
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release(netaddr.client_key(client_address[0]))

    def server_close(self) -> None:
        super().server_close()
        write_refusal_tally(self._state_db, self.refusals)

    def handle_error(self, request, client_address) -> None:
        """A connection's unhandled error: a peer that reset or vanished
        mid-request is one WARNING line; anything else is logged in full."""
        exc = sys.exc_info()[1]
        peer = client_address[0] if client_address else "?"
        if isinstance(exc, OSError):
            log.warning("connection from %s ended abruptly: %s", peer, exc or type(exc).__name__)
        else:
            log.exception("unhandled error serving %s", peer)


def _warn_about_weak_settings(cfg: HuntarrConfig) -> None:
    """Startup WARNINGs for settings that leave the UI easier to attack."""
    broad = netaddr.broad_networks(cfg.trusted_proxies)
    if broad:
        log.warning(
            "HUNTARR_TRUSTED_PROXIES trusts %s: every host in those networks may set"
            " X-Forwarded-For/-Proto/-Host, and so choose the client address that"
            " sign-in throttling and the audit trail record. List only your reverse"
            " proxy: its address (e.g. 172.18.0.2/32) or its Docker network"
            " (e.g. 172.18.0.0/16)",
            ", ".join(map(str, broad)),
        )
    if cfg.ui_token and len(cfg.ui_token) < throttle.UI_TOKEN_MIN_LENGTH:
        log.warning(
            "HUNTARR_UI_TOKEN is %d characters; use at least %d random characters"
            " (e.g. the output of `openssl rand -hex 32`). Until then wrong tokens"
            " from all clients count toward one lockout, which also refuses the"
            " right one",
            len(cfg.ui_token),
            throttle.UI_TOKEN_MIN_LENGTH,
        )


def _arm_setup_token(cfg: HuntarrConfig, n_users: int, port: int) -> None:
    """Issue the first-run setup token, unless users are known to exist (then
    remove any left over). Runs before the server serves, so setup is never
    reachable without its token."""
    setup_token = authmod.SetupToken(cfg.state_dir)
    if n_users > 0:
        setup_token.discard()
        return
    try:
        token = setup_token.issue()
    except OSError as exc:
        log.error(
            "the setup token could not be written to %s (%s) — first-run setup"
            " is unavailable until it can be",
            setup_token.path,
            exc,
        )
        return
    log.warning(
        "%s Open port %d and create the admin account with this one-time setup"
        " token: %s (also in %s; valid until setup completes)",
        "no users yet — the UI is in SETUP mode."
        if n_users == 0
        else "could not count users — if no account exists yet, the UI is in SETUP mode.",
        port,
        token,
        setup_token.path,
    )


def start_ui(
    config: Callable[[], HuntarrConfig], *, host: str = "0.0.0.0", port: int | None = None
) -> ThreadingHTTPServer | None:
    """Launch the UI server on a daemon thread and return its handle.

    *config* is the server's only source of configuration: it binds with
    what it returns now, and asks again on every request, so settings saved
    from the UI apply without a restart."""
    cfg = config()
    bind_port = cfg.ui_port if port is None else port
    if bind_port is None or (port is None and not cfg.ui_port):
        return None
    from huntarr.web import routes  # noqa: F401
    try:
        server = _Server((host, bind_port), _Handler, config, cfg.state_db)
    except OSError as exc:
        log.error("webui failed to bind :%d — %s (UI disabled)", bind_port, exc)
        return None
    _warn_about_weak_settings(cfg)
    try:
        with Auth(cfg.state_db, session_lifetime=cfg.session_lifetime) as a:
            n_users = a.user_count()
    except Exception as exc:                          # noqa: BLE001
        log.warning("auth store unavailable: %s", exc)
        n_users = -1
    actual_port = server.server_address[1]
    _arm_setup_token(cfg, n_users, actual_port)
    threading.Thread(
        target=server.serve_forever, name="webui", daemon=True
    ).start()
    log.info(
        "webui listening on :%d (%d routes, %d users, api token %s)",
        actual_port,
        len(router.routes()),
        n_users,
        "set" if cfg.ui_token else "not set",
    )
    return server


__all__ = ["Ctx", "Response", "STATIC_DIR", "start_ui"]
