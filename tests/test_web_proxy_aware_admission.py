"""Admission behind a reverse proxy: per-client request slots, a handler-only
global cap, connection caps that do not count a trusted proxy as one
client, and a cap on refusals draining their input (R1 A-02, A-16, A-19, A-26).

Real sockets; the TCP peer is loopback, which the shipped default trusts as a
proxy, so ``X-Forwarded-For`` names the client.
"""
from __future__ import annotations

import socket
import struct
import threading
import time
import unittest
from contextlib import ExitStack
from unittest import mock

from huntarr.config import clear_config_cache
from huntarr.web import router
from huntarr.web import server as server_mod
from huntarr.web.context import Ctx, Response
from huntarr.web.router import Perm
from tests.test_web_request_gating import _LiveServer

_SLOW_LOGIN = (
    b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Forwarded-For: %s\r\n"
    b"Content-Type: application/json\r\nContent-Length: 100\r\n\r\n{"
)


class _AdmissionCase(_LiveServer):
    def setUp(self) -> None:
        super().setUp()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

    def _start_with(self, **limits: float) -> None:
        for name, value in limits.items():
            self.stack.enter_context(mock.patch.object(server_mod, name, value))
        self._start()

    def _route(self, path: str, fn) -> None:
        self.stack.enter_context(
            mock.patch.dict(router._EXACT["GET"], {path: (fn, Perm("public", False))})
        )

    def _connect(self, **opts: int) -> socket.socket:
        s = socket.socket()
        for opt, value in opts.items():
            s.setsockopt(socket.SOL_SOCKET, getattr(socket, opt), value)
        s.settimeout(3)
        s.connect(("127.0.0.1", self.port))
        self.addCleanup(s.close)
        return s

    def _slow_login(self, client: str) -> socket.socket:
        s = self._connect()
        s.sendall(_SLOW_LOGIN % client.encode())
        return s

    def _get(self, path: str, client: str | None = None) -> int:
        """Status of a fresh GET; 0 if the server reset the connection."""
        xff = f"X-Forwarded-For: {client}\r\n" if client else ""
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as s:
            try:
                s.sendall(
                    f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n{xff}Connection: close\r\n\r\n".encode()
                )
            except OSError:
                pass  # refused at accept: the 503 may already be waiting
            try:
                head = s.recv(4096)
            except (ConnectionResetError, BrokenPipeError):
                return 0
        return int(head.split(b" ", 2)[1]) if head else 0

    def _counts(self) -> tuple[int, int, int, int]:
        """Slots held per admission stage (connections, client requests, in
        flight, draining)."""
        srv = self.server
        return tuple(
            stage.held() for stage in (srv.connections, srv.requests, srv.inflight, srv.lingering)
        )

    def _await_held(self, n: int) -> None:
        """Wait until *n* requests hold a per-client request slot: their slow
        bodies are being read."""
        deadline = time.monotonic() + 5
        while self._counts()[1] < n and time.monotonic() < deadline:
            time.sleep(0.02)

    def _await_idle(self) -> tuple[int, int, int, int]:
        deadline = time.monotonic() + 5
        while (counts := self._counts()) != (0, 0, 0, 0) and time.monotonic() < deadline:
            time.sleep(0.05)
        return counts


class PerClientRequestSlotTests(_AdmissionCase):
    def test_slow_bodies_from_one_proxied_client_leave_others_served(self) -> None:
        """A-02: 16 slow login bodies from one client behind the proxy hold that
        client's request slots only; another client behind the proxy is served."""
        self._start()
        for _ in range(16):
            self._slow_login("203.0.113.66")
        self._await_held(16)
        self.assertEqual(
            self._get("/healthz", "198.51.100.7"),
            200,
            "A-02: one proxied client's slow bodies refused every other proxied user",
        )

    def test_one_proxied_client_cannot_exceed_its_request_slots(self) -> None:
        """A-02: the per-client cap still binds the client the proxy names."""
        self._start_with(_MAX_REQUESTS_PER_CLIENT=2)
        self._slow_login("203.0.113.66")
        self._slow_login("203.0.113.66")
        self._await_held(2)
        self.assertEqual(self._get("/healthz", "203.0.113.66"), 503)
        self.assertEqual(self._get("/healthz", "198.51.100.7"), 200)

    def test_ipv6_clients_share_request_slots_per_64(self) -> None:
        """A-16: request slots count an IPv6 client by its /64, as the throttle does."""
        self._start_with(_MAX_REQUESTS_PER_CLIENT=1)
        self._slow_login("2001:db8:0:1::1")
        self._await_held(1)
        self.assertEqual(
            self._get("/healthz", "2001:db8:0:1::2"),
            503,
            "A-16: a second address in the same /64 got its own request slot",
        )
        self.assertEqual(self._get("/healthz", "2001:db8:0:2::1"), 200)


