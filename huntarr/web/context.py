"""Request context and HTTP response primitives (leaf module breaking web/server <-> web/routes cycle)."""
from __future__ import annotations

import json
import logging
import mimetypes
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

from huntarr.audit import RefusalTally, record_row
from huntarr.auth import Auth, Principal
from huntarr.config import HuntarrConfig
from huntarr.dockerctl import DockerError
from huntarr.envparse import FALSE_WORDS, TRUE_WORDS
from huntarr.mb import MBUnavailable
from huntarr.refusal import Refusal, Refused
from huntarr.slskd_client import SlskdError
from huntarr.throttle import Throttle
from huntarr.ytmusic_errors import YtMusicError

log = logging.getLogger("huntarr.webui")

# The one place a service refusal's kind becomes an HTTP status.
_REFUSAL_STATUS = {
    Refusal.INVALID: 400,
    Refusal.UNAUTHENTICATED: 401,
    Refusal.DENIED: 403,
    Refusal.NOT_FOUND: 404,
    Refusal.CONFLICT: 409,
    Refusal.TOO_LARGE: 413,
    Refusal.OVER_QUOTA: 429,
    Refusal.UNSUPPORTED: 501,
    Refusal.UPSTREAM_FAILED: 502,
    Refusal.UNAVAILABLE: 503,
    Refusal.NO_SPACE: 507,
}


def refusal_status(kind: Refusal) -> int:
    """The HTTP status that answers a refusal of *kind*."""
    return _REFUSAL_STATUS[kind]


class Response:
    __slots__ = ("body", "code", "ctype", "headers", "length", "stream")

    def __init__(
        self,
        code: int,
        body: bytes,
        ctype: str,
        headers: dict[str, str] | None = None,
        stream=None,
        length: int = 0,
    ):
        self.code, self.body, self.ctype = code, body, ctype
        self.headers = headers or {}
        self.stream, self.length = stream, length


def _content_disposition(filename: str) -> str:
    safe = (
        "".join(
            c if 32 <= ord(c) < 127 and c not in '"\\' else "_"
            for c in filename
        )
        or "download"
    )
    return f"attachment; filename=\"{safe}\"; filename*=UTF-8''{quote(filename)}"


def _json_default(o: Any) -> str:
    if isinstance(o, (bytes, bytearray)):
        return o.decode("utf-8", "replace")
    if isinstance(o, Path):
        return str(o)
    return str(o)


