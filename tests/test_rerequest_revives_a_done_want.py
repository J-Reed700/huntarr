"""Asking again for an album whose want is done hunts it again.

A done want was closed for good: a user who removed the album, or whose
gap-fill finished but left tracks missing, asked again and got "already
queued" while nothing was hunted. Only automatic sources leave a closed
want closed; an explicit request (``resurrect=True``) reopens it.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from music_scout.data.state import MusicScoutState
from tests.support.configs import make_cfg

CFG = make_cfg()  # no artist blocklist


class RerequestTest(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.st = MusicScoutState(Path(td.name) / "music_scout.db")
        self.addCleanup(self.st.close)

    def _want(self, status: str, source: str = "request") -> int:
        key = "request:rg:rg-1"
        self.assertTrue(self.st.wants.upsert_want(key, "Air", "Talkie Walkie", 2004, 11, source, cfg=CFG))
        want = self.st.wants.want_by_key(key)
        self.assertTrue(self.st.want_status.set_status(want.id, status, from_statuses=("wanted",)))
        return want.id

    def test_an_explicit_request_reopens_a_done_want(self) -> None:
        wid = self._want("done")
        added = self.st.wants.upsert_want("request:rg:rg-1", "Air", "Talkie Walkie", 2004, 11, "request", resurrect=True, cfg=CFG)
        self.assertTrue(added, "re-requesting a done album queued nothing")
        self.assertEqual(self.st.wants.get_want(wid).status, "wanted")

    def test_an_automatic_source_leaves_a_done_want_closed(self) -> None:
        wid = self._want("done", source="playlist:Gym")
        self.assertFalse(self.st.wants.upsert_want("request:rg:rg-1", "Air", "Talkie Walkie", 2004, 11, "playlist:Run", cfg=CFG))
        self.assertEqual(self.st.wants.get_want(wid).status, "done")


if __name__ == "__main__":
    unittest.main()
