"""Request framing for the UI server: bounded request-line and header reading,
Content-Length checks, the body read and the drain of a refused body.

Layer 5 — stdlib only. Everything here is about where one request ends and
the next begins, which a proxy in front must see the same way.
"""
from __future__ import annotations

import io
import json
import socket
import time
from email.message import Message
from typing import Any

MAX_LINE = 8_192              # request line, and each header line
MAX_HEADER_BYTES = 32_768     # all header lines together
MAX_HEADER_FIELDS = 64        # header lines (the stdlib allows 100)
DRAIN_CHUNK = 65_536          # one read while draining a refused body
_MAX_LENGTH_DIGITS = 18       # a longer Content-Length is past any body limit

_BODY_METHODS = ("POST", "PUT", "PATCH")
_END_OF_HEADERS = (b"\r\n", b"\n", b"")


class DeadlineReader(io.RawIOBase):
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


class RequestReader(io.BufferedReader):
    """Buffered request input that bounds and vets the request line and headers.

    Lines are the request line and the headers (bodies are read with ``read``).
    A request line past ``MAX_LINE`` is cut there and flagged
    ``line_too_long``; a header block past its limits is ended early and
    flagged ``overflow``. Either way the handler refuses the request and closes
    rather than parse what is left. It also notes what a proxy in front may
    frame differently: a bare CR (Python's parser takes it as a line break) and
    an obs-fold continuation line (``folded``).
    """

    line_too_long = overflow = bare_cr = folded = False
    _lines = _header_bytes = 0

    def start_request(self) -> None:
        self._lines = self._header_bytes = 0
        self.line_too_long = self.overflow = self.bare_cr = self.folded = False

    def readline(self, size: int | None = -1) -> bytes:
        cap = MAX_LINE + 1 if size is None or size < 0 else min(size, MAX_LINE + 1)
        line = super().readline(cap)
        self._lines += 1
        if self._lines == 1:
            self.line_too_long = len(line) > MAX_LINE
        elif line not in _END_OF_HEADERS:
            self._header_bytes += len(line)
            if (
                len(line) > MAX_LINE
                or self._header_bytes > MAX_HEADER_BYTES
                or self._lines - 1 > MAX_HEADER_FIELDS
            ):
                self.overflow = True
                return b"\r\n"  # end the block here; the rest stays unparsed
            if line[:1] in (b" ", b"\t"):
                self.folded = True
        end = 2 if line.endswith(b"\r\n") else 1 if line.endswith(b"\n") else 0
        if b"\r" in line[: len(line) - end]:
            self.bare_cr = True
        return line


class BodyError(Exception):
    """A request refused over its body or its framing.

    ``close``: the stream cannot be reused. ``peer_gone``: the client
    vanished, so there is nobody to answer.
    """

    def __init__(self, code: int, msg: str, *, close: bool = False, peer_gone: bool = False):
        super().__init__(msg)
        self.code = code
        self.msg = msg
        self.close = close
        self.peer_gone = peer_gone


def declared_length(headers: Message, reader: RequestReader, method: str, max_body: int) -> int:
    """The body length the request declares, once its framing is unambiguous.
    Every refusal here leaves the request's input unread."""
    # A header block the parser had to guess at (bare CR, obs-fold, a line
    # without a colon) may frame differently in a proxy in front: refuse it.
    if reader.bare_cr or reader.folded or headers.defects:
        raise BodyError(400, "malformed request headers", close=True)
    # Any Transfer-Encoding line, even an empty one: a proxy in front may give
    # it precedence over Content-Length and frame the request differently.
    if headers.get_all("Transfer-Encoding"):
        raise BodyError(411, "Transfer-Encoding not supported", close=True)
    # Only spaces and tabs pad a value (RFC 9110 OWS); str.strip() would also
    # take a no-break space or a vertical tab, which a proxy may not.
    cl_vals = [v.strip(" \t") for v in headers.get_all("Content-Length", [])]
    if len(cl_vals) > 1:
        raise BodyError(400, "multiple Content-Length headers", close=True)
    if not cl_vals:
        return 0
    # Digits only: int() would also take "+5", "1_0" and non-ASCII digits, and
    # an empty value is no length at all; a proxy may frame either differently.
    if not (cl_vals[0].isascii() and cl_vals[0].isdigit()):
        raise BodyError(400, "invalid Content-Length", close=True)
    if len(cl_vals[0]) > _MAX_LENGTH_DIGITS:  # and int() refuses past 4300 digits
        raise BodyError(413, "request body too large", close=True)
    length = int(cl_vals[0])
    if method not in _BODY_METHODS:
        if length > 0:
            raise BodyError(400, f"{method} body not supported", close=True)
        return 0
    if length > max_body:
        raise BodyError(413, "request body too large", close=True)
    return length


def read_body(reader: RequestReader, length: int) -> bytes:
    """Exactly *length* body bytes, or the BodyError that says why not."""
    try:
        raw = reader.read(length)
    except TimeoutError as exc:
        raise BodyError(408, "request body timed out", close=True) from exc
    except OSError as exc:
        raise BodyError(400, f"connection lost: {exc}", close=True, peer_gone=True) from exc
    if len(raw) != length:
        raise BodyError(400, "incomplete request body", close=True)
    return raw


MAX_JSON_DEPTH = 64


def _check_json_depth(text: str, max_depth: int = MAX_JSON_DEPTH) -> None:
    """Iterative O(n) nesting check so deep JSON never hits C ``_json`` stack overflow."""
    if text.count("[") + text.count("{") <= max_depth:
        return
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
        elif in_string:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            if depth > max_depth:
                raise BodyError(400, "invalid JSON body")
        elif ch in "]}" and depth > 0:
            depth -= 1


def parse_json(raw: bytes) -> dict[str, Any]:
    """A JSON request body as a dict (a non-object is wrapped as ``{"_": …}``)."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BodyError(400, "invalid JSON body") from exc
    _check_json_depth(text)
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise BodyError(400, "invalid JSON body") from exc
    return data if isinstance(data, dict) else {"_": data}


def drain(reader: RequestReader, budget: int) -> None:
    """Read and discard up to *budget* bytes, ``DRAIN_CHUNK`` at a time, until EOF."""
    while budget > 0:
        got = len(reader.read(min(budget, DRAIN_CHUNK)))
        if not got:
            return
        budget -= got


__all__ = [
    "DRAIN_CHUNK",
    "MAX_HEADER_BYTES",
    "MAX_HEADER_FIELDS",
    "MAX_JSON_DEPTH",
    "MAX_LINE",
    "BodyError",
    "DeadlineReader",
    "RequestReader",
    "declared_length",
    "drain",
    "parse_json",
    "read_body",
]
