"""One failed track-count lookup does not strand the backfill queue (review R1 MINOR-5, OPS-9).

The worker drains every queued pair. An unexpected error from one lookup
(a MusicBrainz payload of an unexpected shape, say) is logged with its
traceback, and the worker moves on to the next pair instead of dying with
the rest of the queue still waiting.
"""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from music_scout.services import count_backfill
from tests.support.configs import make_cfg


class FailedLookup(unittest.TestCase):
    def test_an_unexpected_error_does_not_strand_the_queue(self) -> None:
        """R1 MINOR-5: the pair after a failing lookup is still fetched."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = make_cfg(state_dir=Path(tmp.name))
        second_fetched = threading.Event()

        def rg_track_count(rgid: str, *, cfg) -> int:
            if rgid == "rg1":
                raise KeyError("media")
            second_fetched.set()
            return 0

        backfill = count_backfill.CountBackfill(max_pending=8)
        with mock.patch("music_scout.clients.mb.rg_track_count", side_effect=rg_track_count), \
             self.assertLogs("music_scout.count_backfill", "ERROR") as logs:
            backfill.submit(cfg, [("k1", "rg1"), ("k2", "rg2")])
            self.assertTrue(second_fetched.wait(5),
                            "R1 MINOR-5: the worker died on one bad lookup and stranded the queue")
        self.assertIn("rg1", logs.output[0])


if __name__ == "__main__":
    unittest.main()
