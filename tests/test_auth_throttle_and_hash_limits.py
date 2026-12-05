"""Brute-force throttle and password-hash resource limits (SEC-2, SEC-4, SEC-13)."""
from __future__ import annotations

import hashlib
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from huntarr import auth as auth_mod
from huntarr.auth import Auth, AuthError
from huntarr.db import reset_schema_cache

def _fast_scrypt(password: bytes, *, salt: bytes, n: int, r: int, p: int, maxmem: int, dklen: int) -> bytes:
    return hashlib.sha256(password + salt + f"{n}:{r}:{p}".encode()).digest()[:dklen]


class _AuthCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "huntarr.db"
        reset_schema_cache()
        self.addCleanup(reset_schema_cache)
        self._clear_throttle()
        self.addCleanup(self._clear_throttle)
        for patch in (
            mock.patch.object(auth_mod, "FAIL_DELAY", 0.0),
            mock.patch.object(auth_mod, "_DUMMY_PW_HASH", None),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    @staticmethod
    def _clear_throttle() -> None:
        with auth_mod._fails_lock:
            auth_mod._fails.clear()

    def _codes(self, fn, *args, **kwargs) -> int:
        try:
            fn(*args, **kwargs)
        except AuthError as exc:
            return exc.code
        return 200


class ThrottleTests(_AuthCase):
    def setUp(self) -> None:
        super().setUp()
        scrypt = mock.patch("huntarr.auth.hashlib.scrypt", side_effect=_fast_scrypt)
        self.scrypt = scrypt.start()
        self.addCleanup(scrypt.stop)
        with Auth(self.db_path) as a:
            a.create_first_admin("alice", "correct-horse-99")

    def test_failures_across_usernames_lock_the_source_ip(self) -> None:
        """SEC-2: a per-IP bucket spans usernames (password spraying)."""
        ip = "198.51.100.7"
        with Auth(self.db_path) as a:
            for i in range(200):
                if self._codes(a.authenticate, f"ghost{i}", "wrong-password", ip=ip) == 429:
                    break
            else:
                self.fail("SEC-2: 200 failures across usernames never locked the source IP")
            self.assertEqual(
                self._codes(a.authenticate, "alice", "correct-horse-99", ip=ip), 429
            )
            self.assertEqual(
                self._codes(a.authenticate, "alice", "correct-horse-99", ip="198.51.100.8"), 200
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
                code = self._codes(a.authenticate, "alice", "wrong-password", ip="198.51.100.9")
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
            auth_mod.LOCKOUT_AFTER,
            f"SEC-2: {len(verifies)} concurrent guesses were verified (limit {auth_mod.LOCKOUT_AFTER})",
        )
        self.assertEqual(codes.count(401), auth_mod.LOCKOUT_AFTER)
        self.assertEqual(codes.count(429), n_threads - auth_mod.LOCKOUT_AFTER)

    def test_success_clears_the_user_bucket(self) -> None:
        """SEC-2: a correct password resets the per-user counter (behaviour kept)."""
        ip = "198.51.100.10"
        with Auth(self.db_path) as a:
            for _ in range(auth_mod.LOCKOUT_AFTER - 1):
                self.assertEqual(self._codes(a.authenticate, "alice", "nope-nope", ip=ip), 401)
            self.assertEqual(self._codes(a.authenticate, "alice", "correct-horse-99", ip=ip), 200)
            for _ in range(auth_mod.LOCKOUT_AFTER - 1):
                self.assertEqual(self._codes(a.authenticate, "alice", "nope-nope", ip=ip), 401)
            self.assertEqual(self._codes(a.authenticate, "alice", "correct-horse-99", ip=ip), 200)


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
            code = self._codes(auth_mod.hash_password, "correct-horse-99")
            with cond:
                codes.append(code)
                if code != 200:
                    state["refused"] += 1
                cond.notify_all()

        n_threads = 8
        with (
            mock.patch("huntarr.auth.hashlib.scrypt", side_effect=blocking_scrypt),
            mock.patch.object(auth_mod, "HASH_WAIT_S", 0.05, create=True),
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
        with mock.patch("huntarr.auth.hashlib.scrypt", side_effect=_fast_scrypt):
            with Auth(self.db_path) as a:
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
            self._codes(auth_mod.hash_password, "x" * 12)
            with cond:
                state["finished"] += 1
                cond.notify_all()

        n_holders = 4
        with (
            mock.patch("huntarr.auth.hashlib.scrypt", side_effect=scrypt),
            mock.patch.object(auth_mod, "HASH_WAIT_S", 0.02, create=True),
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
                    for _ in range(auth_mod.LOCKOUT_AFTER + 2):
                        self.assertEqual(
                            self._codes(
                                a.authenticate, "alice", "correct-horse-99", ip="198.51.100.11"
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
                    self._codes(a.authenticate, "alice", "correct-horse-99", ip="198.51.100.11"), 200
                )

    def test_setup_checks_setup_required_before_hashing(self) -> None:
        """SEC-4: a refused setup (users exist) runs no scrypt at all."""
        with mock.patch("huntarr.auth.hashlib.scrypt", side_effect=_fast_scrypt):
            with Auth(self.db_path) as a:
                a.create_first_admin("alice", "correct-horse-99")
        with mock.patch("huntarr.auth.hashlib.scrypt", side_effect=_fast_scrypt) as m_scrypt:
            with Auth(self.db_path) as a:
                self.assertEqual(self._codes(a.create_first_admin, "mallory", "correct-horse-99"), 409)
        self.assertEqual(m_scrypt.call_count, 0, "SEC-4: setup hashed before checking setup_required")


class RehashTests(_AuthCase):
    def test_successful_login_upgrades_outdated_hash_parameters(self) -> None:
        """SEC-13: needs_rehash runs on successful login and re-hashes with current params."""
        with mock.patch.object(auth_mod, "_SCRYPT_N", 2 ** 14):
            with Auth(self.db_path) as a:
                a.create_first_admin("alice", "correct-horse-99")

        def stored() -> str:
            with Auth(self.db_path) as a:
                return a._conn.execute("SELECT pw FROM users WHERE username='alice'").fetchone()[0]

        self.assertTrue(stored().startswith("scrypt$16384$"))
        with Auth(self.db_path) as a:
            a.authenticate("alice", "correct-horse-99")
        self.assertTrue(
            stored().startswith(f"scrypt${2 ** 15}$8$1$"), f"SEC-13: hash not upgraded: {stored()[:20]}"
        )
        with Auth(self.db_path) as a:
            p, _tok, _age = a.authenticate("alice", "correct-horse-99")
        self.assertEqual(p.username, "alice")


if __name__ == "__main__":
    unittest.main()
