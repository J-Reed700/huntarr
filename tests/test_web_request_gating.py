"""Request gating in the web server: body-after-auth and request framing,
setup token, Host allowlist, trusted-proxy defaults, UI-token throttle, audit
resilience, role-gated raw data and session hygiene (SEC-BODY, SEC-2, SEC-3,
SEC-9, SEC-10, SEC-13)."""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import socket
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock

from music_scout.core.config import MusicScoutConfig, clear_config_cache
from music_scout.data import audit
from music_scout.data import auth as authmod
from music_scout.data.audit import AuditLog
from music_scout.data.auth import Auth
from music_scout.infra import throttle
from music_scout.infra.db import reset_schema_cache
from music_scout.web import identity
from music_scout.web import server as server_mod
from music_scout.web.server import start_ui


def _http_req(
    port: int,
    method: str,
    path: str,
    *,
    body: bytes | dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    hdrs = dict(headers or {})
    raw = body
    if isinstance(body, dict):
        raw = json.dumps(body).encode()
        hdrs.setdefault("Content-Type", "application/json")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
    finally:
        conn.close()


class _LiveServer(unittest.TestCase):
    """Temp state dir + env (no MUSIC_SCOUT_TRUSTED_PROXIES → shipped default)."""

    extra_env: ClassVar[dict[str, str]] = {}

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_dir = Path(tmp.name)
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("MUSIC_SCOUT_TRUSTED_PROXIES", "MUSIC_SCOUT_ALLOWED_HOSTS")
            and not k.startswith("MUSIC_SCOUT_SESSION")
        }
        env.update({
            "MUSIC_SCOUT_STATE_DIR": str(self.state_dir),
            "MUSIC_SCOUT_UI_TOKEN": "ops-token-0123456789",
            **self.extra_env,
        })
        env_patch = mock.patch.dict(os.environ, env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self._reset()
        self.addCleanup(self._reset)
        self.cfg = MusicScoutConfig.from_env()
        self.server = None

    @staticmethod
    def _reset() -> None:
        reset_schema_cache()
        clear_config_cache()

    def _start(self) -> int:
        self.server = start_ui(MusicScoutConfig.from_env, host="127.0.0.1", port=0)
        assert self.server is not None
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        return self.port

    def _origin(self) -> dict[str, str]:
        return {"Origin": f"http://127.0.0.1:{self.port}"}

    def _login(self, username: str, password: str) -> str:
        st, hdrs, data = _http_req(
            self.port,
            "POST",
            "/api/auth/login",
            body={"username": username, "password": password},
            headers=self._origin(),
        )
        self.assertEqual(st, 200, data)
        return hdrs["set-cookie"].split(";", 1)[0]


class _WithUsers(_LiveServer):
    def setUp(self) -> None:
        super().setUp()
        with Auth(self.cfg.state_db) as a:
            a.create_first_admin("admin1", "admin-pass-12345")
            a.create_user("op1", "op-pass-12345", "operator", created_by="admin1")
            a.create_user("view1", "view-pass-12345", "viewer", created_by="admin1")
        self._start()


class BodyAfterAuthTests(_WithUsers):
    def test_unauthenticated_post_is_refused_before_body_is_parsed(self) -> None:
        """SEC-BODY: a protected route answers 401 without parsing the body."""
        st, _h, data = _http_req(
            self.port,
            "POST",
            "/api/apply",
            body=b"{definitely not json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st, 401, f"SEC-BODY: body parsed before auth: {data!r}")

    def test_unauthenticated_post_is_refused_without_waiting_for_body(self) -> None:
        """SEC-BODY: no body byte is awaited before authentication; connection closes."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as s:
            s.sendall(
                b"POST /api/apply HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: 4096\r\n\r\n"
            )
            try:
                head = s.recv(4096)
            except TimeoutError:
                self.fail("SEC-BODY: server waited for the request body before authenticating")
        self.assertTrue(head.startswith(b"HTTP/1.1 401"), head)
        self.assertIn(b"Connection: close", head)

    def test_viewer_post_to_operator_route_is_refused_before_body_is_parsed(self) -> None:
        """SEC-BODY: authorization (403) also happens before the body is parsed."""
        cookie = self._login("view1", "view-pass-12345")
        st, _h, data = _http_req(
            self.port,
            "POST",
            "/api/apply",
            body=b"{definitely not json",
            headers={"Content-Type": "application/json", "Cookie": cookie, **self._origin()},
        )
        self.assertEqual(st, 403, f"SEC-BODY: body parsed before authorization: {data!r}")

    def _exchange(self, raw: bytes, *, wait: float = 2.0) -> tuple[bytes, bool]:
        """Send *raw*; return everything received and whether the server closed."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=wait) as s:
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

    def test_unparsable_target_cannot_smuggle_its_body(self) -> None:
        """SEC-BODY: a request that fails early still frames (and closes on) its body."""
        smuggled = b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
        with mock.patch.object(server_mod, "_IDLE_TIMEOUT_S", 0.5):
            got, closed = self._exchange(
                b"POST http://[/a HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: %d\r\n\r\n%s" % (len(smuggled), smuggled)
            )
        self.assertEqual(
            got.count(b"HTTP/1.1 "), 1, f"SEC-BODY: the body was answered as a request: {got!r}"
        )
        self.assertTrue(closed, "SEC-BODY: connection kept open after an unframed failure")

    def test_bare_cr_in_a_header_is_refused(self) -> None:
        """SEC-BODY: a bare CR splits a header for Python's parser but not for a
        proxy in front (which could then disagree on Content-Length); 400."""
        got, closed = self._exchange(
            b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\nX-A: a\rX-Injected: 1\r\n\r\n"
        )
        self.assertTrue(
            got.startswith(b"HTTP/1.1 400") and b"malformed request headers" in got,
            f"SEC-BODY: bare CR in a header accepted: {got[:80]!r}",
        )
        self.assertTrue(closed)

    def test_header_line_without_colon_cannot_hide_content_length(self) -> None:
        """SEC-BODY: a header line without a colon ends Python's header parse, so
        a later Content-Length is lost and the body would be read as a request."""
        smuggled = b"GET /api/second-request-from-body HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
        with mock.patch.object(server_mod, "_IDLE_TIMEOUT_S", 0.5):
            got, closed = self._exchange(
                b"POST /api/apply HTTP/1.1\r\nHost: 127.0.0.1\r\nBroken header line\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: %d\r\n\r\n%s" % (len(smuggled), smuggled)
            )
        self.assertEqual(
            got.count(b"HTTP/1.1 "), 1, f"SEC-BODY: the body was answered as a request: {got!r}"
        )
        self.assertTrue(got.startswith(b"HTTP/1.1 400"), got[:80])
        self.assertTrue(closed)

    def test_content_length_must_be_plain_digits(self) -> None:
        """SEC-BODY: '+N' / '1_0' / non-ASCII digits are refused, not parsed by int()."""
        for value in ("+2", "0_2", "\u00b2"):
            with self.subTest(value=value):
                got, closed = self._exchange(
                    b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: " + value.encode("latin-1") + b"\r\n\r\n{}"
                )
                self.assertTrue(
                    got.startswith(b"HTTP/1.1 400") and b"invalid Content-Length" in got,
                    f"SEC-BODY: Content-Length {value!r} was accepted: {got[:80]!r}",
                )
                self.assertTrue(closed)

    def test_refused_body_is_drained_so_the_response_survives(self) -> None:
        """SEC-BODY: a refusal sent before the body is read ends in FIN, not RST."""
        body = json.dumps({"x": "a" * 200_000}).encode()
        request = (
            b"POST /api/apply HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
        )
        for _ in range(5):
            got = b""
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
                try:
                    s.sendall(request)
                    while chunk := s.recv(65536):
                        got += chunk
                except (ConnectionResetError, BrokenPipeError):
                    self.fail(
                        "SEC-BODY: connection reset after the refusal (body not drained);"
                        f" received {got[:40]!r}"
                    )
                except TimeoutError:
                    self.fail(f"SEC-BODY: no complete refusal within 5 s; received {got[:40]!r}")
            self.assertTrue(got.startswith(b"HTTP/1.1 401"), got[:80])

    def test_continue_is_sent_only_when_the_body_is_wanted(self) -> None:
        """SEC-BODY: 'Expect: 100-continue' is answered by the refusal, not by 100."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as s:
            s.sendall(
                b"POST /api/apply HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\nExpect: 100-continue\r\n"
                b"Content-Length: 64\r\n\r\n"
            )
            head = s.recv(4096)
        self.assertTrue(
            head.startswith(b"HTTP/1.1 401"), f"SEC-BODY: 100 Continue invited the body: {head!r}"
        )
        body = json.dumps({"username": "view1", "password": "view-pass-12345"}).encode()
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as s:
            s.sendall(
                b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\nExpect: 100-continue\r\n"
                b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(body)
            )
            self.assertTrue(s.recv(4096).startswith(b"HTTP/1.1 100 Continue"))
            s.sendall(body)
            got = b""
            while chunk := s.recv(65536):
                got += chunk
        self.assertTrue(got.startswith(b"HTTP/1.1 200"), got[:80])

    def test_slow_body_gets_408(self) -> None:
        """SEC-BODY: a body that stalls past the body deadline is answered 408."""
        with mock.patch.object(server_mod, "_SOCKET_TIMEOUT_S", 0.3):
            got, closed = self._exchange(
                b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\nContent-Length: 100\r\n\r\n{\"user",
                wait=3.0,
            )
        self.assertTrue(
            got.startswith(b"HTTP/1.1 408"), f"SEC-BODY: stalled body not answered 408: {got[:80]!r}"
        )
        self.assertTrue(closed)

    def test_public_login_still_reads_its_bounded_body(self) -> None:
        """SEC-BODY: public routes (login) still read and validate the body."""
        st, _h, data = _http_req(
            self.port,
            "POST",
            "/api/auth/login",
            body=b"{definitely not json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st, 400, data)
        self.assertIn(b"invalid JSON body", data)


class AuditFailureTests(_WithUsers):
    def test_success_audit_failure_returns_the_handler_response(self) -> None:
        """SEC-9: a failing audit write is logged and swallowed, never a 500."""
        real_record = AuditLog.record

        def flaky_record(self_audit, user, action, *args, **kwargs):
            if action == "POST /api/apply":
                raise sqlite3.OperationalError("database is locked")
            return real_record(self_audit, user, action, *args, **kwargs)

        with mock.patch.object(AuditLog, "record", flaky_record):
            st, _h, data = _http_req(
                self.port,
                "POST",
                "/api/apply",
                body={"apply": True},
                headers={"X-Music-Scout-Token": "ops-token-0123456789"},
            )
        self.assertEqual(st, 200, f"SEC-9: audit failure leaked to the client: {data!r}")
        self.assertEqual(json.loads(data), {"apply": True})
        self.assertEqual((self.state_dir / "apply_override").read_text(), "1")


    def test_login_survives_a_failing_audit_table(self) -> None:
        """SEC-9: the audit trail is best-effort; a broken audit log cannot block sign-in."""
        conn = sqlite3.connect(self.cfg.state_db)
        try:
            conn.execute(
                "CREATE TRIGGER audit_broken BEFORE INSERT ON audit"
                " BEGIN SELECT RAISE(ABORT, 'audit broken'); END"
            )
            conn.commit()
        finally:
            conn.close()
        with self.assertLogs("music_scout.audit", level="ERROR"):
            st, hdrs, data = _http_req(
                self.port,
                "POST",
                "/api/auth/login",
                body={"username": "view1", "password": "view-pass-12345"},
                headers=self._origin(),
            )
            self.assertEqual(st, 200, f"SEC-9: failing audit write broke sign-in: {data!r}")
            self.assertIn("set-cookie", hdrs)
            st_bad, _h, data_bad = _http_req(
                self.port,
                "POST",
                "/api/auth/login",
                body={"username": "view1", "password": "wrong-pass-0000"},
                headers=self._origin(),
            )
        self.assertEqual(st_bad, 401, data_bad)


class UiTokenThrottleTests(_WithUsers):
    def test_concurrent_wrong_tokens_cannot_exceed_the_threshold(self) -> None:
        """SEC-2, A-29: a UI-token attempt is checked, compared and charged in
        one atomic step (A-09: Throttle.verify_ui_token), so concurrent guesses
        cannot overshoot. Each comparison waits (up to 0.3 s) for every guess
        to reach one: atomic, they arrive one at a time and the lock stops all
        past the limit; with the check apart from the charge, all n arrive."""
        n = throttle.LOCKOUT_AFTER + 4
        real_compare = throttle.hmac.compare_digest
        expected = self.cfg.ui_token.encode()
        arrived = threading.Condition()
        state = {"compared": 0}
        codes: list[int] = []

        def counted_compare(a, b):
            if b == expected:
                with arrived:
                    state["compared"] += 1
                    arrived.notify_all()
                    arrived.wait_for(lambda: state["compared"] >= n, timeout=0.3)
            return real_compare(a, b)

        def guess() -> None:
            st, _h, _d = _http_req(
                self.port, "GET", "/api/transfers", headers={"X-Music-Scout-Token": "wrong-token-00"}
            )
            with arrived:
                codes.append(st)

        with mock.patch.object(throttle.hmac, "compare_digest", side_effect=counted_compare):
            threads = [threading.Thread(target=guess) for _ in range(n)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        compared = state["compared"]
        self.assertLessEqual(
            compared,
            throttle.LOCKOUT_AFTER,
            f"SEC-2: {compared} concurrent token guesses were compared (limit {throttle.LOCKOUT_AFTER})",
        )
        self.assertEqual(sorted(codes), [401] * throttle.LOCKOUT_AFTER + [429] * (n - throttle.LOCKOUT_AFTER))


    def test_a_locked_out_token_opens_no_state_db(self) -> None:
        """A UI token locked out is refused (429) by the throttle alone, before
        the state DB is opened: neither Auth nor the refusal count opens a
        connection for it (e6f6411: two on one thread wait out the timeout)."""
        for _ in range(throttle.LOCKOUT_AFTER):
            _http_req(self.port, "GET", "/api/transfers", headers={"X-Music-Scout-Token": "wrong-token-00"})
        with (
            mock.patch.object(authmod, "open_music_scout_db", wraps=authmod.open_music_scout_db) as auth_db,
            mock.patch.object(audit, "open_music_scout_db", wraps=audit.open_music_scout_db) as audit_db,
        ):
            st, _h, _d = _http_req(
                self.port, "GET", "/api/transfers", headers={"X-Music-Scout-Token": self.cfg.ui_token}
            )
        self.assertEqual(st, 429)
        self.assertEqual(
            auth_db.call_count + audit_db.call_count, 0, "a locked-out token opened the state DB"
        )


class TransfersRawRoleTests(_WithUsers):
    extra_env: ClassVar[dict[str, str]] = {"SLSKD_API_KEY": "slskd-key"}

    def test_raw_transfer_data_needs_operator(self) -> None:
        """SEC-10: ?raw=1 (peer names, directories) is operator-only."""
        with mock.patch("music_scout.clients.slskd_client.SlskdClient") as m_client:
            client = m_client.return_value.__enter__.return_value
            client.download_states.return_value = {}
            client.raw_download_summaries.return_value = [
                {"username": "peer", "directory": "/private/share"}
            ]
            view = self._login("view1", "view-pass-12345")
            st_v, _h, data_v = _http_req(
                self.port, "GET", "/api/transfers?raw=1", headers={"Cookie": view}
            )
            self.assertEqual(st_v, 403, f"SEC-10: viewer got raw slskd data: {data_v!r}")
            client.raw_download_summaries.assert_not_called()

            st_plain, _h, _d = _http_req(
                self.port, "GET", "/api/transfers", headers={"Cookie": view}
            )
            self.assertEqual(st_plain, 200)

            op = self._login("op1", "op-pass-12345")
            st_o, _h, data_o = _http_req(
                self.port, "GET", "/api/transfers?raw=1", headers={"Cookie": op}
            )
        self.assertEqual(st_o, 200, data_o)
        self.assertEqual(json.loads(data_o)["raw"][0]["directory"], "/private/share")


class SessionHygieneTests(_WithUsers):
    def _age_session(
        self, cookie: str, *, created_ago: int, seen_ago: int, remember: bool = False
    ) -> str:
        sid = authmod._tok_hash(cookie.split("=", 1)[1])
        now = int(time.time())
        with sqlite3.connect(self.cfg.state_db) as conn:
            conn.execute(
                "UPDATE sessions SET created_ts=?, last_seen_ts=?, expires_ts=?, remember=?"
                " WHERE id=?",
                (now - created_ago, now - seen_ago, now + 86_400, int(remember), sid),
            )
        return sid

    def _me(self, cookie: str) -> dict | None:
        st, _h, data = _http_req(self.port, "GET", "/api/auth/me", headers={"Cookie": cookie})
        self.assertEqual(st, 200, data)
        return json.loads(data)["user"]

    def test_sessions_have_an_absolute_lifetime(self) -> None:
        """SEC-13: activity cannot keep a session alive past 30 days (default)."""
        cookie = self._login("view1", "view-pass-12345")
        self._age_session(cookie, created_ago=31 * 86_400, seen_ago=60)
        self.assertIsNone(self._me(cookie), "SEC-13: 31-day-old session still accepted")

    def test_session_renewal_never_extends_past_the_lifetime(self) -> None:
        """SEC-13: a sliding renewal is capped at created_ts + lifetime."""
        cookie = self._login("view1", "view-pass-12345")
        sid = self._age_session(
            cookie, created_ago=29 * 86_400, seen_ago=3_600, remember=True
        )
        self.assertIsNotNone(self._me(cookie))
        with sqlite3.connect(self.cfg.state_db) as conn:
            created, expires = conn.execute(
                "SELECT created_ts, expires_ts FROM sessions WHERE id=?", (sid,)
            ).fetchone()
        self.assertLessEqual(
            expires, created + 30 * 86_400, "SEC-13: renewal slid past the absolute lifetime"
        )

    def test_session_lifetime_is_configurable(self) -> None:
        """SEC-13: MUSIC_SCOUT_SESSION_LIFETIME_DAYS sets the absolute lifetime."""
        cookie = self._login("view1", "view-pass-12345")
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_SESSION_LIFETIME_DAYS": "1"}):
            clear_config_cache()
            self._age_session(cookie, created_ago=2 * 86_400, seen_ago=60)
            self.assertIsNone(self._me(cookie), "SEC-13: lifetime env setting ignored")
            fresh = self._login("view1", "view-pass-12345")
            self._age_session(fresh, created_ago=12 * 3_600, seen_ago=60)
            self.assertIsNotNone(self._me(fresh))

    def test_static_etag_md5_is_marked_not_for_security(self) -> None:
        """SEC-13: the ETag digest uses md5(..., usedforsecurity=False)."""
        real_md5 = hashlib.md5
        with server_mod._ETAGS_LOCK:
            server_mod._ETAGS.clear()
        with mock.patch.object(server_mod.hashlib, "md5", wraps=real_md5) as m_md5:
            st, hdrs, _d = _http_req(self.port, "GET", "/static/app.css")
        self.assertEqual(st, 200)
        self.assertIn("etag", hdrs)
        self.assertTrue(m_md5.called)
        self.assertIs(
            m_md5.call_args.kwargs.get("usedforsecurity"),
            False,
            "SEC-13: ETag md5 not marked usedforsecurity=False",
        )


def _header_message(headers: dict[str, str] | list[tuple[str, str]]) -> http.client.HTTPMessage:
    msg = http.client.HTTPMessage()
    for name, value in headers.items() if isinstance(headers, dict) else headers:
        msg[name] = value  # appends: repeated names become separate header lines
    return msg


class TrustedProxyDefaultTests(_LiveServer):
    def _identity(self, peer: str, headers: dict[str, str] | list[tuple[str, str]]):
        return identity.RequestIdentity.resolve(
            _header_message(headers), peer, tls=False, cfg=self.cfg
        )

    def test_default_config_does_not_trust_lan_peers(self) -> None:
        """SEC-2: by default only loopback may set X-Forwarded-For/-Proto/-Host."""
        headers = {
            "X-Forwarded-For": "203.0.113.9",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "evil.example",
            "Host": "music-scout.lan:8080",
            "Origin": "https://evil.example",
        }
        lan = self._identity("192.168.1.20", headers)
        self.assertEqual(lan.client_ip, "192.168.1.20", "SEC-2: LAN peer can spoof its address")
        self.assertFalse(lan.https, "SEC-2: LAN peer can forge X-Forwarded-Proto")
        self.assertEqual(lan.host, "music-scout.lan:8080", "SEC-2: LAN peer can forge X-Forwarded-Host")
        self.assertFalse(identity.same_origin(_header_message(headers), lan))

        loop = self._identity("127.0.0.1", {"X-Forwarded-For": "203.0.113.9"})
        self.assertEqual(loop.client_ip, "203.0.113.9")

    def test_forwarded_for_spans_every_header_line(self) -> None:
        """SEC-2: a proxy that appends its own X-Forwarded-For line (HAProxy) is
        still read right-to-left, so the client's own line cannot pick its address."""
        h = self._identity(
            "127.0.0.1",
            [("X-Forwarded-For", "203.0.113.9"), ("X-Forwarded-For", "198.51.100.50")],
        )
        self.assertEqual(
            h.client_ip, "198.51.100.50", "SEC-2: client-written X-Forwarded-For line used"
        )

    def test_unparsable_forwarded_hop_ends_the_walk(self) -> None:
        """SEC-2: an unparsable X-Forwarded-For hop cannot launder an address to its left."""
        for xff in ("203.0.113.9, unknown", "203.0.113.9, _hidden, 198.51.100.4"):
            with self.subTest(xff=xff):
                h = self._identity("127.0.0.1", {"X-Forwarded-For": xff})
                expected = "198.51.100.4" if xff.endswith("198.51.100.4") else "127.0.0.1"
                self.assertEqual(h.client_ip, expected, "SEC-2: walked past an unparsable hop")


class UntrustedForwarderHintTests(_LiveServer):
    extra_env: ClassVar[dict[str, str]] = {"MUSIC_SCOUT_TRUSTED_PROXIES": "10.9.9.9/32"}  # loopback is not a proxy here

    def test_forwarded_headers_from_an_untrusted_peer_are_reported_once(self) -> None:
        """SEC-2: with loopback-only trust, a LAN/Docker proxy missing from
        MUSIC_SCOUT_TRUSTED_PROXIES is named in the log, not only seen as 403s."""
        records: list[logging.LogRecord] = []
        handler = logging.Handler(level=logging.WARNING)
        handler.emit = records.append
        logger = logging.getLogger("music_scout.webui")
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        self._start()
        for _ in range(2):
            st, _h, _d = _http_req(
                self.port, "GET", "/healthz", headers={"X-Forwarded-Proto": "https"}
            )
            self.assertEqual(st, 200)
        hints = [r for r in records if "MUSIC_SCOUT_TRUSTED_PROXIES" in r.getMessage()]
        self.assertEqual(
            len(hints), 1, f"SEC-2: untrusted forwarder not reported once: {[r.getMessage() for r in records]}"
        )
        self.assertIn("127.0.0.1", hints[0].getMessage())


class SetupTokenTests(_LiveServer):
    def _setup(self, **fields: str) -> tuple[int, dict[str, str], bytes]:
        body = {"username": "admin", "password": "correct-horse-99", **fields}
        return _http_req(self.port, "POST", "/api/auth/setup", body=body, headers=self._origin())

    def test_setup_requires_the_one_time_setup_token(self) -> None:
        """SEC-3: first-admin setup needs the token from the log / state file."""
        with self.assertLogs("music_scout.webui", level="WARNING") as logs:
            self._start()
        st, _h, data = self._setup()
        self.assertEqual(st, 403, f"SEC-3: setup accepted without a setup token: {data!r}")
        st_bad, _h, _d = self._setup(setup_token="not-the-token")
        self.assertEqual(st_bad, 403)

        token_file = self.state_dir / "setup-token"
        self.assertEqual(stat.S_IMODE(token_file.stat().st_mode), 0o600)
        token = token_file.read_text(encoding="utf-8").strip()
        self.assertGreaterEqual(len(token), 32)
        self.assertEqual(sum(token in line for line in logs.output), 1, logs.output)

        st_ok, hdrs, data_ok = self._setup(setup_token=token)
        self.assertEqual(st_ok, 200, data_ok)
        self.assertIn("set-cookie", hdrs)
        self.assertFalse(token_file.exists(), "setup token must be invalidated after setup")

        st_again, _h, _d = self._setup(setup_token=token)
        self.assertEqual(st_again, 409)

    def test_restart_with_users_discards_a_stale_setup_token(self) -> None:
        """SEC-3: a token is only issued while no users exist."""
        stale = self.state_dir / "setup-token"
        stale.write_text("stale-token")
        with Auth(self.cfg.state_db) as a:
            a.create_first_admin("admin", "correct-horse-99")
        self._start()
        self.assertFalse(stale.exists(), "SEC-3: setup token kept although users exist")


class AllowedHostsTests(_LiveServer):
    extra_env: ClassVar[dict[str, str]] = {"MUSIC_SCOUT_ALLOWED_HOSTS": "music-scout.example.com, NAS.lan:8080, fd00::1"}

    def _healthz(self, *headers: str) -> int:
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as s:
            lines = ["GET /healthz HTTP/1.1", *headers, "Connection: close"]
            s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            head = s.recv(4096)
        return int(head.split(b" ", 2)[1])

    def test_foreign_host_is_rejected_before_routing(self) -> None:
        """SEC-3: with MUSIC_SCOUT_ALLOWED_HOSTS set, any other Host gets 400."""
        self._start()
        self.assertEqual(self._healthz("Host: evil.test"), 400, "SEC-3: foreign Host accepted")
        self.assertEqual(self._healthz(f"Host: 127.0.0.1:{self.port}"), 400)
        self.assertEqual(self._healthz("Host: nas.lan:9090"), 400)
        self.assertEqual(self._healthz(), 400)
        self.assertEqual(self._healthz("Host: music-scout.example.com"), 200)
        self.assertEqual(self._healthz("Host: MUSIC-SCOUT.example.com:8443"), 200)
        self.assertEqual(self._healthz("Host: nas.lan:8080"), 200)

    def test_every_host_a_request_names_must_be_allowed(self) -> None:
        """SEC-3: Host and each trusted X-Forwarded-Host value are all checked, so a
        rebinding page cannot pair a foreign Host with an allowed X-Forwarded-Host."""
        self._start()
        allowed_xfh = "X-Forwarded-Host: music-scout.example.com"
        self.assertEqual(self._healthz("Host: music-scout.example.com", allowed_xfh), 200)
        self.assertEqual(
            self._healthz("Host: evil.test:8080", allowed_xfh),
            400,
            "SEC-3: foreign Host passed behind an allowed X-Forwarded-Host",
        )
        self.assertEqual(
            self._healthz("Host: music-scout.example.com", "X-Forwarded-Host: music-scout.example.com, evil.test"),
            400,
            "SEC-3: a later X-Forwarded-Host value went unchecked",
        )
        self.assertEqual(
            self._healthz("Host: music-scout.example.com", "X-Forwarded-Host: evil.test"), 400
        )
        self.assertEqual(
            self._healthz("Host: music-scout.example.com", "Host: evil.test"),
            400,
            "SEC-3: duplicate Host headers accepted",
        )

    def test_host_names_are_normalized(self) -> None:
        """SEC-3: a trailing dot and IPv6 brackets do not change the name."""
        self._start()
        self.assertEqual(self._healthz("Host: music-scout.example.com."), 200, "SEC-3: trailing dot")
        self.assertEqual(self._healthz("Host: [FD00::1]:8080"), 200, "SEC-3: bracketed IPv6")
        self.assertEqual(self._healthz("Host: [fd00::2]"), 400)


if __name__ == "__main__":
    unittest.main()
