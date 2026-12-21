"""Connection admission and idle timeouts on the real UI server (SEC-5).

Real sockets against a server bound to port 0, with small patched limits.
"""
from __future__ import annotations

import os
import socket
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from unittest import mock

from music_scout.core.config import MusicScoutConfig, clear_config_cache
from music_scout.infra.db import reset_schema_cache
from music_scout.web import router
from music_scout.web import server as server_mod
from music_scout.web.context import Ctx
from music_scout.web.router import Perm
from music_scout.web.server import start_ui


class ConnectionLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        reset_schema_cache()
        clear_config_cache()
        self.addCleanup(reset_schema_cache)
        self.addCleanup(clear_config_cache)
        self.cfg = MusicScoutConfig.from_env()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

    def _start(self, **limits: float) -> None:
        for name, value in limits.items():
            self.stack.enter_context(mock.patch.object(server_mod, name, value))
        server = start_ui(MusicScoutConfig.from_env, host="127.0.0.1", port=0)
        assert server is not None
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]

    def _hold_route(self) -> tuple[threading.Event, threading.Event]:
        """GET /api/_test/hold: signals *entered*, then runs until *release*."""
        entered, release = threading.Event(), threading.Event()

        def hold(_ctx: Ctx) -> Ctx:
            entered.set()
            release.wait(3)
            return Ctx.json(200, {"ok": True})

        self.stack.enter_context(
            mock.patch.dict(router._EXACT["GET"], {"/api/_test/hold": (hold, Perm("public", False))})
        )
        return entered, release

    def _get(self, path: str) -> int:
        """Status of a fresh GET *path*; 0 if the server reset the connection."""
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=3) as s:
                s.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode())
                head = s.recv(4096)
        except (ConnectionResetError, BrokenPipeError):
            return 0
        return int(head.split(b" ", 2)[1])

    def _while_one_is_held(self, path: str) -> int:
        """Status of GET *path* while another request holds /api/_test/hold."""
        entered, release = self._hold_route()
        codes: list[int] = []
        busy = threading.Thread(target=lambda: codes.append(self._get("/api/_test/hold")))
        busy.start()
        try:
            self.assertTrue(entered.wait(3))
            return self._get(path)
        finally:
            release.set()
            busy.join(5)
            self.assertEqual(codes, [200])

    def _idle(self, n: int) -> list[socket.socket]:
        socks = [socket.create_connection(("127.0.0.1", self.port), timeout=3) for _ in range(n)]
        for s in socks:
            self.addCleanup(s.close)
        return socks

    def _healthz(self) -> int:
        return self._get("/healthz")

    def _greeting(self) -> bytes:
        """What a fresh connection receives before sending anything (a refusal, or nothing)."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=1) as s:
            try:
                return s.recv(4096)
            except TimeoutError:
                return b""

    def _eventually_200(self) -> int:
        deadline = time.monotonic() + 3
        while True:
            code = self._healthz()
            if code == 200 or time.monotonic() > deadline:
                return code
            time.sleep(0.02)

    def _assert_closed_by_server(self, s: socket.socket, what: str) -> None:
        s.settimeout(3)
        try:
            while s.recv(4096):
                pass
        except TimeoutError:
            self.fail(f"SEC-5: {what} was not closed by the idle timeout")

    def test_idle_connections_do_not_starve_requests(self) -> None:
        """SEC-5: concurrency is bounded per request, so idle sockets hold no slot."""
        self._start(_MAX_INFLIGHT=2, _IDLE_TIMEOUT_S=5.0)
        self._idle(4)
        self.assertEqual(self._healthz(), 200, "SEC-5: idle sockets starved /healthz")

    def test_in_flight_requests_are_still_bounded(self) -> None:
        """SEC-5: route handlers beyond _MAX_INFLIGHT are refused (A-02: the
        cap covers handler execution, so the second must reach a handler)."""
        self._start(_MAX_INFLIGHT=1)
        self.assertEqual(self._while_one_is_held("/api/_test/hold"), 503)

    def test_in_flight_requests_are_capped_per_client(self) -> None:
        """SEC-5: one client cannot take every request slot (A-02:
        _MAX_REQUESTS_PER_CLIENT, keyed on the client, not the TCP peer)."""
        self._start(_MAX_INFLIGHT=100, _MAX_REQUESTS_PER_CLIENT=1)
        self.assertEqual(
            self._while_one_is_held("/healthz"), 503, "SEC-5: per-client request cap not enforced"
        )

    def test_trickled_headers_hit_a_total_deadline(self) -> None:
        """SEC-5: headers trickled faster than any single read timeout still time out."""
        self._start(_IDLE_TIMEOUT_S=0.3)
        s = self._idle(1)[0]
        s.settimeout(0)
        started = time.monotonic()
        closed_after = None
        for byte in b"GET /healthz HTTP/1.1\r\nX-Pad: " + b"a" * 200:
            try:
                s.send(bytes([byte]))
                if s.recv(4096) == b"":
                    closed_after = time.monotonic() - started
                    break
            except BlockingIOError:
                pass
            except OSError:
                closed_after = time.monotonic() - started
                break
            if time.monotonic() - started > 2.0:
                break
            time.sleep(0.02)
        self.assertIsNotNone(
            closed_after, "SEC-5: a header trickle kept the connection open for 2 s"
        )
        self.assertLess(closed_after, 1.5)

    def test_idle_and_slow_header_connections_are_closed(self) -> None:
        """SEC-5: a short idle/header timeout applies before a request counts."""
        self._start(_IDLE_TIMEOUT_S=0.1)
        silent, slow = self._idle(2)
        slow.sendall(b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n")
        self._assert_closed_by_server(silent, "a silent connection")
        self._assert_closed_by_server(slow, "a connection stalled mid-headers")

        keepalive = self._idle(1)[0]
        keepalive.sendall(b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        self.assertTrue(keepalive.recv(4096).startswith(b"HTTP/1.1 200"))
        self._assert_closed_by_server(keepalive, "an idle keep-alive connection")

    def test_connections_per_ip_are_capped(self) -> None:
        """SEC-5: one peer cannot hold more than _MAX_CONNECTIONS_PER_IP sockets
        (A-02: loopback, a trusted proxy by default, is exempt, so trust another)."""
        env = mock.patch.dict(os.environ, {"MUSIC_SCOUT_TRUSTED_PROXIES": "10.9.9.9/32"})
        self.stack.enter_context(env)
        clear_config_cache()
        self._start(_MAX_CONNECTIONS=100, _MAX_CONNECTIONS_PER_IP=2, _IDLE_TIMEOUT_S=5.0)
        idle = self._idle(2)
        self.assertTrue(
            self._greeting().startswith(b"HTTP/1.1 503"), "SEC-5: per-IP connection cap not enforced"
        )
        idle[0].close()
        self.assertEqual(self._eventually_200(), 200)

    def test_total_connections_are_capped(self) -> None:
        """SEC-5: the server holds at most _MAX_CONNECTIONS sockets in total."""
        self._start(_MAX_CONNECTIONS=2, _MAX_CONNECTIONS_PER_IP=100, _IDLE_TIMEOUT_S=5.0)
        idle = self._idle(2)
        self.assertTrue(
            self._greeting().startswith(b"HTTP/1.1 503"), "SEC-5: total connection cap not enforced"
        )
        idle[1].close()
        self.assertEqual(self._eventually_200(), 200)


if __name__ == "__main__":
    unittest.main()
