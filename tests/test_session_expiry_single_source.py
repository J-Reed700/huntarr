"""The stored expiry is the one source of a session's end: the cookie, the
session check, the admin's session counts and the purge all agree (R1 A-08)."""
from __future__ import annotations

import json
import sqlite3
import time
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock

from music_scout.data import auth as authmod
from music_scout.data.repos.auth import AuthRepo
from tests.test_web_request_gating import _http_req, _WithUsers

_DAY = 86_400


class SessionClampFailureTests(unittest.TestCase):
    def test_a_failed_clamp_closes_the_connection_it_opened(self) -> None:
        """A-08: when holding stored expiries to the lifetime fails on open
        (e.g. "database is locked"), Auth closes its connection before raising."""
        conn = mock.Mock()
        locked = sqlite3.OperationalError("database is locked")
        with (
            mock.patch.object(authmod, "open_music_scout_db", return_value=conn),
            mock.patch.object(AuthRepo, "clamp_session_expiry", side_effect=locked),
            self.assertRaises(sqlite3.OperationalError),
        ):
            authmod.Auth(Path("unused.db"), session_lifetime=_DAY)
        conn.close.assert_called_once_with()


class SessionExpirySingleSourceTests(_WithUsers):
    extra_env: ClassVar[dict[str, str]] = {"MUSIC_SCOUT_SESSION_LIFETIME_DAYS": "1"}

    def _login(self, username: str, password: str, *, remember: bool = False) -> tuple[str, str]:
        st, hdrs, data = _http_req(
            self.port,
            "POST",
            "/api/auth/login",
            body={"username": username, "password": password, "remember": remember},
            headers=self._origin(),
        )
        self.assertEqual(st, 200, data)
        return hdrs["set-cookie"].split(";", 1)[0], hdrs["set-cookie"]

    def test_remembered_cookie_never_outlives_the_lifetime(self) -> None:
        """A-08: Max-Age is the stored expiry minus now, so never past the lifetime."""
        _cookie, header = self._login("view1", "view-pass-12345", remember=True)
        max_age = int(header.split("Max-Age=", 1)[1].split(";", 1)[0])
        self.assertLessEqual(max_age, _DAY, f"A-08: remembered cookie lives {max_age} s (lifetime 1 day)")
        self.assertGreater(max_age, _DAY - 60)

    def test_a_session_past_its_lifetime_is_gone_everywhere(self) -> None:
        """A-08: a session aged past the lifetime is refused, not counted in the
        admin user list, and removed by the next sign-in's purge."""
        cookie, _header = self._login("view1", "view-pass-12345", remember=True)
        with sqlite3.connect(self.cfg.state_db) as conn:
            conn.execute(
                "UPDATE sessions SET created_ts=created_ts-?, last_seen_ts=last_seen_ts-?",
                (2 * _DAY, 2 * _DAY),
            )
        st, _h, data = _http_req(self.port, "GET", "/api/auth/me", headers={"Cookie": cookie})
        self.assertEqual(st, 200)
        self.assertIsNone(json.loads(data)["user"], "A-08: expired session still signed in")

        admin, _header = self._login("admin1", "admin-pass-12345")
        st, _h, data = _http_req(self.port, "GET", "/api/users", headers={"Cookie": admin})
        self.assertEqual(st, 200, data)
        counts = {u["username"]: u["sessions"] for u in json.loads(data)["users"]}
        self.assertEqual(counts["view1"], 0, "A-08: admin list counts a session past its lifetime")
        with sqlite3.connect(self.cfg.state_db) as conn:
            left = conn.execute(
                "SELECT COUNT(*) FROM sessions s JOIN users u ON u.id=s.user_id"
                " WHERE u.username='view1'"
            ).fetchone()[0]
        self.assertEqual(left, 0, "A-08: the sign-in purge kept a session past its lifetime")

    def test_renewal_keeps_the_stored_expiry_within_the_lifetime(self) -> None:
        """A-08: activity renews the stored expiry, never past created + lifetime."""
        cookie, _header = self._login("view1", "view-pass-12345", remember=True)
        with sqlite3.connect(self.cfg.state_db) as conn:
            conn.execute("UPDATE sessions SET last_seen_ts=last_seen_ts-3600")
        _st, _h, data = _http_req(self.port, "GET", "/api/auth/me", headers={"Cookie": cookie})
        self.assertIsNotNone(json.loads(data)["user"])
        with sqlite3.connect(self.cfg.state_db) as conn:
            created, expires = conn.execute("SELECT created_ts, expires_ts FROM sessions").fetchone()
        self.assertLessEqual(expires, created + _DAY)
        self.assertGreater(expires, int(time.time()))


if __name__ == "__main__":
    unittest.main()
