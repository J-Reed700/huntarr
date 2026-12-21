"""A Discover (browse) download ends with its transfer; it is never hunted.

Its want is named after a peer's folder, so beets never matches it by name.
It stayed grabbed until the claim went stale, then returned to ``wanted``,
and the hunt searched Soulseek for a folder name.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data.library.library import BeetsLibrary
from music_scout.data.state import MusicScoutState
from music_scout.services import reconcile
from tests.test_pipeline import _create_beets_db, _make_cfg

_PEER, _DIR = "peer1", "music/Some Folder"
_KEY = f"browse:{_PEER}:Some Folder"


class BrowseDownloadTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = _make_cfg(Path(self._tmp.name))
        _create_beets_db(self.cfg.beets_db)
        self.lib = BeetsLibrary(self.cfg.beets_db)
        self.st = MusicScoutState(self.cfg.state_db)
        self.st.wants.upsert_want(_KEY, "search label", "Some Folder", 0, 0, "browse", cfg=self.cfg)
        want = self.st.wants.want_by_key(_KEY)
        assert want is not None
        self.wid = want.id

    def tearDown(self) -> None:
        self.st.close()
        self._tmp.cleanup()

    def _grab(self) -> None:
        self.assertTrue(self.st.grabs.claim_grab(self.wid, _PEER, _DIR, from_statuses=("wanted",)))
        self.st.grabs.record_grab(self.wid, _PEER, _DIR)

    def _reconcile(self, **transfer: int) -> str:
        slskd = mock.MagicMock()
        slskd.download_states.return_value = {(_PEER, _DIR): {"active": 0, "pct": 100.0, **transfer}}
        reconcile.reconcile(self.cfg, self.st, self.lib, slskd)
        return self.st.wants.get_want(self.wid).status

    def test_finished_transfer_is_done(self) -> None:
        self._grab()
        self.assertEqual(self._reconcile(total=3, succeeded=3, errored=0, state="succeeded"), "done")

    def test_mostly_finished_transfer_is_done(self) -> None:
        self._grab()
        status = self._reconcile(total=5, succeeded=4, errored=1, state="partial_error")
        self.assertEqual(status, "done")

    def test_unfinished_transfer_stays_grabbed(self) -> None:
        self._grab()
        self.assertEqual(self._reconcile(total=3, succeeded=1, errored=0, active=2, state="active"), "grabbed")

    def test_failed_transfer_is_not_hunted_again(self) -> None:
        self._grab()
        status = self._reconcile(total=3, succeeded=0, errored=3, state="failed")
        self.assertNotEqual(status, "wanted", "a failed Discover download went back to the hunt")
        self.assertNotIn(self.wid, [w.id for w in self.st.hunt_queue.eligible_for_hunt(50)])

    def test_open_browse_want_is_never_hunted(self) -> None:
        # A refused enqueue hands the claim back, leaving the want wanted.
        self.assertNotIn(self.wid, [w.id for w in self.st.hunt_queue.eligible_for_hunt(50)])


if __name__ == "__main__":
    unittest.main()