class Ctx:
    def __init__(
        self,
        handler: Any,
        cfg: HuntarrConfig,
        method: str,
        path: str,
        query: dict[str, list[str]],
        body: dict[str, Any],
        user: Principal | None = None,
        ip: str = "",
        is_https: bool = False,
        *,
        throttle: Throttle,
        refusals: RefusalTally,
    ):
        self.handler = handler
        self.cfg = cfg
        self.method = method
        self.path = path
        self.query = query
        self.body = body
        self.user = user
        self.ip = ip
        self.is_https = is_https
        self.throttle = throttle  # the server's brute-force throttle, for checking a password
        self.refusals = refusals  # the server's refusal tally

    # ---- input --------------------------------------------------------------

    def q(self, key: str, default: str = "") -> str:
        return (self.query.get(key, [default])[0] or default).strip()

    def qi(
        self,
        key: str,
        default: int = 0,
        lo: int | None = None,
        hi: int | None = None,
    ) -> int:
        try:
            v = int(self.query.get(key, [str(default)])[0] or default)
        except (TypeError, ValueError):
            v = default
        if lo is not None:
            v = max(lo, v)
        if hi is not None:
            v = min(hi, v)
        return v

    def b(self, key: str, default: str = "") -> str:
        v = self.body.get(key, default)
        return (str(v) if v is not None else default).strip()

    def bi(self, key: str, default: int = 0) -> int:
        v = self.body.get(key)
        if isinstance(v, bool) or v is None or v == "":
            return default
        try:
            return int(v)
        except (TypeError, ValueError):
            return default

    def bb(self, key: str, default: bool = False) -> bool:
        v = self.body.get(key)
        if v is None:
            return default
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return bool(v)
        if isinstance(v, str):
            s = v.strip().lower()
            if s in TRUE_WORDS:
                return True
            if s in FALSE_WORDS or not s:
                return False
            return default
        return bool(v)

    def blist(self, key: str, kind=str, limit: int = 5000) -> list:
        v = self.body.get(key)
        if not isinstance(v, list):
            return []
        out = []
        for x in v[:limit]:
            try:
                out.append(kind(x))
            except (TypeError, ValueError):
                continue
        return out

    @property
    def header(self):
        return self.handler.headers

    @property
    def username(self) -> str:
        return self.user.username if self.user else "anonymous"

    def auth(self) -> Auth:
        return Auth(self.cfg.state_db, session_lifetime=self.cfg.session_lifetime)

    def record(
        self, user: Principal | None, action: str, target: str = "", detail: str = "", ok: bool = True
    ) -> None:
        """Write one audit row from this request's address (``audit.record_row``).
        Call it once the request's ``Auth`` is closed: it opens a connection
        of its own."""
        record_row(self.cfg.state_db, self.refusals, user, action, target, detail, self.ip, ok)

    # ---- output -------------------------------------------------------------

    @staticmethod
    def json(
        code: int, obj: Any, headers: dict[str, str] | None = None
    ) -> Response:
        return Response(
            code,
            json.dumps(obj, default=_json_default).encode("utf-8"),
            "application/json",
            headers,
        )

    @staticmethod
    def send(
        code: int,
        body: bytes,
        ctype: str,
        headers: dict[str, str] | None = None,
    ) -> Response:
        return Response(code, body, ctype, headers)

    @staticmethod
    def error(code: int, msg: str, **extra: Any) -> Response:
        return Ctx.json(code, {"error": msg, **extra})
    @staticmethod
    def stream_file(
        path: Path,
        filename: str,
        range_header: str = "",
        ctype: str | None = None,
        chunk: int = 1 << 20,
    ) -> Response:
        """Stream a file from disk with strict RFC Range support (200/206/416)."""
        try:
            size = path.stat().st_size
        except OSError:
            return Ctx.error(404, "not found")

        start, end, code = 0, max(0, size - 1), 200
        rh = (range_header or "").strip()
        if rh:
            if not rh.lower().startswith("bytes="):
                return Response(
                    416, b"", "text/plain", {"Content-Range": f"bytes */{size}"}
                )
            spec = rh[6:].strip()
            if "," in spec or "-" not in spec or size == 0:
                return Response(
                    416, b"", "text/plain", {"Content-Range": f"bytes */{size}"}
                )
            a_raw, _, b_raw = spec.partition("-")
            a, b = a_raw.strip(), b_raw.strip()
            if not a and not b:
                return Response(
                    416, b"", "text/plain", {"Content-Range": f"bytes */{size}"}
                )
            if not a:
                if not b.isdigit():
                    return Response(
                        416, b"", "text/plain", {"Content-Range": f"bytes */{size}"}
                    )
                suffix = int(b)
                if suffix <= 0:
                    return Response(
                        416, b"", "text/plain", {"Content-Range": f"bytes */{size}"}
                    )
                start = max(0, size - suffix)
                end = size - 1
            else:
                if not a.isdigit() or (b and not b.isdigit()):
                    return Response(
                        416, b"", "text/plain", {"Content-Range": f"bytes */{size}"}
                    )
                start = int(a)
                end = min(int(b), size - 1) if b else size - 1
                if start >= size or start > end or (b and int(b) < start):
                    return Response(
                        416, b"", "text/plain", {"Content-Range": f"bytes */{size}"}
                    )
            code = 206

        length = 0 if size == 0 else (end - start + 1)

        def it():
            with open(path, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    data = f.read(min(chunk, left))
                    if not data:
                        break
                    left -= len(data)
                    yield data

        hdrs = {
            "Accept-Ranges": "bytes",
            "Content-Disposition": _content_disposition(filename),
            "Cache-Control": "no-store",
        }
        if code == 206:
            hdrs["Content-Range"] = f"bytes {start}-{end}/{size}"
        return Response(
            code,
            b"",
            ctype or mimetypes.guess_type(str(path))[0] or "application/octet-stream",
            hdrs,
            stream=it(),
            length=length,
        )

    @staticmethod
    def file(
        path: Path, ctype: str | None = None, cache: str = "no-cache"
    ) -> Response:
        try:
            body = path.read_bytes()
        except OSError:
            return Ctx.error(404, "not found")
        ctype = ctype or mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        return Response(200, body, ctype, {"Cache-Control": cache})


def _musicbrainz_busy(exc: Exception) -> Response:
    log.info("musicbrainz deferred: %s", exc)
    return Ctx.json(503, {"error": "MusicBrainz is busy", "retry": True})


# The one place an upstream client's failure becomes an HTTP response, for a route
# that cannot go on without the client and so lets its error escape.
_UPSTREAM_FAILURE: dict[type[Exception], Callable[[Exception], Response]] = {
    MBUnavailable: _musicbrainz_busy,
    SlskdError: lambda exc: Ctx.error(502, f"slskd: {exc}"),
    YtMusicError: lambda exc: Ctx.error(502, str(exc)),
    DockerError: lambda exc: Ctx.error(502, str(exc)),
}
_UPSTREAM_ERRORS = tuple(_UPSTREAM_FAILURE)


def answer(route: Callable[[Ctx], Response], ctx: Ctx) -> Response:
    """What *route* answers *ctx*. A service refusal it lets escape (routes
    leave them to this) is answered with its kind's status, its message as
    the error and its detail beside it; an upstream client's failure, with
    that client's status and message (``_UPSTREAM_FAILURE``)."""
    try:
        return route(ctx)
    except Refused as exc:
        return Ctx.json(refusal_status(exc.kind), {"error": str(exc), **exc.detail})
    except _UPSTREAM_ERRORS as exc:
        kind = next(k for k in _UPSTREAM_FAILURE if isinstance(exc, k))
        return _UPSTREAM_FAILURE[kind](exc)
