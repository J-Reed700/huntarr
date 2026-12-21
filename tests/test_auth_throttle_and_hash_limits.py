"""Brute-force throttle, password-hash resource limits and login races
(SEC-2, SEC-4, SEC-13)."""
from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import threading
import time
import types
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from music_scout.core.refusal import Refused
from music_scout.data import auth as auth_mod
from music_scout.data.auth import Auth
from music_scout.infra import passwords, throttle
from music_scout.infra.db import reset_schema_cache
from music_scout.infra.throttle import Throttle
from music_scout.web.context import refusal_status


def _fast_scrypt(password: bytes, *, salt: bytes, n: int, r: int, p: int, maxmem: int, dklen: int) -> bytes:
    return hashlib.sha256(password + salt + f"{n}:{r}:{p}".encode()).digest()[:dklen]


class _AuthCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "music_scout.db"
        reset_schema_cache()
        self.addCleanup(reset_schema_cache)
        self.throttle = Throttle()
        for patch in (
            mock.patch.object(auth_mod, "FAIL_DELAY", 0.0),
            mock.patch.object(passwords, "_DUMMY_PW_HASH", None),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def _codes(self, fn, *args, **kwargs) -> int:
        try:
            fn(*args, **kwargs)
        except Refused as exc:
            return refusal_status(exc.kind)
        return 200


class ThrottleTests(_AuthCase):
    def setUp(self) -> None:
        super().setUp()
        scrypt = mock.patch("music_scout.infra.passwords.hashlib.scrypt", side_effect=_fast_scrypt)
        self.scrypt = scrypt.start()
        self.addCleanup(scrypt.stop)
        with Auth(self.db_path) as a:
            a.create_first_admin("alice", "correct-horse-99")

    def test_failures_across_usernames_lock_the_source_ip(self) -> None:
        """SEC-2: a per-IP bucket spans usernames (password spraying)."""
        ip = "198.51.100.7"
        with Auth(self.db_path) as a:
            for i in range(200):
                if self._codes(a.authenticate, f"ghost{i}", "wrong-password", throttle=self.throttle, ip=ip) == 429:
                    break
            else:
                self.fail("SEC-2: 200 failures across usernames never locked the source IP")
            self.assertEqual(
                self._codes(a.authenticate, "alice", "correct-horse-99", throttle=self.throttle, ip=ip), 429
            )
            self.assertEqual(
                self._codes(a.authenticate, "alice", "correct-horse-99", throttle=self.throttle, ip="198.51.100.8"), 200
            )

    def test_concurrent_wrong_guesses_cannot_exceed_the_threshold(self) -> None:
        """SEC-2: the failure slot is reserved before scrypt runs (no check-then-act race)."""
        verifies: list[int] = []
        lock = threading.Lock()

        def slow_scrypt(password: bytes, **kw) -> bytes:
            with lock:
                verifies.append(1)
            threading.Event().wait(0.05)
            return _fast_scrypt(password, **kw)

        n_threads = 20
        barrier = threading.Barrier(n_threads)
        codes: list[int] = []

        def guess() -> None:
            with Auth(self.db_path) as a:
                barrier.wait()
                code = self._codes(a.authenticate, "alice", "wrong-password", throttle=self.throttle, ip="198.51.100.9")
            with lock:
                codes.append(code)

        self.scrypt.side_effect = slow_scrypt
        threads = [threading.Thread(target=guess) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertLessEqual(
            len(verifies),
            throttle.LOCKOUT_AFTER,
            f"SEC-2: {len(verifies)} concurrent guesses were verified (limit {throttle.LOCKOUT_AFTER})",
        )
        self.assertEqual(codes.count(401), throttle.LOCKOUT_AFTER)
        self.assertEqual(codes.count(429), n_threads - throttle.LOCKOUT_AFTER)

    def test_success_clears_the_user_bucket(self) -> None:
        """SEC-2: a correct password resets the per-user counter (behaviour kept)."""
        ip = "198.51.100.10"
        with Auth(self.db_path) as a:
            for _ in range(throttle.LOCKOUT_AFTER - 1):
                self.assertEqual(self._codes(a.authenticate, "alice", "nope-nope", throttle=self.throttle, ip=ip), 401)
            self.assertEqual(self._codes(a.authenticate, "alice", "correct-horse-99", throttle=self.throttle, ip=ip), 200)
            for _ in range(throttle.LOCKOUT_AFTER - 1):
                self.assertEqual(self._codes(a.authenticate, "alice", "nope-nope", throttle=self.throttle, ip=ip), 401)
            self.assertEqual(self._codes(a.authenticate, "alice", "correct-horse-99", throttle=self.throttle, ip=ip), 200)


    def test_failure_counts_decay_after_a_quiet_period(self) -> None:
        """SEC-2: failures older than LOCKOUT_SECONDS stop counting toward a lock."""
        clock = [1_000.0]
        fake_time = types.SimpleNamespace(
            monotonic=lambda: clock[0], time=time.time, sleep=time.sleep
        )
        ip = "198.51.100.12"
        with mock.patch.object(throttle, "time", fake_time), Auth(self.db_path) as a:
            for _ in range(throttle.LOCKOUT_AFTER - 1):
                self.assertEqual(self._codes(a.authenticate, "alice", "nope-nope", throttle=self.throttle, ip=ip), 401)
            clock[0] += throttle.LOCKOUT_SECONDS + 1
            self.assertEqual(self._codes(a.authenticate, "alice", "nope-nope", throttle=self.throttle, ip=ip), 401)
            self.assertEqual(
                self._codes(a.authenticate, "alice", "correct-horse-99", throttle=self.throttle, ip=ip),
                200,
                "SEC-2: failures from a quiet period ago still counted toward a lock",
            )

    def test_ipv6_clients_are_throttled_per_64(self) -> None:
        """SEC-2: one host rotating through its IPv6 /64 is still one client."""
        with mock.patch.object(throttle, "IP_LOCKOUT_AFTER", 3), Auth(self.db_path) as a:
            for i in range(3):
                self._codes(a.authenticate, f"ghost{i}", "wrong-pass", throttle=self.throttle, ip=f"2001:db8:1:2::{i + 1:x}")
            self.assertEqual(
                self._codes(a.authenticate, "alice", "correct-horse-99", throttle=self.throttle, ip="2001:db8:1:2:ffff::9"),
                429,
                "SEC-2: rotating addresses within one IPv6 /64 escaped the per-client lock",
            )
            self.assertEqual(
                self._codes(a.authenticate, "alice", "correct-horse-99", throttle=self.throttle, ip="2001:db8:1:3::1"), 200
            )
            for i in range(3):
                self._codes(a.authenticate, f"ghost{i}", "wrong-pass", throttle=self.throttle, ip="::ffff:198.51.100.30")
            self.assertEqual(
                self._codes(a.authenticate, "alice", "correct-horse-99", throttle=self.throttle, ip="198.51.100.30"), 429
            )

    def test_throttle_keys_stay_small_for_huge_usernames(self) -> None:
        """SEC-2: a huge username cannot make a huge throttle key."""
        with Auth(self.db_path) as a:
            self._codes(a.authenticate, "u" * 100_000, "wrong-pass", throttle=self.throttle, ip="198.51.100.13")
        longest = max(map(len, self.throttle._fails))
        self.assertLessEqual(longest, 200, f"SEC-2: {longest}-character throttle key")


class UiTokenBucketTests(_AuthCase):
    """The all-clients bucket a short UI token's failures count in (A-09)."""

    token = "t" * 20  # shorter than UI_TOKEN_MIN_LENGTH

    def _wrong(self, client: str) -> tuple[bool, bool]:
        return self.throttle.verify_ui_token(client, "wrong", self.token)

    def _guess_from_fresh_clients(self, n: int, net: int) -> None:
        """*n* wrong guesses, each from a client of its own (none locks alone)."""
        for i in range(n):
            self.assertEqual(self._wrong(f"10.{net}.{i // 250}.{i % 250}"), (False, False))

    def test_a_correct_token_leaves_the_all_clients_count(self) -> None:
        """A-29: a correct token clears its own client's failures only, so an
        attacker interleaving with a legitimate poller gains no guesses."""
        self._guess_from_fresh_clients(throttle.UI_TOKEN_LOCKOUT_AFTER - 1, net=1)
        self.assertEqual(self.throttle.verify_ui_token("10.9.0.1", self.token, self.token), (True, False))
        self.assertEqual(self._wrong("10.2.0.1"), (False, False))  # the limit-th: locks
        self.assertEqual(
            self._wrong("10.2.0.2"),
            (False, True),
            "A-29: a correct token reset the all-clients count",
        )

    def test_a_flood_of_new_keys_cannot_evict_the_all_clients_count(self) -> None:
        """A-29: when the table is full, eviction skips the all-clients bucket,
        so a flood of fresh throttle keys cannot reset it."""
        with mock.patch.object(throttle, "_MAX_THROTTLE_ENTRIES", 20):
            self._guess_from_fresh_clients(3, net=1)
            for i in range(200):
                self.throttle.reserve_attempt(f"10.3.0.{i}", "nobody")
            self._guess_from_fresh_clients(throttle.UI_TOKEN_LOCKOUT_AFTER - 3, net=2)
            self.assertEqual(
                self._wrong("10.4.0.1"),
                (False, True),
                "A-29: a flood of new throttle keys evicted the all-clients count",
            )


class LoginRaceTests(_AuthCase):
    def setUp(self) -> None:
        super().setUp()
        scrypt = mock.patch("music_scout.infra.passwords.hashlib.scrypt", side_effect=_fast_scrypt)
        scrypt.start()
        self.addCleanup(scrypt.stop)
        with Auth(self.db_path) as a:
            a.create_first_admin("alice", "correct-horse-99")

    def _login_while(self, sql: str) -> tuple[int, int]:
        """Log in while *sql* commits on another connection mid-login."""
        real_verify = passwords.verify_password

        def meanwhile(password: str, stored: str) -> bool:
            with closing(sqlite3.connect(self.db_path)) as other:
                other.execute(sql)
                other.commit()
            return real_verify(password, stored)

        with (
            mock.patch.object(passwords, "verify_password", side_effect=meanwhile),
            Auth(self.db_path) as a,
        ):
            code = self._codes(a.authenticate, "alice", "correct-horse-99", throttle=self.throttle, ip="198.51.100.40")
        with Auth(self.db_path) as a:
            sessions = a._conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        return code, sessions

    def test_password_change_during_login_wins(self) -> None:
        """SEC-13: a login verified against a superseded password mints no session."""
        self.assertEqual(
            self._login_while("UPDATE users SET pw='scrypt$32768$8$1$AA==$AA==' WHERE username='alice'"),
            (401, 0),
            "SEC-13: login minted a session for a password changed meanwhile",
        )

    def test_disable_during_login_wins(self) -> None:
        """SEC-13: a user disabled mid-login gets no session."""
        self.assertEqual(
            self._login_while("UPDATE users SET disabled=1 WHERE username='alice'"),
            (401, 0),
            "SEC-13: login minted a session for a user disabled meanwhile",
        )


class HashLimitTests(_AuthCase):
    def test_concurrent_hashing_is_bounded_and_waits_time_out(self) -> None:
        """SEC-4: at most 2–4 scrypt runs at once; extra callers get 503 after a bounded wait."""
        release = threading.Event()
        cond = threading.Condition()
        state = {"now": 0, "peak": 0, "entered": 0, "refused": 0}

        def blocking_scrypt(password: bytes, **kw) -> bytes:
            with cond:
                state["now"] += 1
                state["entered"] += 1
                state["peak"] = max(state["peak"], state["now"])
                cond.notify_all()
            release.wait(5)
            with cond:
                state["now"] -= 1
            return _fast_scrypt(password, **kw)

        codes: list[int] = []

        def hash_one() -> None:
            code = self._codes(passwords.hash_password, "correct-horse-99")
            with cond:
                codes.append(code)
                if code != 200:
                    state["refused"] += 1
                cond.notify_all()

        n_threads = 8
        with (
            mock.patch("music_scout.infra.passwords.hashlib.scrypt", side_effect=blocking_scrypt),
            mock.patch.object(passwords, "HASH_WAIT_S", 0.05),
        ):
            threads = [threading.Thread(target=hash_one) for _ in range(n_threads)]
            for t in threads:
                t.start()
            with cond:
                cond.wait_for(lambda: state["entered"] + state["refused"] == n_threads, timeout=3)
                peak, refused = state["peak"], state["refused"]
            release.set()
            for t in threads:
                t.join(5)
        self.assertLessEqual(peak, 4, f"SEC-4: {peak} concurrent scrypt runs")
        self.assertGreaterEqual(peak, 2)
        self.assertEqual(refused, n_threads - peak)
        self.assertEqual(sorted(set(codes)), [200, 503])

    def test_login_when_hashing_is_saturated_returns_503_and_charges_nothing(self) -> None:
        """SEC-4/SEC-2: a busy refusal is not a failed guess and never locks the user out."""
        with (
            mock.patch("music_scout.infra.passwords.hashlib.scrypt", side_effect=_fast_scrypt),
            Auth(self.db_path) as a,
        ):
            a.create_first_admin("alice", "correct-horse-99")
        release = threading.Event()
        cond = threading.Condition()
        state = {"entered": 0, "finished": 0}

        def scrypt(password: bytes, **kw) -> bytes:
            if threading.current_thread().name.startswith("holder"):
                with cond:
                    state["entered"] += 1
                    cond.notify_all()
                release.wait(5)
            return _fast_scrypt(password, **kw)

        def hold() -> None:
            self._codes(passwords.hash_password, "x" * 12)
            with cond:
                state["finished"] += 1
                cond.notify_all()

        n_holders = 4
        with (
            mock.patch("music_scout.infra.passwords.hashlib.scrypt", side_effect=scrypt),
            mock.patch.object(passwords, "HASH_WAIT_S", 0.02),
        ):
            holders = [threading.Thread(target=hold, name=f"holder{i}") for i in range(n_holders)]
            for t in holders:
                t.start()
            with cond:
                self.assertTrue(
                    cond.wait_for(
                        lambda: state["entered"] + state["finished"] == n_holders, timeout=3
                    )
                )
            try:
                with Auth(self.db_path) as a:
                    for _ in range(throttle.LOCKOUT_AFTER + 2):
                        self.assertEqual(
                            self._codes(
                                a.authenticate, "alice", "correct-horse-99", throttle=self.throttle, ip="198.51.100.11"
                            ),
                            503,
                            "SEC-4: login did not refuse while every hash slot was busy",
                        )
            finally:
                release.set()
                for t in holders:
                    t.join(5)
            with Auth(self.db_path) as a:
                self.assertEqual(
                    self._codes(a.authenticate, "alice", "correct-horse-99", throttle=self.throttle, ip="198.51.100.11"), 200
                )

    def test_setup_checks_setup_required_before_hashing(self) -> None:
        """SEC-4: a refused setup (users exist) runs no scrypt at all."""
        with (
            mock.patch("music_scout.infra.passwords.hashlib.scrypt", side_effect=_fast_scrypt),
            Auth(self.db_path) as a,
        ):
            a.create_first_admin("alice", "correct-horse-99")
        with (
            mock.patch("music_scout.infra.passwords.hashlib.scrypt", side_effect=_fast_scrypt) as m_scrypt,
            Auth(self.db_path) as a,
        ):
            self.assertEqual(self._codes(a.create_first_admin, "mallory", "correct-horse-99"), 409)
        self.assertEqual(m_scrypt.call_count, 0, "SEC-4: setup hashed before checking setup_required")


class RehashTests(_AuthCase):
    def test_successful_login_upgrades_outdated_hash_parameters(self) -> None:
        """SEC-13: needs_rehash runs on successful login and re-hashes with current params."""
        with mock.patch.object(passwords, "_SCRYPT_N", 2 ** 14), Auth(self.db_path) as a:
            a.create_first_admin("alice", "correct-horse-99")

        def stored() -> str:
            with Auth(self.db_path) as a:
                return a._conn.execute("SELECT pw FROM users WHERE username='alice'").fetchone()[0]

        self.assertTrue(stored().startswith("scrypt$16384$"))
        with Auth(self.db_path) as a:
            a.authenticate("alice", "correct-horse-99", throttle=self.throttle)
        self.assertTrue(
            stored().startswith(f"scrypt${2 ** 15}$8$1$"), f"SEC-13: hash not upgraded: {stored()[:20]}"
        )
        with Auth(self.db_path) as a:
            p, _tok, _age = a.authenticate("alice", "correct-horse-99", throttle=self.throttle)
        self.assertEqual(p.username, "alice")


if __name__ == "__main__":
    unittest.main()
