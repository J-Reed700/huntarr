"""Request-size limits, header-block hygiene and peer-caused errors on the real
UI server, and the answers that survive refusals (R1 A-01, A-07, A-12, A-13,
A-20, A-21)."""
from __future__ import annotations

import contextlib
import io
import json
import logging
import socket
import struct
import time
import unittest
from unittest import mock

from music_scout.web import router
from music_scout.web import server as server_mod
from music_scout.web.context import Response
from music_scout.web.framing import RequestReader
from music_scout.web.router import Perm
from tests.test_web_request_gating import _WithUsers


def _exchange(port: int, raw: bytes, *, wait: float = 2.0) -> tuple[bytes, bool]:
    """Send *raw*; return what came back and whether the server closed."""
    with socket.create_connection(("127.0.0.1", port), timeout=wait) as s:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            s.sendall(raw)
        got = b""
        try:
            while chunk := s.recv(65536):
                got += chunk
        except TimeoutError:
            return got, False
        except ConnectionResetError:
            return got, True
    return got, True


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def at_least(self, level: int) -> list[logging.LogRecord]:
        return [r for r in self.records if r.levelno >= level]


class HeaderBlockLimitTests(_WithUsers):
    def test_oversized_header_line_gets_431_and_close(self) -> None:
        """A-01: one header line past 8 KiB is refused with 431 and a close."""
        got, closed = _exchange(
            self.port,
            b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Pad: " + b"a" * 9000 + b"\r\n\r\n",
        )
        self.assertTrue(
            got.startswith(b"HTTP/1.1 431"), f"A-01: a 9 KB header line was accepted: {got[:60]!r}"
        )
        self.assertTrue(closed, "A-01: connection kept open after 431")

    def test_header_block_past_its_byte_budget_gets_431_and_close(self) -> None:
        """A-01: header lines under the line limit but over 32 KiB together → 431."""
        lines = b"".join(b"X-Pad-%d: %s\r\n" % (i, b"a" * 1000) for i in range(40))
        got, closed = _exchange(
            self.port, b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n" + lines + b"\r\n"
        )
        self.assertTrue(
            got.startswith(b"HTTP/1.1 431"), f"A-01: a 40 KB header block was accepted: {got[:60]!r}"
        )
        self.assertTrue(closed, "A-01: connection kept open after 431")

    def test_too_many_header_fields_get_431_and_close(self) -> None:
        """A-01: more header fields than the field cap → 431 and a close."""
        lines = b"".join(b"X-F%d: 1\r\n" % i for i in range(80))
        got, closed = _exchange(
            self.port, b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n" + lines + b"\r\n"
        )
        self.assertTrue(
            got.startswith(b"HTTP/1.1 431"), f"A-01: 80 header fields were accepted: {got[:60]!r}"
        )
        self.assertTrue(closed, "A-01: connection kept open after 431")

    def test_oversized_request_line_gets_414_and_close(self) -> None:
        """A-01: a request line past 8 KiB is refused with 414 and a close."""
        got, closed = _exchange(
            self.port,
            b"GET /healthz?" + b"a" * 9000 + b" HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
        )
        self.assertTrue(
            got.startswith(b"HTTP/1.1 414"), f"A-01: a 9 KB request line was accepted: {got[:60]!r}"
        )
        self.assertTrue(closed, "A-01: connection kept open after 414")

    def test_header_block_within_the_limits_is_served(self) -> None:
        """A-01: a large but legal block (30 lines, 27 KB) is still served."""
        lines = b"".join(b"X-Pad-%d: %s\r\n" % (i, b"a" * 900) for i in range(30))
        got, _closed = _exchange(
            self.port,
            b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n" + lines + b"\r\n",
        )
        self.assertTrue(got.startswith(b"HTTP/1.1 200"), got[:60])

    def test_obs_fold_header_line_is_refused(self) -> None:
        """A-12: a header line starting with SP or HT (obs-fold) → 400 and a close."""
        for fold in (b" folded", b"\tfolded"):
            with self.subTest(fold=fold):
                got, closed = _exchange(
                    self.port,
                    b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\nX-A: a\r\n" + fold + b"\r\n\r\n",
                )
                self.assertTrue(
                    got.startswith(b"HTTP/1.1 400") and b"malformed request headers" in got,
                    f"A-12: obs-fold header accepted: {got[:60]!r}",
                )
                self.assertTrue(closed, "A-12: connection kept open after an obs-fold refusal")

    def test_empty_content_length_is_refused(self) -> None:
        """A-20: an empty Content-Length value is invalid framing: 400 and a close."""
        got, closed = _exchange(
            self.port,
            b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\nContent-Length: \r\n\r\n",
        )
        self.assertTrue(
            got.startswith(b"HTTP/1.1 400") and b"invalid Content-Length" in got,
            f"A-20: empty Content-Length taken as 0: {got[:80]!r}",
        )
        self.assertTrue(closed)

    def test_header_values_are_padded_by_spaces_and_tabs_only(self) -> None:
        """A-32: only spaces and tabs pad a header value (RFC 9110 OWS). A
        Content-Length padded with a no-break space or a vertical tab is not a
        length, and a Transfer-Encoding of one is not absent."""
        for head, status in (
            (b"Content-Length: \xa02", b"400"),
            (b"Content-Length: 2\x0b", b"400"),
            (b"Transfer-Encoding: \xa0", b"411"),
        ):
            with self.subTest(head=head):
                got, closed = _exchange(
                    self.port,
                    b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    b"Content-Type: application/json\r\n" + head + b"\r\n\r\n{}",
                )
                self.assertTrue(
                    got.startswith(b"HTTP/1.1 " + status),
                    f"A-32: {head!r} was read as padding: {got[:60]!r}",
                )
                self.assertTrue(closed)

    def test_content_length_past_any_limit_is_413(self) -> None:
        """A-20: a Content-Length longer than any accepted size (5000 digits,
        past int()'s own limit) is 413 and a close."""
        got, closed = _exchange(
            self.port,
            b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\nContent-Length: " + b"9" * 5000 + b"\r\n\r\n",
        )
        self.assertTrue(
            got.startswith(b"HTTP/1.1 413"),
            f"A-20: a 5000-digit Content-Length answered {got[:60]!r}",
        )
        self.assertTrue(closed)


