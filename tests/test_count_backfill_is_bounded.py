"""MusicBrainz track-count backfill runs on one bounded, deduping worker (OPS-9).

Every want request used to start its own thread; a burst of requests became
a burst of threads all hammering MusicBrainz for the same release groups.
"""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.services import count_backfill
from tests.support.configs import make_cfg


def _backfill_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "count-backfill" and t.is_alive()]


class CountBackfill(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = make_cfg(state_dir=Path(self.tmp.name))
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        self.calls: list[str] = []
        self.calls_lock = threading.Lock()

        def slow_count(rgid: str, *, cfg) -> int:
            with self.calls_lock:
                self.calls.append(rgid)
            self.release.wait(5)
            return 0

        patcher = mock.patch("music_scout.clients.mb.rg_track_count", side_effect=slow_count)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _drain(self, expected_calls: int) -> None:
        self.release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self.calls_lock:
                done = len(self.calls) >= expected_calls
            if done and not _backfill_threads():
                return
            time.sleep(0.01)

    def test_burst_of_requests_uses_one_worker(self) -> None:
        """OPS-9: N concurrent backfill requests must not start N threads."""
        for i in range(8):
            count_backfill.submit(self.cfg, [(f"k{i}", f"rg{i}")])
        self.assertLessEqual(len(_backfill_threads()), 1, "OPS-9: one thread per request")
        self._drain(8)

    def test_duplicate_requests_are_fetched_once(self) -> None:
        """OPS-9: the same release group queued repeatedly is looked up once."""
        for _ in range(5):
            count_backfill.submit(self.cfg, [("k1", "rg1")])
        self._drain(1)
        self.assertEqual(self.calls.count("rg1"), 1, "OPS-9: duplicate MusicBrainz lookups")

    def test_queue_is_bounded(self) -> None:
        """OPS-9: a flood of distinct requests is capped, not queued without limit."""
        count_backfill.submit(self.cfg, [(f"k{i}", f"rg{i}") for i in range(5000)])
        self._drain(1)
        self.assertLess(len(self.calls), 5000, "OPS-9: unbounded backfill queue")


if __name__ == "__main__":
    unittest.main()
