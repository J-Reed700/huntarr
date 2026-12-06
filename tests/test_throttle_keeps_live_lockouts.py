"""A full throttle table never forgets a lockout that is still running.

When the table filled up, eviction dropped expired and open entries first,
then the oldest ones whatever their state. A flood of new keys therefore
evicted live lockouts, and each evicted lockout bought fresh guesses. Now a
table holding only live lockouts refuses new keys until one expires.
"""
from __future__ import annotations

import unittest
from unittest import mock

from huntarr import throttle

_MAX = 20


class LiveLockoutTest(unittest.TestCase):
    def setUp(self) -> None:
        self._clear()
        self.addCleanup(self._clear)
        cap = mock.patch.object(throttle, "_MAX_THROTTLE_ENTRIES", _MAX)
        cap.start()
        self.addCleanup(cap.stop)

    @staticmethod
    def _clear() -> None:
        with throttle._fails_lock:
            throttle._fails.clear()

    @staticmethod
    def _lock(ip: str, subject: str) -> None:
        for _ in range(throttle.LOCKOUT_AFTER):
            throttle.reserve_attempt(ip, subject)

    def test_a_flood_of_lockouts_does_not_evict_an_earlier_one(self) -> None:
        self._lock("10.5.0.1", "admin")
        self.assertTrue(throttle.reserve_attempt("10.5.0.1", "admin"))
        for i in range(2 * _MAX):
            self._lock(f"10.6.{i}.1", "nobody")
        self.assertTrue(throttle.reserve_attempt("10.5.0.1", "admin"),
                        "a flood of new keys evicted a live lockout")
        self.assertLessEqual(len(throttle._fails), _MAX)

    def test_a_table_full_of_lockouts_refuses_new_keys(self) -> None:
        token = "t" * throttle.UI_TOKEN_MIN_LENGTH       # one bucket per client
        for i in range(2 * _MAX):
            for _ in range(throttle.LOCKOUT_AFTER):
                throttle.verify_ui_token(f"10.6.{i}.1", "wrong", token)
        self.assertEqual(len(throttle._fails), _MAX)
        self.assertTrue(throttle.reserve_attempt("10.7.0.1", "admin"),
                        "a new key was let through uncounted")
        self.assertEqual(throttle.verify_ui_token("10.7.0.1", "guess", token), (False, True),
                         "a guess was compared that could not be counted")
        self.assertEqual(len(throttle._fails), _MAX)


if __name__ == "__main__":
    unittest.main()
