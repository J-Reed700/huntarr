"""Who a request comes from and which host it names: forwarded hops with ports,
one host normaliser, the duplicate-Host rule and a warning for proxy trust
that is too broad (R1 A-03, A-10, A-11, A-19)."""
from __future__ import annotations

import logging
import os
import socket
import sqlite3
import tempfile
import unittest
from typing import ClassVar
from unittest import mock

from music_scout.core.config import MusicScoutConfig, clear_config_cache
from music_scout.core.netaddr import host_allowed, split_host
from music_scout.data import auth as authmod
from music_scout.web.server import start_ui
from tests.test_web_request_gating import _http_req, _LiveServer, _WithUsers


class ForwardedHopTests(_WithUsers):
    def _client_seen_for(self, hop: str) -> str:
        """The address a failed login through the loopback proxy is recorded under."""
        with mock.patch.object(authmod, "FAIL_DELAY", 0):
            st, _h, _d = _http_req(
                self.port,
                "POST",
                "/api/auth/login",
                body={"username": "nobody", "password": "wrong-pass-0000"},
                headers={"X-Forwarded-For": hop},
            )
        self.assertEqual(st, 401)
        with sqlite3.connect(self.cfg.state_db) as conn:
            return conn.execute(
                "SELECT ip FROM audit WHERE action='auth.login' ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]

    def test_hops_with_a_port_name_the_client(self) -> None:
        """A-10: 'ip:port' and '[ipv6]:port' hops (IIS ARR, Azure) name the client."""
        for hop, client in (
            ("203.0.113.9:4711", "203.0.113.9"),
            ("[2001:db8::7]:4711", "2001:db8::7"),
            ("[2001:db8::8]", "2001:db8::8"),
        ):
            with self.subTest(hop=hop):
                self.assertEqual(
                    self._client_seen_for(hop), client, f"A-10: hop {hop!r} not read as {client}"
                )

    def test_other_unparsable_hops_still_end_the_walk(self) -> None:
        """A-10: anything but an address with an optional port stops the walk."""
        for hop in ("evil.example:80", "unknown", "203.0.113.9:http", "[203.0.113.9]x"):
            with self.subTest(hop=hop):
                self.assertEqual(self._client_seen_for(hop), "127.0.0.1")


class _HostCase(_LiveServer):
    def _healthz(self, *headers: str) -> int:
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as s:
            lines = ["GET /healthz HTTP/1.1", *headers, "Connection: close"]
            s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            head = s.recv(4096)
        return int(head.split(b" ", 2)[1])


class DefaultPortEntryTests(_HostCase):
    extra_env: ClassVar[dict[str, str]] = {"MUSIC_SCOUT_ALLOWED_HOSTS": "nas.lan:80, secure.lan:443, any.lan"}

    def test_an_entry_with_the_default_port_matches_a_host_without_one(self) -> None:
        """A-11: 'nas.lan:80' accepts 'Host: nas.lan' over http, and the reverse."""
        self._start()
        self.assertEqual(self._healthz("Host: nas.lan"), 200, "A-11: default port not normalised")
        self.assertEqual(self._healthz("Host: nas.lan:80"), 200)
        self.assertEqual(self._healthz("Host: any.lan:80"), 200)
        self.assertEqual(self._healthz("Host: nas.lan:8080"), 400)
        self.assertEqual(
            self._healthz("Host: secure.lan", "X-Forwarded-Proto: https"),
            200,
            "A-11: https default port not normalised",
        )
        self.assertEqual(self._healthz("Host: secure.lan"), 400)


class SplitHostTests(unittest.TestCase):
    def test_only_a_port_may_follow_the_host(self) -> None:
        """A-35: after the host, or the ']' of an IPv6 literal, only nothing or
        ':<digits>' may follow; anything else is no host, which matches none."""
        for raw, scheme, expected in (
            ("Host.Example.:8080", "", ("host.example", "8080")),
            ("nas.lan", "http", ("nas.lan", "80")),
            ("[::1]:8080", "", ("::1", "8080")),
            ("[::1]", "https", ("::1", "443")),
            ("::1", "", ("::1", "")),
            ("[::1]garbage", "", ("", "")),
            ("[::1]:80x", "", ("", "")),
            ("[::1", "", ("", "")),
            ("nas.lan:80x", "http", ("", "")),
            ("nas.lan:", "http", ("", "")),
            ("nas.lan:\u0668\u0660", "", ("", "")),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(split_host(raw, scheme), expected, f"A-35: {raw!r} misread")

    def test_an_ipv6_literal_must_be_one(self) -> None:
        """R3 NIT: text with several colons, or in brackets, is an IPv6
        literal only if it parses as one; otherwise it is no host."""
        for raw, expected in (
            ("fe80::1", ("fe80::1", "80")),
            ("[fe80::1]:8080", ("fe80::1", "8080")),
            ("nas.lan:80:80", ("", "")),
            ("[nas.lan]:80", ("", "")),
            ("[]", ("", "")),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(split_host(raw, "http"), expected, f"R3 NIT: {raw!r} misread")

    def test_no_host_is_allowed_even_by_a_malformed_entry(self) -> None:
        """A-35: a malformed Host matches no allowlist entry, a malformed one
        included."""
        self.assertFalse(host_allowed(split_host("nas.lan:x", "http"), (split_host("nas.lan:y"),)))
        self.assertFalse(host_allowed(split_host("", "http"), (split_host("[::1]z"),)))


class MalformedHostTests(_HostCase):
    extra_env: ClassVar[dict[str, str]] = {"MUSIC_SCOUT_ALLOWED_HOSTS": "any.lan, [::1]"}

    def test_a_host_followed_by_anything_but_a_port_is_refused(self) -> None:
        """A-35: an allowed host followed by text that is no port is refused."""
        self._start()
        self.assertEqual(self._healthz("Host: any.lan:8080"), 200)
        self.assertEqual(self._healthz("Host: [::1]:8080"), 200)
        for host in ("any.lan:80x", "[::1]garbage", "[::1]:x"):
            with self.subTest(host=host):
                self.assertEqual(self._healthz(f"Host: {host}"), 400, f"A-35: Host {host!r} allowed")


class DuplicateHostTests(_HostCase):
    extra_env: ClassVar[dict[str, str]] = {"MUSIC_SCOUT_ALLOWED_HOSTS": "music-scout.example.com, nas.lan"}

    def test_two_allowed_host_headers_are_still_refused(self) -> None:
        """A-19: a request with two Host headers is refused even when both are allowed."""
        self._start()
        self.assertEqual(
            self._healthz("Host: music-scout.example.com", "Host: nas.lan"),
            400,
            "A-19: duplicate Host headers accepted",
        )
        self.assertEqual(self._healthz("Host: music-scout.example.com", "Host: music-scout.example.com"), 400)


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


class BroadProxyTrustWarningTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_dir = tmp.name

    def _startup_messages(self, trusted: str | None) -> list[str]:
        env = {"MUSIC_SCOUT_STATE_DIR": self.state_dir}
        if trusted is not None:
            env["MUSIC_SCOUT_TRUSTED_PROXIES"] = trusted
        handler = _ListHandler()
        logger = logging.getLogger("music_scout")
        logger.addHandler(handler)
        try:
            with mock.patch.dict(os.environ, env, clear=True):
                clear_config_cache()
                srv = start_ui(MusicScoutConfig.from_env, host="127.0.0.1", port=0)
                assert srv is not None
                srv.shutdown()
                srv.server_close()
        finally:
            logger.removeHandler(handler)
            clear_config_cache()
        return [m for m in handler.messages if "MUSIC_SCOUT_TRUSTED_PROXIES" in m]

    def test_rfc1918_or_wider_trust_is_warned_at_startup(self) -> None:
        """A-03: the old shipped default (all of RFC1918) and any network wider
        than /16 (IPv4) or /48 (IPv6) is named in a startup WARNING."""
        old_default = "127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
        for trusted, named in (
            (old_default, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")),
            ("172.16.0.0/12", ("172.16.0.0/12",)),
            ("0.0.0.0/0", ("0.0.0.0/0",)),
            ("fd00::/8", ("fd00::/8",)),
        ):
            with self.subTest(trusted=trusted):
                messages = self._startup_messages(trusted)
                self.assertTrue(messages, f"A-03: no warning for MUSIC_SCOUT_TRUSTED_PROXIES={trusted}")
                for net in named:
                    self.assertIn(net, messages[0])
                self.assertNotIn("127.0.0.0/8", messages[0])

    def test_a_docker_bridge_or_loopback_is_not_warned(self) -> None:
        """A-03: a /16 Docker bridge, a /48 and loopback are not warned about."""
        for trusted in (None, "127.0.0.1/32,::1/128", "127.0.0.0/8,172.18.0.0/16", "fd00:1:2::/48"):
            with self.subTest(trusted=trusted):
                self.assertEqual(self._startup_messages(trusted), [])


if __name__ == "__main__":
    unittest.main()
