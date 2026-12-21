"""Request context and HTTP response primitives (leaf module breaking web/server <-> web/routes cycle)."""
from __future__ import annotations

import json
import mimetypes
from pathlib import Path
from typing import Any

from music_scout.core.config import MusicScoutConfig
from music_scout.core.envparse import FALSE_WORDS, TRUE_WORDS
from music_scout.data.audit import RefusalTally, record_row
from music_scout.data.auth import Auth, Principal
from music_scout.infra.throttle import Throttle
from music_scout.web.errors import _UPSTREAM_FAILURE, answer, refusal_status
from music_scout.web.http_streaming import (
    Response,
)
from music_scout.web.http_streaming import (
    content_disposition as _content_disposition,
)
from music_scout.web.http_streaming import (
    stream_file as _stream_file,
)


def _json_default(o: Any) -> str:
    if isinstance(o, (bytes, bytearray)):
        return o.decode("utf-8", "replace")
    if isinstance(o, Path):
        return str(o)
    return str(o)


class Ctx:
    """Per-request context passed to route handlers."""

    def __init__(
        self,
        handler: Any,
        cfg: MusicScoutConfig,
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
        return _stream_file(path, filename, range_header, ctype, chunk)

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


__all__ = [
    "_UPSTREAM_FAILURE",
    "Ctx",
    "Response",
    "_content_disposition",
    "answer",
    "refusal_status",
]