class ConnectionCapTests(_AdmissionCase):
    def test_trusted_proxy_connections_are_not_capped_per_peer(self) -> None:
        """A-02: a trusted proxy's keep-alive connections count toward the total
        cap only; the per-peer cap would make the proxy one client."""
        self._start_with(_MAX_CONNECTIONS_PER_IP=2, _IDLE_TIMEOUT_S=5.0)
        for _ in range(3):
            self._connect()
        self.assertEqual(
            self._get("/healthz", "198.51.100.7"),
            200,
            "A-02: the per-peer connection cap refused a trusted proxy",
        )

    def test_untrusted_peer_connections_are_still_capped(self) -> None:
        """A-02: the per-peer connection cap still binds peers that are not proxies."""
        with mock.patch.dict("os.environ", {"HUNTARR_TRUSTED_PROXIES": "10.9.9.9/32"}):
            clear_config_cache()
            self._start_with(_MAX_CONNECTIONS_PER_IP=2, _IDLE_TIMEOUT_S=5.0)
            self._connect()
            self._connect()
            self.assertEqual(self._get("/healthz"), 503)

    def test_ipv6_peers_share_the_per_peer_cap_per_64(self) -> None:
        """A-16, A-29: connections from untrusted IPv6 peers are counted by
        their /64 at accept, as requests and the throttle count them."""
        self._start_with(_MAX_CONNECTIONS_PER_IP=2)

        def accept(peer: str) -> socket.socket:
            ours, theirs = socket.socketpair()
            ours.settimeout(1)
            self.addCleanup(ours.close)
            self.server.process_request(theirs, (peer, 40000, 0, 0))
            return ours

        def healthz(s: socket.socket) -> bytes:
            try:
                s.sendall(b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            except OSError:
                pass  # refused at accept: the 503 is already waiting
            try:
                return s.recv(4096)[:12]
            except OSError:
                return b""

        accept("2001:db8:0:1::1")
        accept("2001:db8:0:1::2")
        self.assertEqual(
            healthz(accept("2001:db8:0:1::3")),
            b"HTTP/1.1 503",
            "A-16: a third address in the same /64 got connections of its own",
        )
        self.assertEqual(healthz(accept("2001:db8:0:2::1")), b"HTTP/1.1 200")


class LingerTests(_AdmissionCase):
    def test_refusals_left_draining_cannot_fill_the_server(self) -> None:
        """A-26: a refusal that leaves its body unread drains it before closing,
        holding a connection but no request slot. Behind the proxy only the
        total connection cap bounds that, so drains are capped on their own:
        one client's trickling refusals leave room for another client."""
        self._start_with(_MAX_CONNECTIONS=40, _LINGER_S=30.0)
        trickle = (
            b"POST /api/apply HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Forwarded-For: 203.0.113.66\r\n"
            b"Content-Type: application/json\r\nContent-Length: 1000\r\n\r\n{"
        )
        for _ in range(40):
            s = self._connect()
            s.sendall(trickle)
            self.assertTrue(s.recv(4096).startswith(b"HTTP/1.1 401 "))
        deadline = time.monotonic() + 2
        while self._counts()[0] >= 40 and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(
            self._get("/healthz", "198.51.100.7"),
            200,
            "A-26: one proxied client's draining refusals took every connection",
        )


class GlobalInFlightTests(_AdmissionCase):
    def test_unread_response_holds_no_global_slot(self) -> None:
        """A-02: the global in-flight cap covers handler execution only; a client
        that never reads its response does not hold a slot."""
        big = Response(200, b"x" * 8_000_000, "application/octet-stream", {})
        self._route("/api/_test/big", lambda _ctx: big)
        self._route("/api/_test/ok", lambda _ctx: Ctx.json(200, {"ok": True}))
        self._start_with(_MAX_INFLIGHT=1)
        stuck = self._connect(SO_RCVBUF=4096)
        stuck.sendall(b"GET /api/_test/big HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        stuck.recv(1, socket.MSG_PEEK)  # the response has begun: the handler is done
        self.assertEqual(
            self._get("/api/_test/ok"),
            200,
            "A-02: a response stuck in its write held the global in-flight slot",
        )

    def test_unread_response_still_holds_its_request_slot(self) -> None:
        """A-02, A-29: the client's request slot covers writing the response, so
        responses a client never reads count against that client's slots."""
        big = Response(200, b"x" * 8_000_000, "application/octet-stream", {})
        self._route("/api/_test/big", lambda _ctx: big)
        self._start()
        stuck = self._connect(SO_RCVBUF=4096)
        stuck.sendall(b"GET /api/_test/big HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        stuck.recv(1, socket.MSG_PEEK)  # the response has begun, and cannot finish
        self.assertEqual(
            self.server.requests.held("127.0.0.1"),
            1,
            "A-29: the request slot was released before the response was written",
        )

    def test_handler_exceptions_release_their_slots(self) -> None:
        """A-19: a handler that raises still releases its in-flight slot."""
        def boom(_ctx):
            raise RuntimeError("injected")

        self._route("/api/_test/boom", boom)
        self._route("/api/_test/ok", lambda _ctx: Ctx.json(200, {"ok": True}))
        self._start_with(_MAX_INFLIGHT=1, _MAX_REQUESTS_PER_CLIENT=1)
        with self.assertLogs("huntarr.webui", "ERROR"):
            for _ in range(3):
                self.assertEqual(self._get("/api/_test/boom"), 500)
        self.assertEqual(self._get("/api/_test/ok"), 200, "A-19: a raising handler leaked its slot")


class AdmissionLeakTests(_AdmissionCase):
    def test_counters_return_to_zero_after_hostile_traffic(self) -> None:
        """A-02: resets, timeouts, garbage, refused bodies and handler exceptions
        all hand back every connection, request and in-flight slot."""
        def boom(_ctx):
            raise RuntimeError("injected")

        self._route("/api/_test/boom", boom)
        self._start_with(_IDLE_TIMEOUT_S=0.3, _SOCKET_TIMEOUT_S=0.4, _LINGER_S=0.2)

        def rst(s: socket.socket) -> None:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            s.close()

        def scenario(k: int) -> None:
            try:
                s = socket.create_connection(("127.0.0.1", self.port), timeout=3)
                if k == 0:
                    rst(s)
                elif k == 1:
                    s.sendall(b"GET /healthz HTTP/1.1\r\nHo")
                    time.sleep(0.05)
                    rst(s)
                elif k == 2:
                    s.sendall(_SLOW_LOGIN % b"203.0.113.9")
                    time.sleep(0.05)
                    rst(s)
                elif k == 3:
                    s.sendall(b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03" + b"\x00" * 200)
                    s.close()
                elif k == 4:
                    s.sendall(b"GET /static/app.js HTTP/1.1\r\nHost: x\r\n\r\n")
                    rst(s)
                elif k == 5:
                    s.sendall(
                        b"POST /api/apply HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                        b"Content-Length: 500000\r\n\r\n"
                    )
                    s.shutdown(socket.SHUT_WR)
                    s.recv(100)
                    s.close()
                elif k == 6:
                    s.recv(10)
                    s.close()
                elif k == 7:
                    s.sendall(b"GET /static/app.css HTTP/1.1\r\nHost: x\r\n\r\n" * 20)
                    time.sleep(0.02)
                    rst(s)
                elif k == 8:
                    s.sendall(b"GET /api/_test/boom HTTP/1.1\r\nHost: x\r\n\r\n")
                    s.recv(100)
                    s.close()
                else:
                    s.sendall(b"GET http://[/x HTTP/1.1\r\nHost: x\r\n\r\n")
                    s.recv(100)
                    s.close()
            except OSError:
                pass

        with self.assertLogs("huntarr.webui", "DEBUG"):
            threads = [threading.Thread(target=scenario, args=(i % 10,)) for i in range(60)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            self.assertEqual(self._await_idle(), (0, 0, 0, 0), "A-02: admission counters leaked")


if __name__ == "__main__":
    unittest.main()
