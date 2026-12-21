"""Shared HTTP client infrastructure — typed errors, Retry-After parsing,
consistent User-Agent, context-managed paced HttpSession, and the one
redaction of URLs in error text, child output and log records.

Layer 1 — imports stdlib, requests (and the urllib3 it is built on),
music_scout.__version__.
"""
from __future__ import annotations

import email.utils
import fcntl
import ipaddress
import logging
import math
import os
import re
import threading
import time
import weakref
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, quote, unquote, urlsplit

import requests
from urllib3.exceptions import LocationValueError

from music_scout import __version__

# Absolute URLs inside free text, ending before a colon that follows them (as
# in "GET <url>: detail"), and urllib3's "... with url: /path?query".
_URL_IN_TEXT_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>]*[^\s'\"<>:]")
_SCHEME_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*)://")
_HOST_LABEL_RE = re.compile(r"[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?")  # hostname: lowercased
_URLLIB3_TARGET_RE = re.compile(r"(\burl: )\S+")
# A request target as urllib3 quotes it without a proxy ("/rest/ping.view?u=…"):
# a "/" that starts a word, which a "//" or a redacted URL's "/…" never does.
_REQUEST_TARGET_RE = re.compile(r"(?<![\w/:.~-])/[^\s'\"<>]*")
# A known URL's password shorter than this is hidden only where it sits in a
# URL, since on its own it matches too much other text.
_MIN_BARE_PASSWORD_LEN = 6
# Failures whose text is about the proxy rather than the target: a proxy URL
# urllib3 cannot parse (InvalidURL, which a target URL that fails to parse
# raises too) and a proxy it cannot use (ProxyError, which wraps urllib3's).
# A password holding an unencoded "/", "?", "#" or backslash cuts a proxy URL
# short, so the host and port named there are the user name and the password.
_PROXY_FAILURES = (requests.exceptions.InvalidURL, requests.exceptions.ProxyError)
# What requests lets through unwrapped: urllib3 refusing a host label in its
# own connect, and a URL's credentials or a header value that does not encode
# as Latin-1. Each quotes the part it choked on.
_UNWRAPPED_FAILURES = (LocationValueError, UnicodeError)
# http.client's text for a proxy that answered CONNECT with an error: the
# status line the proxy sent, which never holds the proxy URL.
_TUNNEL_REFUSED_RE = re.compile(r"Tunnel connection failed: (\d{3}[ A-Za-z-]{0,60})")


def redact_url(url: str) -> str:
    """Reduce *url* to ``scheme://host[:port]`` for logs and error text.

    Service and webhook secrets ride in every other part: userinfo
    (``user:pass@``), the path (a Discord token, an ntfy topic) and the query
    (Gotify ``?token=``, Subsonic ``t``/``s``). Whatever followed the
    authority becomes ``/…``; a URL without scheme or host becomes ``…``.
    The authority itself is shown only for http(s) and only when it parses as
    a plain host[:port], with no ``@`` after it and no ``\\`` in it: other
    schemes (Apprise-style ``tgram://<bot token>``) and anything else (a
    password holding an unencoded ``/``, ``?``, ``#`` or ``\\``, which cuts
    ``user:pass@`` short so that ``user:1234`` looks like host:port) become
    ``scheme://…``.
    """
    try:
        parts = urlsplit(url)
    except ValueError:  # e.g. a bracketed host that is no IPv6 address
        scheme = _SCHEME_RE.match(url.strip())
        return f"{scheme.group(1).lower()}://…" if scheme else "…"
    host = parts.netloc.rpartition("@")[2]
    if not parts.scheme or not host:
        return "…"
    if parts.scheme not in ("http", "https") or not _is_plain_authority(parts):
        return f"{parts.scheme}://…"
    tail = parts.path not in ("", "/") or parts.query or parts.fragment
    return f"{parts.scheme}://{host}{'/…' if tail else ''}"


