"""DATA-11: re-requesting missing albums is all-or-nothing."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data.state import MusicScoutState
from music_scout.services import recovery
from tests.library_fixture import BeetsLibrary


def _missing_track(item_id: int, album_id: int, album: str) -> dict:
    return {"id": item_id, "album_id": album_id, "albumartist": "Band", "album": album,
            "year": 2020, "bytes": 100, "album_track_total": 10}


class RequeueAlbumsAtomicityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.cfg = BeetsLibrary(Path(self._td.name)).cfg()
        self.st = MusicScoutState(self.cfg.state_db)
        self.addCleanup(self.st.close)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_a_failure_rolls_back_the_whole_batch(self) -> None:
        """DATA-11: the exception was swallowed inside the transaction, so the
        albums before it committed while the caller saw a "skipped" album."""
        gone = [_missing_track(1, 1, "First"), _missing_track(2, 2, "Second")]
        real = self.st.wants.set_priority
        calls: list[str] = []

        def flaky(key: str, priority: int) -> bool:
            calls.append(key)
            if len(calls) == 2:
                raise RuntimeError("disk I/O error")
            return real(key, priority)

        with mock.patch.object(self.st.wants, "set_priority", flaky), \
                self.assertRaises(RuntimeError, msg="DATA-11: requeue swallowed a failure mid-batch"):
            recovery.requeue_albums(self.cfg, self.st, gone)

        self.assertIsNone(self.st.wants.want_by_key("recovery:a1"), "DATA-11: partial batch committed")
        self.assertIsNone(self.st.wants.want_by_key("recovery:a2"))

    def test_success_queues_every_album(self) -> None:
        gone = [_missing_track(1, 1, "First"), _missing_track(2, 2, "Second")]
        self.assertEqual(recovery.requeue_albums(self.cfg, self.st, gone), (2, 0))
        self.assertIsNotNone(self.st.wants.want_by_key("recovery:a1"))
        self.assertIsNotNone(self.st.wants.want_by_key("recovery:a2"))


if __name__ == "__main__":
    unittest.main()
