"""HTTP response primitive and RFC 9110 Range file streaming (Layer 5)."""
from __future__ import annotations

import mimetypes
from pathlib import Path
from urllib.parse import quote


class Response:
    """Immutable HTTP response payload or streaming body."""

    __slots__ = ("body", "code", "ctype", "headers", "length", "stream")

    def __init__(
        self,
        code: int,
        body: bytes,
        ctype: str,
        headers: dict[str, str] | None = None,
        stream=None,
        length: int = 0,
    ) -> None:
        self.code, self.body, self.ctype = code, body, ctype
        self.headers = headers or {}
        self.stream, self.length = stream, length


def content_disposition(filename: str) -> str:
    """Format an ASCII + RFC 5987 UTF-8 ``Content-Disposition: attachment`` header."""
    safe = (
        "".join(
            c if 32 <= ord(c) < 127 and c not in '"\\' else "_"
            for c in filename
        )
        or "download"
    )
    return f"attachment; filename=\"{safe}\"; filename*=UTF-8''{quote(filename)}"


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
        return Response(404, b'{"error": "not found"}', "application/json")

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
        "Content-Disposition": content_disposition(filename),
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


__all__ = ["Response", "content_disposition", "stream_file"]