def _is_plain_authority(parts: SplitResult) -> bool:
    """*parts*' host is a DNS name or an IP literal and its port is a number,
    split where urllib3 splits it too: no ``@`` after it says the userinfo ran
    on past where the split ended it, and urllib3 ends an authority at ``\\``."""
    if "\\" in parts.netloc or "@" in parts.path + parts.query + parts.fragment:
        return False
    try:
        _ = parts.port
    except ValueError:
        return False
    name = parts.hostname or ""
    if parts.netloc.rpartition("@")[2].startswith("["):
        try:
            ipaddress.IPv6Address(name)
        except ValueError:
            return False
        return True
    labels = name.removesuffix(".").split(".")
    return all(_HOST_LABEL_RE.fullmatch(label) for label in labels)


def _cause_of(exc: BaseException) -> BaseException | None:
    """The exception *exc* wraps, where requests and urllib3 keep it:
    urllib3's ProxyError ``original_error``, MaxRetryError ``reason``, and
    the first argument of requests' own exceptions."""
    for link in (getattr(exc, "original_error", None), getattr(exc, "reason", None), *exc.args[:1]):
        if isinstance(link, BaseException):
            return link
    return None


def _type_and_reason(exc: BaseException) -> str:
    """*exc*'s type, and in brackets what its innermost cause says without
    quoting anything: a refused tunnel's status (``407 Proxy Authentication
    Required``), else that cause's type (``NewConnectionError``)."""
    inner = exc
    for _ in range(8):  # requests → MaxRetryError → urllib3 ProxyError → cause
        cause = _cause_of(inner)
        if cause is None:
            break
        inner = cause
    refused = _TUNNEL_REFUSED_RE.match(str(inner))
    reason = refused.group(1).rstrip() if refused else type(inner).__name__
    name = type(exc).__name__
    return name if reason == name else f"{name} ({reason})"


def redact_text(text: str) -> str:
    """*text* with every URL in it reduced by :func:`redact_url`."""
    text = _URL_IN_TEXT_RE.sub(lambda m: redact_url(m.group(0)), text)
    return _URLLIB3_TARGET_RE.sub(r"\1…", text)


def redact_known_url(text: str, url: str) -> str:
    """*text* with *url*, a configured URL that may embed credentials (a
    proxy), hidden wherever it appears, and the rest kept as it is: for a
    child process's output, which is parsed and shown. The URL itself is
    reduced by :func:`redact_url`. Its password, plain or %-encoded, becomes
    ``<redacted>`` where it sits in a URL (``:<password>@``), and on its own
    too once it is ``_MIN_BARE_PASSWORD_LEN`` characters or more; a shorter
    one would hide every word that happens to contain it."""
    if not url:
        return text
    hidden = {url: redact_url(url)}
    try:
        password = urlsplit(url).password
    except ValueError:
        password = None
    if password:
        plain = unquote(password)
        for form in (password, plain, quote(plain), quote(plain, safe="")):
            hidden.setdefault(f":{form}@", ":<redacted>@")
            if len(plain) >= _MIN_BARE_PASSWORD_LEN:
                hidden.setdefault(form, "<redacted>")
    for secret in sorted(hidden, key=len, reverse=True):
        text = text.replace(secret, hidden[secret])
    return text


class RedactingLogFilter(logging.Filter):
    """Reduces the URLs in every record a handler emits, as error text is.

    The message, with its arguments applied, and the traceback text go
    through :func:`redact_text`. urllib3 also quotes a request's bare target
    (``/rest/ping.view?u=…&t=…&s=…``) where no proxy is in between, so a
    urllib3 message has those reduced to ``/…`` too; nothing else is, as a
    file path looks the same. Attach it to handlers: a logger's own filters
    never see the records its children pass up."""

    _tracebacks = logging.Formatter()

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a log filter must never raise
            return True  # a bad format: the handler reports it as it emits
        redacted = redact_text(message)
        if record.name.partition(".")[0] == "urllib3":
            redacted = _REQUEST_TARGET_RE.sub("/…", redacted)
        if redacted != message:
            record.msg, record.args = redacted, None
        if record.exc_info and not record.exc_text:
            record.exc_text = self._tracebacks.formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact_text(record.exc_text)
        return True


