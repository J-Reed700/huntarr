"""Tests for music_scout.auth (atomic setup, timing resistance, bounded lockout, cookies)."""
from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from music_scout.core.refusal import Refusal, Refused
from music_scout.data.audit import (
    AuditLog,
    RefusalTally,
    open_audit_log,
    summarize_body,
)
from music_scout.data.auth import Auth
from music_scout.infra import throttle
from music_scout.infra.db import open_music_scout_db, reset_schema_cache
from music_scout.web.cookies import clear_cookie, session_cookie


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "music_scout.db"
        reset_schema_cache()
        self.throttle = throttle.Throttle()

    def tearDown(self):
        reset_schema_cache()
        self.tmp.cleanup()

    def test_create_first_admin_is_atomic_under_concurrency(self):
        # Pre-warm DB schema
        Auth(self.db_path).close()

        outcomes: list[str] = []
        lock = threading.Lock()

        def try_setup(idx: int):
            with Auth(self.db_path) as a:
                try:
                    a.create_first_admin(f"admin{idx}", "supersecret99")
                    res = "ok"
                except Refused as exc:
                    res = f"err:{exc.kind.value}"
            with lock:
                outcomes.append(res)

        threads = [threading.Thread(target=try_setup, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(outcomes.count("ok"), 1)
        self.assertEqual(outcomes.count("err:conflict"), 3)
        with Auth(self.db_path) as a:
            self.assertEqual(a.user_count(), 1)

    def test_a_refused_duplicate_user_holds_no_write_lock(self):
        """A refused create_user rolls back, so the request's audit row, on a
        connection of its own, is written at once, not after the lock times out."""
        with Auth(self.db_path) as a:
            a.create_first_admin("alice", "correct-horse-99")
            with self.assertRaises(Refused):
                a.create_user("alice", "correct-horse-99", role="viewer")
            with open_audit_log(self.db_path, RefusalTally(), timeout=0.2) as trail:
                trail.record(None, "user.create", "alice", ok=False)
                self.assertEqual(
                    trail.rows(action="user.create")["total"], 1,
                    "the refused create left a write lock that cost the audit row",
                )

    def test_authenticate_uniform_error_for_missing_wrong_pw_and_disabled(self):
        with Auth(self.db_path) as a:
            u = a.create_first_admin("alice", "correct-horse-99")
            a.create_user("bob", "correct-horse-99", role="viewer")
            a.update_user(u["id"] + 1, disabled=True)

            with mock.patch("music_scout.data.auth.time.sleep"):
                with self.assertRaises(Refused) as e_missing:
                    a.authenticate("nobody", "pw", throttle=self.throttle)
                with self.assertRaises(Refused) as e_badpw:
                    a.authenticate("alice", "wrongpw", throttle=self.throttle)
                with self.assertRaises(Refused) as e_disabled:
                    a.authenticate("bob", "correct-horse-99", throttle=self.throttle)

            self.assertEqual(str(e_missing.exception), "invalid credentials")
            self.assertEqual(str(e_badpw.exception), "invalid credentials")
            self.assertEqual(str(e_disabled.exception), "invalid credentials")
            self.assertEqual(
                (e_missing.exception.kind, e_badpw.exception.kind, e_disabled.exception.kind),
                (Refusal.UNAUTHENTICATED,) * 3,
            )

    def test_bounded_lockout_eviction_and_token_throttle(self):
        # Fill above capacity: must evict oldest entries without wiping recent lockouts
        # (A-09: UI tokens are checked by Throttle.verify_ui_token, lock and compare in one step)
        token = "t" * 20  # short: its failures also charge the all-clients bucket
        with mock.patch.object(throttle, "_MAX_THROTTLE_ENTRIES", 5):
            for i in range(6):
                self.assertEqual(self.throttle.verify_ui_token(f"10.0.0.{i}", "wrong", token), (False, False))
            for _ in range(throttle.LOCKOUT_AFTER):
                self.assertEqual(self.throttle.verify_ui_token("10.0.0.99", "wrong", token), (False, False))
            self.assertEqual(self.throttle.verify_ui_token("10.0.0.99", token, token), (False, True))
            self.assertEqual(len(self.throttle._fails), 5)
            self.assertIn(throttle._TOKEN_ALL_CLIENTS, self.throttle._fails, "the global bucket is pinned")
            self.assertEqual(self.throttle.verify_ui_token("10.0.0.7", token, token), (True, False))

    def test_audit_is_best_effort(self):
        """SEC-9: a failing audit insert is logged and leaves no open transaction."""
        conn = open_music_scout_db(self.db_path)
        self.addCleanup(conn.close)
        conn.execute(
            "CREATE TRIGGER audit_broken BEFORE INSERT ON audit"
            " BEGIN SELECT RAISE(ABORT, 'audit broken'); END"
        )
        conn.commit()
        with self.assertLogs("music_scout.audit", level="ERROR"):
            try:
                AuditLog(conn, RefusalTally()).record(None, "auth.login", "alice", "", "127.0.0.1")
            except sqlite3.Error as exc:
                self.fail(f"SEC-9: audit write failure raised to the caller: {exc!r}")
        self.assertFalse(conn.in_transaction)

    def test_cookies_secure_flag_session_escape_and_audit_redact(self):
        self.assertIn("; Secure", session_cookie("tok", 60, secure=True))
        self.assertNotIn("Secure", session_cookie("tok", 60, secure=False))
        self.assertIn("; Secure", clear_cookie(secure=True))

        redacted = summarize_body({
            "url": "https://secret/?code=abc",
            "sp_dc": "cookie_val",
            "refresh_token": "rt",
            "artist": "Drake",
        })
        self.assertNotIn("cookie_val", redacted)
        self.assertNotIn("https://secret", redacted)
        self.assertIn("Drake", redacted)

        with Auth(self.db_path) as a:
            a.create_first_admin("alice", "correct-horse-99")
            p, _tok, _ = a.authenticate("alice", "correct-horse-99", throttle=self.throttle)
            # Underscore/percent wildcard in prefix must not match unrelated sessions
            self.assertEqual(a.revoke_session("________", user_id=p.id), 0)
            self.assertEqual(a.revoke_session(p.session_id[:12], user_id=p.id), 1)


if __name__ == "__main__":
    unittest.main()
