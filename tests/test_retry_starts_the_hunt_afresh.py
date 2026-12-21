"""Retry starts a grabbed or parked want's hunt afresh.

A want that missed enough searches before it was grabbed or parked keeps
those misses. Retry set it back to ``wanted`` with them, so the next
reconcile flipped it straight to ``exhausted`` without a search.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from music_scout.core import domain
from music_scout.data.state import MusicScoutState
from tests.support.configs import make_cfg

CFG = make_cfg()  # no artist blocklist

_CAP = 8


class RetryStartsAfreshTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.st = MusicScoutState(Path(self._tmp.name) / "music_scout.db")
        self.st.wants.upsert_want("req:u2", "U2", "War", 1983, 2, "request", cfg=CFG)
        want = self.st.wants.want_by_key("req:u2")
        assert want is not None
        self.wid = want.id
        for _ in range(_CAP):
            self.st.hunt_queue.bump_backoff(self.st.wants.get_want(self.wid), 0)

    def tearDown(self) -> None:
        self.st.close()
        self._tmp.cleanup()

    def _retry_from(self, status: str) -> None:
        self.assertTrue(self.st.want_status.set_status(self.wid, status, "", from_statuses=("wanted",)))
        self.assertTrue(self.st.want_status.retry_now(self.wid))
        want = self.st.wants.get_want(self.wid)
        assert want is not None
        self.assertEqual(want.status, "wanted")
        self.assertFalse(
            domain.misses_exhausted(
                want.search_misses, want.window_misses, in_drop_window=False, cap=_CAP
            ),
            f"a want retried from {status} is exhausted before it is searched",
        )
        self.assertEqual(want.attempts, 0)

    def test_retry_from_grabbed(self) -> None:
        self._retry_from("grabbed")

    def test_retry_from_skipped(self) -> None:
        self._retry_from("skipped")

    def test_retry_from_exhausted(self) -> None:
        self._retry_from("exhausted")


if __name__ == "__main__":
    unittest.main()