class HttpError(RuntimeError):
    """HTTP transport or status error with optional status & Retry-After.

    The message is redacted on construction (every embedded URL goes through
    :func:`redact_url`), so no caller can leak URL secrets into logs.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retry_after: float | None = None,
    ):
        super().__init__(redact_text(message))
        self.status = status
        self.retry_after = retry_after


class RateLimitError(HttpError):
    """HTTP 429 rate-limit error."""

    def __init__(
        self,
        message: str = "rate limited",
        *,
        status: int | None = 429,
        retry_after: float | None = None,
    ):
        super().__init__(message, status=status, retry_after=retry_after)


def parse_retry_after(
    header: str | None,
    default: float = 5.0,
    cap: float = 60.0,
) -> float:
    """Parse an HTTP ``Retry-After`` header (numeric seconds or HTTP-date).

    Clamps negative values to ``>= 0.0`` and caps at *cap*.
    """
    cap = max(0.0, float(cap))
    fallback = min(max(0.0, float(default)), cap)
    if header is None:
        return fallback
    raw = str(header).strip()
    if not raw:
        return fallback
    try:
        secs = float(raw)
        if math.isfinite(secs):
            return min(max(0.0, secs), cap)
        return fallback
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return fallback
    if dt is None:
        return fallback
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    delay = (dt - datetime.now(UTC)).total_seconds()
    return min(max(0.0, delay), cap)


def default_user_agent(cfg: Any, component: str = "music-scout") -> str:
    """The User-Agent ``<cfg.app_name>-<component>/<version>``, with the
    operator's ``cfg.user_agent_contact`` after it when one is set (no
    hardcoded PII)."""
    app = (cfg.app_name or "").strip() or "MusicScout"
    comp = (component or "music-scout").strip()
    base = f"{app}-{comp}/{__version__}"
    contact = (cfg.user_agent_contact or "").strip()
    return f"{base} ({contact})" if contact else base


class RateLimiter:
    """Thread-safe monotonic slot scheduler for polite public APIs (MB, LB).

    Reserves the next slot under lock and sleeps outside the lock so waiting
    threads queue cleanly without blocking slot reservation.
    """

    def __init__(self, min_interval: float) -> None:
        self._min_interval = max(0.0, float(min_interval))
        self._lock = threading.Lock()
        self._next_slot = 0.0

    def _advance(self, step: Callable[[float, float], float]) -> tuple[float, float]:
        """Atomically replace the next free slot with ``step(now, slot)``;
        return ``(now, slot)`` as they were."""
        with self._lock:
            now = time.monotonic()
            slot = self._next_slot
            self._next_slot = step(now, slot)
        return now, slot

    def acquire(self, min_interval: float | None = None) -> None:
        step = self._min_interval if min_interval is None else max(0.0, float(min_interval))
        now, slot = self._advance(lambda now, nxt: max(now, nxt) + step)
        delay = slot - now
        if delay > 0:
            time.sleep(delay)

    def push_back(self, delay: float) -> None:
        """Advance the next allowed slot by at least *delay* seconds (e.g. Retry-After)."""
        wait = max(0.0, float(delay))
        if wait <= 0:
            return
        self._advance(lambda now, nxt: max(nxt, now + wait))

    def reset(self) -> None:
        self._advance(lambda _now, _nxt: 0.0)


# A shared slot further ahead than this was written before a reboot
# restarted the monotonic clock; it is discarded. A live slot is at most a
# Retry-After (capped at 30 s) plus a few queued requests ahead.
_SHARED_SLOT_MAX_AHEAD_S = 60.0


class SharedRateLimiter(RateLimiter):
    """``RateLimiter`` whose next slot lives in a flock'd file, so every
    process on the host using that file (web server, pass, jobs) shares one
    budget. Slots are ``time.monotonic()`` values, which are system-wide.
    Falls back to the in-process slot while the file cannot be opened."""

    def __init__(self, min_interval: float, slot_file: Path) -> None:
        super().__init__(min_interval)
        self._slot_file = slot_file

    def _advance(self, step: Callable[[float, float], float]) -> tuple[float, float]:
        try:
            fd = os.open(self._slot_file, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            return super()._advance(step)
        with self._lock, open(fd, "r+", encoding="ascii") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            now = time.monotonic()
            try:
                slot = float(fh.read() or 0.0)
            except ValueError:
                slot = 0.0
            if slot > now + _SHARED_SLOT_MAX_AHEAD_S:
                slot = 0.0
            fh.seek(0)
            fh.truncate()
            fh.write(repr(step(now, slot)))
            fh.flush()
        return now, slot


class PoliteClient:
    """Shared rate-limited, per-thread ``HttpSession`` manager for public APIs
    (MusicBrainz, ListenBrainz, Cover Art Archive).

    Uses ``weakref.finalize`` on each thread so short-lived worker threads
    automatically close their underlying ``requests.Session`` sockets on exit.
    """

    def __init__(
        self,
        *,
        limiter: RateLimiter,
        timeout: float = 12.0,
        component: str = "music-scout",
    ) -> None:
        self._timeout = float(timeout)
        self._component = component
        self.limiter = limiter
        self._local = threading.local()

    def user_agent(self, cfg: Any) -> str:
        return default_user_agent(cfg, component=self._component)

    def session(self, cfg: Any) -> HttpSession:
        ua = self.user_agent(cfg)
        sess: HttpSession | None = getattr(self._local, "http", None)
        if sess is None:
            sess = HttpSession(timeout=self._timeout, user_agent=ua)
            self._local.http = sess
            weakref.finalize(threading.current_thread(), sess.close)
        else:
            sess.headers["User-Agent"] = ua
        return sess


class HttpSession:
    """Context-managed ``requests.Session`` wrapper with strict timeouts,
    safe JSON decoding, Retry-After handling, and monotonic pacing."""

    def __init__(
        self,
        *,
        timeout: float = 30.0,
        user_agent: str,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
        min_interval: float = 0.0,
        max_retries: int = 0,
    ):
        self._session = requests.Session()
        self._timeout = float(timeout)
        self._min_interval = max(0.0, float(min_interval))
        self._max_retries = max(0, int(max_retries))
        self._last_request_mono: float | None = None
        self._session.headers["User-Agent"] = user_agent
        if headers:
            self._session.headers.update(headers)
        if proxy:
            proxy_str = proxy.strip()
            if proxy_str:
                self._session.proxies.update({"http": proxy_str, "https": proxy_str})

    @property
    def headers(self):
        return self._session.headers

    @property
    def proxies(self):
        return self._session.proxies

    def __enter__(self) -> HttpSession:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._session.close()

    def clear_cookies(self) -> None:
        self._session.cookies.clear()

    def _pace(self) -> None:
        if self._min_interval > 0 and self._last_request_mono is not None:
            wait = self._min_interval - (time.monotonic() - self._last_request_mono)
            if wait > 0:
                time.sleep(wait)
        self._last_request_mono = time.monotonic()

    def request(
        self,
        method: str,
        url: str,
        *,
        timeout: float | None = None,
        retries: int | None = None,
        retry_statuses: frozenset[int] = frozenset({429, 502, 503, 504}),
        retry_cap: float = 60.0,
        raise_for_status: bool = True,
        **kwargs: Any,
    ) -> requests.Response:
        eff_timeout = self._timeout if timeout is None else float(timeout)
        attempts = (self._max_retries if retries is None else max(0, int(retries))) + 1
        # Errors name the URL redacted here: free-text redaction finds a URL
        # only up to a space or a quote, which a password or a query may hold.
        shown = redact_url(url)

        for attempt in range(attempts):
            self._pace()
            try:
                resp = self._session.request(
                    method, url, timeout=eff_timeout, **kwargs
                )
            except (requests.RequestException, *_UNWRAPPED_FAILURES) as exc:
                if attempt + 1 < attempts:
                    time.sleep(min(2.0 ** min(attempt, 30), retry_cap))
                    continue
                # requests echoes a scheme-less URL (MissingSchema), whitespace
                # trimmed, out of the URL pattern's reach, and an invalid header's
                # value (an API key?); urllib3 names the host and port it split
                # from the target URL or a proxy's, which for a malformed one
                # may be userinfo, so those are told by type and reason only.
                # The raw exception is not chained.
                echoed = url.strip()
                if isinstance(exc, requests.exceptions.InvalidHeader):
                    detail = "invalid header value"
                elif (
                    shown.endswith("://…")
                    or isinstance(exc, _PROXY_FAILURES + _UNWRAPPED_FAILURES)
                ):
                    detail = _type_and_reason(exc)
                elif echoed:
                    detail = str(exc).replace(echoed, redact_url(echoed))
                else:
                    detail = str(exc)
                raise HttpError(f"{method.upper()} {shown}: {detail}") from None

            if resp.status_code == 429:
                ra = parse_retry_after(
                    resp.headers.get("Retry-After"), default=5.0, cap=retry_cap
                )
                if 429 in retry_statuses and attempt + 1 < attempts:
                    resp.close()
                    time.sleep(ra)
                    continue
                if raise_for_status:
                    resp.close()
                    raise RateLimitError(
                        f"HTTP 429 on {shown}", status=429, retry_after=ra
                    )
                return resp

            if resp.status_code in retry_statuses and attempt + 1 < attempts:
                ra = parse_retry_after(
                    resp.headers.get("Retry-After"),
                    default=min(2.0 ** min(attempt, 30), retry_cap),
                    cap=retry_cap,
                )
                resp.close()
                time.sleep(ra)
                continue

            if raise_for_status and resp.status_code >= 400:
                retry_after = (
                    parse_retry_after(
                        resp.headers.get("Retry-After"), default=0.0, cap=retry_cap
                    )
                    if "Retry-After" in resp.headers
                    else None
                )
                status = resp.status_code
                resp.close()
                raise HttpError(
                    f"HTTP {status} on {shown}",
                    status=status,
                    retry_after=retry_after,
                )
            return resp

        raise HttpError(f"{method.upper()} {shown}: exhausted attempts")

    def request_json(self, method: str, url: str, **kwargs: Any) -> Any:
        resp = self.request(method, url, **kwargs)
        try:
            return resp.json()
        except ValueError as exc:
            raise HttpError(
                f"invalid JSON from {redact_url(url)}: {exc}", status=resp.status_code
            ) from exc

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        return self.request("POST", url, **kwargs)

    def get_json(self, url: str, **kwargs: Any) -> Any:
        return self.request_json("GET", url, **kwargs)

    def post_json(self, url: str, **kwargs: Any) -> Any:
        return self.request_json("POST", url, **kwargs)


class _TimeoutRequestsSession(requests.Session):
    """``requests.Session`` subclass that enforces a default timeout on every call.

    Intended for third-party SDKs (e.g. ``ytmusicapi.YTMusic``) that accept a
    ``requests.Session`` but omit explicit timeouts on internal requests.
    """

    def __init__(self, *, default_timeout: float = 20.0) -> None:
        super().__init__()
        self._default_timeout = float(default_timeout)

    def request(self, method: str, url: str | bytes, *args: Any, **kwargs: Any) -> requests.Response:
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = self._default_timeout
        return super().request(method, url, *args, **kwargs)


def build_requests_session(
    *,
    timeout: float = 20.0,
    user_agent: str | None = None,
    proxy: str | None = None,
    headers: dict[str, str] | None = None,
) -> requests.Session:
    """Return a timeout-bounded ``requests.Session`` for SDK integration."""
    sess = _TimeoutRequestsSession(default_timeout=timeout)
    if user_agent:
        sess.headers["User-Agent"] = user_agent
    if headers:
        sess.headers.update(headers)
    if proxy:
        proxy_str = proxy.strip()
        if proxy_str:
            sess.proxies.update({"http": proxy_str, "https": proxy_str})
    return sess


__all__ = [
    "HttpError",
    "HttpSession",
    "PoliteClient",
    "RateLimitError",
    "RateLimiter",
    "RedactingLogFilter",
    "SharedRateLimiter",
    "build_requests_session",
    "default_user_agent",
    "parse_retry_after",
    "redact_known_url",
    "redact_text",
    "redact_url",
]