class RefusedUploadTests(_WithUsers):
    def _assert_answered(self, request: bytes, status: bytes) -> None:
        """*request* is refused with *status*, and the answer survives: the
        input left unread is drained before the close, not reset. (The stdlib
        answers a version it does not speak without a status line.)"""
        got = b""
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            try:
                s.sendall(request)
                while chunk := s.recv(65536):
                    got += chunk
            except (ConnectionResetError, BrokenPipeError):
                self.fail(f"A-13: connection reset before the {status.decode()} was read")
            except TimeoutError:
                self.fail(f"A-13: refused request neither answered nor closed; got {got[:40]!r}")
        self.assertTrue(
            got.startswith(b"HTTP/1.1 " + status) or b"Error code: " + status in got, got[:80]
        )

    def test_refusals_of_unknown_length_drain_what_follows(self) -> None:
        """A-13: a request refused over framing that leaves the body length
        unknown (obs-fold, Transfer-Encoding, two Content-Lengths) still gets
        its answer."""
        body = b"a" * 1_500_000
        for head, status in (
            (b"X-A: a\r\n folded\r\nContent-Length: %d\r\n" % len(body), b"400"),
            (b"Transfer-Encoding: chunked\r\n", b"411"),
            (b"Content-Length: 5\r\nContent-Length: %d\r\n" % len(body), b"400"),
        ):
            with self.subTest(head=head):
                for _ in range(3):
                    self._assert_answered(
                        b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                        b"Content-Type: application/json\r\n" + head + b"\r\n" + body,
                        status,
                    )

    def test_stdlib_refusals_drain_what_follows(self) -> None:
        """A-13: the stdlib's own refusals (an unknown method, an HTTP version
        it does not speak, a method it refuses after a header block cut at its
        limit) also get their answer."""
        body = b"a" * 1_500_000
        fields = b"".join(b"X-F%d: 1\r\n" % i for i in range(80))
        for request, status in (
            (b"BREW /x HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: %d\r\n" % len(body), b"501"),
            (b"POST /x HTTP/2.0\r\nHost: 127.0.0.1\r\nContent-Length: %d\r\n" % len(body), b"505"),
            (b"BREW /x HTTP/1.1\r\nHost: 127.0.0.1\r\n" + fields, b"501"),
        ):
            with self.subTest(request=request[:16]):
                for _ in range(3):
                    self._assert_answered(request + b"\r\n" + body, status)

    def test_over_limit_upload_receives_its_413(self) -> None:
        """A-13: an upload past the body limit gets the 413 (drained, FIN), not a reset."""
        body = b"a" * 1_500_000
        request = (
            b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
        )
        for _ in range(3):
            got = b""
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
                try:
                    s.sendall(request)
                    while chunk := s.recv(65536):
                        got += chunk
                except (ConnectionResetError, BrokenPipeError):
                    self.fail(f"A-13: connection reset before the 413 was read; got {got[:40]!r}")
                except TimeoutError:
                    self.fail(f"A-13: refused upload neither answered nor closed; got {got[:40]!r}")
            self.assertTrue(got.startswith(b"HTTP/1.1 413"), got[:80])

    def test_refused_body_is_drained_in_bounded_chunks(self) -> None:
        """A-21: the drain after a refusal reads at most 64 KiB at a time."""
        body = json.dumps({"x": "a" * 500_000}).encode()
        real_read = io.BufferedReader.read
        sizes: list[int] = []

        def recording(reader, n=-1):
            sizes.append(n)
            return real_read(reader, n)

        with mock.patch.object(RequestReader, "read", recording):
            got, _closed = _exchange(
                self.port,
                b"POST /api/apply HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: %d\r\n\r\n%s" % (len(body), body),
                wait=5.0,
            )
        self.assertTrue(got.startswith(b"HTTP/1.1 401"), got[:80])
        self.assertTrue(sizes, "the refused body was never drained")
        self.assertLessEqual(
            max(sizes), 65_536, f"A-21: the drain read {max(sizes)} bytes in one call"
        )


