"""The hunt's backoff never overwrites a change made during its search.

The hunt reads a want, searches for seconds, then backs it off. A Retry or
a park in between was overwritten: the backoff put the want back to sleep
and counted a miss against the fresh hunt.
"""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from music_scout.data.state import MusicScoutState
from tests.support.configs import make_cfg

CFG = make_cfg()  # no artist blocklist


class BackoffCasTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.st = MusicScoutState(Path(self._tmp.name) / "music_scout.db")
        self.st.wants.upsert_want("req:u2", "U2", "War", 1983, 2, "request", cfg=CFG)
        want = self.st.wants.want_by_key("req:u2")
        assert want is not None
        self.wid = want.id
        # Two earlier empty searches, now due again.
        for _ in range(2):
            self.st.hunt_queue.bump_backoff(self.st.wants.get_want(self.wid), -1)

    def tearDown(self) -> None:
        self.st.close()
        self._tmp.cleanup()

    def test_backoff_after_a_retry_is_dropped(self) -> None:
        seen = self.st.wants.get_want(self.wid)
        self.st.want_status.set_status(self.wid, "exhausted", "", from_statuses=("wanted",))
        self.assertTrue(self.st.want_status.retry_now(self.wid))
        self.assertFalse(self.st.hunt_queue.bump_backoff(seen, 3600))
        want = self.st.wants.get_want(self.wid)
        self.assertEqual(want.search_misses, 0, "the backoff counted a miss against the retried hunt")
        self.assertLessEqual(want.next_attempt_ts, time.time(), "the backoff put a retried want to sleep")

    def test_backoff_after_a_park_is_dropped(self) -> None:
        seen = self.st.wants.get_want(self.wid)
        self.st.want_status.set_status(self.wid, "skipped", "parked", from_statuses=("wanted",))
        self.assertFalse(self.st.hunt_queue.bump_backoff(seen, 3600))
        self.assertEqual(self.st.wants.get_want(self.wid).search_misses, 2)

    def test_backoff_of_an_unchanged_want_applies(self) -> None:
        seen = self.st.wants.get_want(self.wid)
        self.assertTrue(self.st.hunt_queue.bump_backoff(seen, 3600))
        want = self.st.wants.get_want(self.wid)
        self.assertEqual(want.search_misses, 3)
        self.assertGreater(want.next_attempt_ts, time.time())


if __name__ == "__main__":
    unittest.main()
