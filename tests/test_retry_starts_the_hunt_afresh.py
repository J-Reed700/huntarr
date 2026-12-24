"""Retry starts a grabbed or parked want's hunt afresh.

A want that missed enough searches before it was grabbed or parked keeps
those misses. Retry set it back to ``wanted`` with them, so the next
reconcile flipped it straight to ``exhausted`` without a search.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from huntarr import domain
from huntarr.state import HuntarrState
from tests.support.configs import make_cfg

CFG = make_cfg()  # no artist blocklist

_CAP = 8


class RetryStartsAfreshTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.st = HuntarrState(Path(self._tmp.name) / "huntarr.db")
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

    def test_retry_from_exhausted_clears_stale_attempts_but_grabbed_keeps_them(self) -> None:
        # Stale YTMusic/Prowlarr attempt recorded before exhaustion
        self.st.grabs.note_tried(self.wid, "ytmusic", "OLAK5uy_test_playlist")
        self.assertEqual(
            self.st.grabs.tried_candidates(self.wid),
            {("ytmusic", "OLAK5uy_test_playlist")},
        )

        # Retrying while still grabbed preserves attempts so hunt moves to next peer
        self.assertTrue(self.st.want_status.set_status(self.wid, "grabbed", "", from_statuses=("wanted",)))
        self.assertTrue(self.st.want_status.retry_now(self.wid))
        self.assertEqual(
            self.st.grabs.tried_candidates(self.wid),
            {("ytmusic", "OLAK5uy_test_playlist")},
        )

        # Retrying once exhausted clears stale attempts so YTMusic/Prowlarr can be tried again
        self.assertTrue(self.st.want_status.set_status(self.wid, "exhausted", "unfindable", from_statuses=("wanted",)))
        self.assertTrue(self.st.want_status.retry_now(self.wid))
        self.assertEqual(self.st.grabs.tried_candidates(self.wid), set())

    def test_requeue_exhausted_resets_counters_and_attempts_preserving_sources(self) -> None:
        self.st.wants.upsert_want("req:other", "Blur", "Parklife", 1994, 16, "request", cfg=CFG)
        other = self.st.wants.want_by_key("req:other")
        assert other is not None

        self.st.grabs.note_tried(self.wid, "ytmusic", "OLAK5uy_old")
        self.assertTrue(
            self.st.want_status.set_status(
                self.wid, "exhausted", "unfindable: 8 searches", from_statuses=("wanted",)
            )
        )

        n = self.st.want_status.requeue_exhausted(note="requeued after beets fix")
        self.assertEqual(n, 1)

        w = self.st.wants.get_want(self.wid)
        assert w is not None
        self.assertEqual(w.status, "wanted")
        self.assertEqual(w.attempts, 0)
        self.assertEqual(w.search_misses, 0)
        self.assertEqual(w.next_attempt_ts, 0)
        self.assertEqual(w.note, "requeued after beets fix")
        self.assertEqual(self.st.grabs.tried_candidates(self.wid), set())

        # Non-exhausted want left untouched
        o = self.st.wants.get_want(other.id)
        assert o is not None
        self.assertEqual(o.status, "wanted")
        self.assertEqual(o.note, "")


if __name__ == "__main__":
    unittest.main()
