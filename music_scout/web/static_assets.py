"""Static asset serving with bounded ETag cache (Layer 5)."""
from __future__ import annotations

import hashlib
import mimetypes
import os
import threading
from pathlib import Path

from music_scout.core import domain
from music_scout.infra.ttl_cache import TTLCache
from music_scout.web.context import Ctx, Response

STATIC_DIR = Path(__file__).parent / "static"
_DEFAULT_MAX_ETAGS = 256
_ETAG_TTL_S = 86_400.0


class StaticAssetStore:
    """Symlink-confined static file store with a bounded ``TTLCache`` for ETags."""

    def __init__(
        self,
        static_dir: Path = STATIC_DIR,
        *,
        max_keys: int = _DEFAULT_MAX_ETAGS,
        etag_ttl_s: float = _ETAG_TTL_S,
    ) -> None:
        self.static_dir = static_dir
        self._cache = TTLCache(max_keys=max_keys)
        self._etag_ttl_s = etag_ttl_s
        self.lock = threading.Lock()

    def clear(self) -> None:
        """Drop all cached ETags."""
        self._cache.clear()

    def _etag_for(self, etag_key: str, mtime_ns: int, size: int, ver: str) -> str:
        cache_key = (etag_key, mtime_ns, size)
        return self._cache.get(
            cache_key,
            self._etag_ttl_s,
            lambda: (
                '"'
                + hashlib.md5(
                    f"{mtime_ns}:{size}:{ver}".encode(),
                    usedforsecurity=False,
                ).hexdigest()[:16]
                + '"'
            ),
        )

    def serve(
        self,
        rel: str,
        *,
        if_none_match: str = "",
        shell: bool = False,
        version: str = "",
    ) -> Response:
        """Serve *rel* from ``static_dir`` with ETag 304 support and optional shell version."""
        if "\x00" in rel:
            return Ctx.error(404, "not found")
        rel_norm = os.path.normpath(rel).lstrip("/")
        if rel_norm.startswith(".."):
            return Ctx.error(404, "not found")
        p = domain.resolve_under(self.static_dir, self.static_dir / rel_norm)
        if p is None or not p.is_file():
            return Ctx.error(404, "not found")
        try:
            st = p.stat()
        except OSError:
            return Ctx.error(404, "not found")
        ver = version if shell else ""
        etag_key = f"{rel_norm}:shell:{ver}" if shell else rel_norm
        etag = self._etag_for(etag_key, st.st_mtime_ns, st.st_size, ver)
        if if_none_match == etag:
            return Response(
                304, b"", "text/plain", {"ETag": etag, "Cache-Control": "no-cache"}
            )
        ctype = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
        if p.suffix == ".js":
            ctype = "text/javascript"
        try:
            body = p.read_bytes()
        except OSError:
            return Ctx.error(404, "not found")
        if shell:
            body = body.replace(b"{{VERSION}}", ver.encode())
        return Response(
            200,
            body,
            f"{ctype}; charset=utf-8" if ctype.startswith("text/") else ctype,
            {"ETag": etag, "Cache-Control": "no-cache"},
        )


__all__ = ["STATIC_DIR", "StaticAssetStore"]
