"""First-run setup token issue order and fail-closed check, and the password
rehash policy that never downgrades (R1 A-19, A-23, A-24)."""
from __future__ import annotations

import base64
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data import auth as authmod
from music_scout.data.auth import Auth
from music_scout.infra import passwords
from music_scout.infra.db import reset_schema_cache
from music_scout.infra.throttle import Throttle
from tests.test_web_request_gating import _http_req, _LiveServer


class SetupTokenIssueTests(_LiveServer):
    def test_an_unknown_user_count_still_issues_a_setup_token(self) -> None:
        """A-23: when the user count cannot be read the token is issued anyway
        (setup stays possible); it is only discarded when users are known to exist."""
        with (
            mock.patch.object(Auth, "user_count", side_effect=sqlite3.OperationalError("locked")),
            self.assertLogs("music_scout.webui", "WARNING"),
        ):
            self._start()
        self.assertTrue(
            (self.state_dir / "setup-token").exists(),
            "A-23: no setup token issued while the user count was unknown",
        )

    def test_the_setup_token_is_issued_before_the_server_serves(self) -> None:
        """A-23: the token exists before the first request can be answered."""
        events: list[str] = []
        real_thread, real_issue = threading.Thread, authmod.SetupToken.issue

        class Recording(real_thread):
            def start(self) -> None:
                if getattr(self._target, "__name__", "") == "serve_forever":
                    events.append("serve")
                super().start()

        def issue(token: authmod.SetupToken) -> str:
            events.append("issue")
            return real_issue(token)

        with (
            mock.patch.object(threading, "Thread", Recording),
            mock.patch.object(authmod.SetupToken, "issue", issue),
            self.assertLogs("music_scout.webui", "WARNING"),
        ):
            self._start()
        self.assertEqual(events, ["issue", "serve"], "A-23: the server served before the token existed")

    def test_a_missing_setup_token_file_refuses_setup(self) -> None:
        """A-19: SetupToken.matches fails closed when the token file is unreadable."""
        with self.assertLogs("music_scout.webui", "WARNING"):
            self._start()
        token_file = self.state_dir / "setup-token"
        token = token_file.read_text(encoding="utf-8").strip()
        token_file.unlink()
        st, _h, data = _http_req(
            self.port,
            "POST",
            "/api/auth/setup",
            body={"username": "admin", "password": "correct-horse-99", "setup_token": token},
            headers=self._origin(),
        )
        self.assertEqual(st, 403, f"A-19: setup accepted without a token file: {data!r}")


def _scrypt_hash(password: str, n: int, r: int, p: int) -> str:
    salt = os.urandom(16)
    digest = passwords._scrypt(password, salt, n, r, p)

    def b64(b: bytes) -> str:
        return base64.b64encode(b).decode()

    return f"scrypt${n}${r}${p}${b64(salt)}${b64(digest)}"


class RehashPolicyTests(unittest.TestCase):
    def test_only_weaker_or_foreign_hashes_need_a_rehash(self) -> None:
        """A-24: needs_rehash is true only for a weaker parameter or a non-scrypt hash."""
        n, r, p = passwords._SCRYPT_N, passwords._SCRYPT_R, passwords._SCRYPT_P
        tail = "c2FsdA==$ZGlnZXN0"
        for stored, expected in (
            (f"scrypt${n}${r}${p}${tail}", False),
            (f"scrypt${n * 2}${r}${p}${tail}", False),
            (f"scrypt${n}${r * 2}${p}${tail}", False),
            (f"scrypt${n}${r}${p + 1}${tail}", False),
            (f"scrypt${n // 2}${r}${p}${tail}", True),
            (f"scrypt${n * 2}${r // 2}${p}${tail}", True),
            (f"pbkdf2${n}${r}${p}${tail}", True),
            ("scrypt$x$y$z$a$b", True),
            ("", True),
        ):
            with self.subTest(stored=stored):
                self.assertIs(
                    passwords.needs_rehash(stored), expected, f"A-24: needs_rehash({stored!r})"
                )

    def test_login_never_downgrades_a_stronger_hash(self) -> None:
        """A-24: signing in with a stronger stored hash keeps it as is."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "state.db"
        reset_schema_cache()
        self.addCleanup(reset_schema_cache)
        with mock.patch.object(authmod, "FAIL_DELAY", 0), Auth(db) as a:
            a.create_first_admin("alice", "correct-horse-99")
            stronger = _scrypt_hash(
                "correct-horse-99", passwords._SCRYPT_N, passwords._SCRYPT_R, passwords._SCRYPT_P + 1
            )
            a._conn.execute("UPDATE users SET pw=? WHERE username='alice'", (stronger,))
            a._conn.commit()
            a.authenticate("alice", "correct-horse-99", throttle=Throttle())
            stored = a._conn.execute("SELECT pw FROM users WHERE username='alice'").fetchone()[0]
        self.assertEqual(stored, stronger, "A-24: a stronger hash was replaced on sign-in")


if __name__ == "__main__":
    unittest.main()
