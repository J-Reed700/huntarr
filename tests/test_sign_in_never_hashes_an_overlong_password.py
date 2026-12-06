"""Sign-in never runs scrypt over a password no account can have.

The password policy caps a password at MAX_PASSWORD characters, but a
sign-in hashed whatever it was sent, up to the 1 MiB request body, inside
one of the two process-wide hashing slots. An over-long password now fails
at once and still counts against the throttle.
"""
from __future__ import annotations

import hashlib
import unittest
from unittest import mock

from huntarr import auth, throttle


class OverlongPasswordTest(unittest.TestCase):
    def setUp(self) -> None:
        self._clear()
        self.addCleanup(self._clear)
        seen: list[int] = []
        self.seen = seen

        def scrypt(password: bytes, *, salt: bytes, **_kw) -> bytes:
            seen.append(len(password))
            return hashlib.sha256(password + salt).digest()

        patch = mock.patch("huntarr.auth.hashlib.scrypt", side_effect=scrypt)
        patch.start()
        self.addCleanup(patch.stop)
        self.stored = auth.hash_password("correct-horse-99")
        seen.clear()

    @staticmethod
    def _clear() -> None:
        with throttle._fails_lock:
            throttle._fails.clear()

    def test_an_overlong_password_is_refused_unhashed(self) -> None:
        self.assertFalse(auth._verify_attempt("10.9.0.1", "alice", "x" * (1 << 20), self.stored))
        self.assertEqual(self.seen, [], "an over-long password was hashed")

    def test_it_still_counts_as_a_failure(self) -> None:
        for _ in range(throttle.LOCKOUT_AFTER):
            auth._verify_attempt("10.9.0.1", "alice", "x" * 300, self.stored)
        with self.assertRaises(auth.AuthError) as locked:
            auth._verify_attempt("10.9.0.1", "alice", "correct-horse-99", self.stored)
        self.assertEqual(locked.exception.code, 429)

    def test_a_password_at_the_limit_is_still_checked(self) -> None:
        self.assertFalse(auth._verify_attempt("10.9.0.1", "alice", "y" * 256, self.stored))
        self.assertEqual(self.seen, [256])


if __name__ == "__main__":
    unittest.main()
