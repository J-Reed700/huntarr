"""Request gating in the web server: body-after-auth, setup token, Host
allowlist, trusted-proxy defaults, audit resilience, role-gated raw data and
session hygiene (SEC-BODY, SEC-2, SEC-3, SEC-9, SEC-10, SEC-13)."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import socket
import sqlite3
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from huntarr import auth as authmod
from huntarr.auth import Auth
from huntarr.config import HuntarrConfig, clear_config_cache
from huntarr.db import reset_schema_cache
from huntarr.web import common, server as server_mod
from huntarr.web.server import start_ui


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
    """Temp state dir + env (no HUNTARR_TRUSTED_PROXIES → shipped default)."""

    extra_env: dict[str, str] = {}

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_dir = Path(tmp.name)
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("HUNTARR_TRUSTED_PROXIES", "HUNTARR_ALLOWED_HOSTS")
            and not k.startswith("HUNTARR_SESSION")
        }
        env.update({
            "HUNTARR_STATE_DIR": str(self.state_dir),
            "HUNTARR_UI_TOKEN": "ops-token-0123456789",
            **self.extra_env,
        })
        env_patch = mock.patch.dict(os.environ, env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self._reset()
        self.addCleanup(self._reset)
        self.cfg = HuntarrConfig.from_env()
        self.server = None

    @staticmethod
    def _reset() -> None:
        reset_schema_cache()
        clear_config_cache()
        with authmod._fails_lock:
            authmod._fails.clear()

    def _start(self) -> int:
        self.server = start_ui(self.cfg, host="127.0.0.1", port=0)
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
        spawn = mock.patch.object(common, "spawn_pass")
        spawn.start()
        self.addCleanup(spawn.stop)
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
            except socket.timeout:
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
        real_audit = Auth.audit

        def flaky_audit(self_auth, user, action, *args, **kwargs):
            if action == "POST /api/apply":
                raise sqlite3.OperationalError("database is locked")
            return real_audit(self_auth, user, action, *args, **kwargs)

        with mock.patch.object(Auth, "audit", flaky_audit):
            st, _h, data = _http_req(
                self.port,
                "POST",
                "/api/apply",
                body={"apply": True},
                headers={"X-Huntarr-Token": "ops-token-0123456789"},
            )
        self.assertEqual(st, 200, f"SEC-9: audit failure leaked to the client: {data!r}")
        self.assertEqual(json.loads(data), {"apply": True})
        self.assertEqual((self.state_dir / "apply_override").read_text(), "1")


class TransfersRawRoleTests(_WithUsers):
    extra_env = {"SLSKD_API_KEY": "slskd-key"}

    def test_raw_transfer_data_needs_operator(self) -> None:
        """SEC-10: ?raw=1 (peer names, directories) is operator-only."""
        with mock.patch("huntarr.slskd_client.SlskdClient") as m_client:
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
        """SEC-13: HUNTARR_SESSION_LIFETIME_DAYS sets the absolute lifetime."""
        cookie = self._login("view1", "view-pass-12345")
        with mock.patch.dict(os.environ, {"HUNTARR_SESSION_LIFETIME_DAYS": "1"}):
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


class TrustedProxyDefaultTests(_LiveServer):
    def _handler(self, peer: str, headers: dict[str, str]) -> server_mod._Handler:
        handler = object.__new__(server_mod._Handler)
        handler.client_address = (peer, 40000)
        handler.headers = headers
        return handler

    def test_default_config_does_not_trust_lan_peers(self) -> None:
        """SEC-2: by default only loopback may set X-Forwarded-For/-Proto/-Host."""
        lan = self._handler(
            "192.168.1.20",
            {
                "X-Forwarded-For": "203.0.113.9",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "evil.example",
                "Host": "huntarr.lan:8080",
                "Origin": "https://evil.example",
            },
        )
        self.assertEqual(
            lan._client_ip(self.cfg), "192.168.1.20", "SEC-2: LAN peer can spoof its address"
        )
        self.assertFalse(lan._is_https(self.cfg), "SEC-2: LAN peer can forge X-Forwarded-Proto")
        _peer, trusted = lan._peer_trusted(self.cfg)
        self.assertFalse(lan._same_origin(is_https=True, trusted_peer=trusted))

        loop = self._handler("127.0.0.1", {"X-Forwarded-For": "203.0.113.9"})
        self.assertEqual(loop._client_ip(self.cfg), "203.0.113.9")


class SetupTokenTests(_LiveServer):
    def _setup(self, **fields: str) -> tuple[int, dict[str, str], bytes]:
        body = {"username": "admin", "password": "correct-horse-99", **fields}
        return _http_req(self.port, "POST", "/api/auth/setup", body=body, headers=self._origin())

    def test_setup_requires_the_one_time_setup_token(self) -> None:
        """SEC-3: first-admin setup needs the token from the log / state file."""
        with self.assertLogs("huntarr.webui", level="WARNING") as logs:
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
    extra_env = {"HUNTARR_ALLOWED_HOSTS": "huntarr.example.com, NAS.lan:8080"}

    def _healthz(self, host: str | None, **extra: str) -> int:
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as s:
            lines = ["GET /healthz HTTP/1.1"]
            if host is not None:
                lines.append(f"Host: {host}")
            lines += [f"{k}: {v}" for k, v in extra.items()]
            s.sendall(("\r\n".join(lines) + "\r\nConnection: close\r\n\r\n").encode())
            head = s.recv(4096)
        return int(head.split(b" ", 2)[1])

    def test_foreign_host_is_rejected_before_routing(self) -> None:
        """SEC-3: with HUNTARR_ALLOWED_HOSTS set, any other Host gets 400."""
        self._start()
        self.assertEqual(self._healthz("evil.test"), 400, "SEC-3: foreign Host accepted")
        self.assertEqual(self._healthz(f"127.0.0.1:{self.port}"), 400)
        self.assertEqual(self._healthz("nas.lan:9090"), 400)
        self.assertEqual(self._healthz(None), 400)
        self.assertEqual(self._healthz("huntarr.example.com"), 200)
        self.assertEqual(self._healthz("HUNTARR.example.com:8443"), 200)
        self.assertEqual(self._healthz("nas.lan:8080"), 200)
        # A trusted (loopback) proxy's X-Forwarded-Host is the effective host.
        self.assertEqual(
            self._healthz("huntarr:8080", **{"X-Forwarded-Host": "huntarr.example.com"}), 200
        )
        self.assertEqual(
            self._healthz("huntarr.example.com", **{"X-Forwarded-Host": "evil.test"}), 400
        )


if __name__ == "__main__":
    unittest.main()
