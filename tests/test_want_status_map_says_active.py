"""The want map behind the artist, album and playlist views says whether some
source hunts each want, so they can show an idle want as idle.

It sent id, status and attempts only, so those views never knew a want was
idle, while the queue (which reads whole want rows) did.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from music_scout.data.state import MusicScoutState
from tests.support.configs import make_cfg

CFG = make_cfg()  # no artist blocklist


class StatusMapActiveTest(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.st = MusicScoutState(Path(td.name) / "music_scout.db")
        self.addCleanup(self.st.close)

    def test_each_entry_says_whether_a_source_hunts_it(self) -> None:
        self.st.wants.upsert_want("release:rg:rg-1", "Air", "Moon Safari", 1998, 10, "request", cfg=CFG)
        # a playlist link without the playlist's id names no playlist, so nothing hunts it
        self.st.wants.upsert_want("release:rg:rg-2", "Air", "Talkie Walkie", 2004, 11, "playlist:Gym", cfg=CFG)
        idle = self.st.wants.want_by_key("release:rg:rg-2")
        self.st._conn.execute("INSERT INTO want_aliases (key, want_id) VALUES ('alias:rg-2', ?)", (idle.id,))
        m = self.st.want_queries.wants_status_map(["release:rg:rg-1", "release:rg:rg-2", "alias:rg-2"])
        self.assertIs(m["release:rg:rg-1"]["active"], True)
        self.assertIs(m["release:rg:rg-2"]["active"], False)
        self.assertIs(m["alias:rg-2"]["active"], False, "an alias entry left out whether the want is hunted")


if __name__ == "__main__":
    unittest.main()