class PeerCausedErrorTests(_WithUsers):
    def setUp(self) -> None:
        super().setUp()
        self.logs = _Records()
        logger = logging.getLogger("music_scout.webui")
        logger.addHandler(self.logs)
        self.addCleanup(logger.removeHandler, self.logs)

    def _await_log(self, level: int, seconds: float = 3.0) -> None:
        deadline = time.monotonic() + seconds
        while not self.logs.at_least(level) and time.monotonic() < deadline:
            time.sleep(0.02)

    def _await_connections_closed(self) -> None:
        """Wait until every connection is handed back, so all it logs is in."""
        deadline = time.monotonic() + 5
        while self.server.connections.held() and time.monotonic() < deadline:
            time.sleep(0.02)

    def _assert_no_error_logs(self, what: str) -> None:
        errors = [r.getMessage() for r in self.logs.at_least(logging.ERROR)]
        self.assertEqual(errors, [], f"A-07: {what} was logged as a server error")
        traces = [r.getMessage() for r in self.logs.records if r.exc_info]
        self.assertEqual(traces, [], f"A-07: {what} was logged with a traceback")

    def test_deeply_nested_json_is_an_invalid_body(self) -> None:
        """A-07: JSON nested past the recursion limit is 'invalid JSON body' (400)."""
        body = b"[" * 200_000 + b"]" * 200_000
        got, _closed = _exchange(
            self.port,
            b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\nConnection: close\r\n"
            b"Content-Length: %d\r\n\r\n%s" % (len(body), body),
            wait=5.0,
        )
        self.assertTrue(
            got.startswith(b"HTTP/1.1 400") and b"invalid JSON body" in got,
            f"A-07: deep JSON was not answered 400: {got[:80]!r}",
        )
        self._assert_no_error_logs("deeply nested JSON")

    def test_unparsable_request_target_gets_400(self) -> None:
        """A-07: a target urlparse cannot split is the client's error (400), not a 500."""
        got, closed = _exchange(self.port, b"GET http://[/x HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        self.assertTrue(
            got.startswith(b"HTTP/1.1 400"), f"A-07: unparsable target answered {got[:40]!r}"
        )
        self.assertTrue(closed)
        self._assert_no_error_logs("an unparsable request target")

    def test_peer_reset_during_body_read_is_one_warning(self) -> None:
        """A-07: a client resetting mid-body is logged as one WARNING line, no traceback."""
        s = socket.create_connection(("127.0.0.1", self.port), timeout=3)
        s.sendall(
            b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\nContent-Length: 100\r\n\r\n{"
        )
        time.sleep(0.1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        s.close()
        self._await_log(logging.WARNING)
        self._assert_no_error_logs("a peer reset during the body read")
        self._await_connections_closed()
        self.assertEqual(
            len(self.logs.at_least(logging.WARNING)), 1, [r.getMessage() for r in self.logs.records]
        )

    def test_failed_continue_write_is_one_warning_and_no_answer(self) -> None:
        """A-07: a client gone before its "100 Continue" can be written is one
        WARNING line: no traceback, and no 500 attempted on the dead stream."""
        real = server_mod._Handler.send_response_only

        def gone_at_continue(handler, code, message=None):
            if code == 100:
                raise ConnectionResetError(54, "Connection reset by peer")
            return real(handler, code, message)

        with mock.patch.object(server_mod._Handler, "send_response_only", gone_at_continue):
            got, _closed = _exchange(
                self.port,
                b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\nExpect: 100-continue\r\n"
                b"Content-Length: 20\r\n\r\n",
            )
            self._await_log(logging.WARNING)
        self._assert_no_error_logs("a failed 100 Continue")
        self.assertNotIn(b"HTTP/1.1 500", got, "A-07: a 500 was attempted after the client left")
        self._await_connections_closed()
        self.assertEqual(
            len(self.logs.at_least(logging.WARNING)), 1, [r.getMessage() for r in self.logs.records]
        )

    def test_response_write_timeout_is_one_warning_and_no_second_write(self) -> None:
        """A-07: a response the client never reads times out as one WARNING line;
        no 500 is attempted on the dead stream."""
        big = Response(200, b"x" * 8_000_000, "application/octet-stream", {})
        route = {"/api/_test/big": (lambda _ctx: big, Perm("public", False))}
        with (
            mock.patch.dict(router._EXACT["GET"], route),
            mock.patch.object(server_mod, "_SOCKET_TIMEOUT_S", 0.3),
        ):
            s = socket.socket()
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            s.settimeout(5)
            s.connect(("127.0.0.1", self.port))
            with s:
                s.sendall(b"GET /api/_test/big HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                self._await_log(logging.WARNING, seconds=5.0)
                got = b""
                try:
                    while chunk := s.recv(1 << 20):
                        got += chunk
                except (ConnectionResetError, TimeoutError):
                    pass
        self._assert_no_error_logs("a response write timeout")
        self.assertEqual(
            len(self.logs.at_least(logging.WARNING)), 1, [r.getMessage() for r in self.logs.records]
        )
        self.assertEqual(got.count(b"HTTP/1.1 "), 1, "A-07: a second response was written")


if __name__ == "__main__":
    unittest.main()
