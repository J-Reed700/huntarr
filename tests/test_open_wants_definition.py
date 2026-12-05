"""Every "open wants" count agrees on what open means."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from huntarr.db import reset_schema_cache
from huntarr.state import HuntarrState


class OpenWantsDefinitionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.st = HuntarrState(Path(self._tmp.name) / "huntarr.db")
        for status in ("wanted", "grabbed", "exhausted", "skipped", "done"):
            key = f"k-{status}"
            self.st.upsert_want(key, "Artist", f"Album {status}", 2020, 10, "manual")
            self.st._conn.execute("UPDATE wants SET status=? WHERE spotify_album_id=?", (status, key))
        self.st._conn.commit()

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        self._tmp.cleanup()

    def test_artist_list_and_artist_detail_count_the_same_wants(self) -> None:
        """WANT-OPEN: /api/artists (open_wants_by_artist) and the library artist detail
        (open_wants_count_for_artists) must report the same open_wants."""
        by_artist = self.st.open_wants_by_artist().get("Artist", 0)
        detail = self.st.open_wants_count_for_artists(["Artist"])
        self.assertEqual(by_artist, detail, "WANT-OPEN: artist list and artist detail disagree")
        self.assertEqual(detail, 3, "WANT-OPEN: open = wanted + grabbed + exhausted")

    def test_all_open_uses_the_same_definition(self) -> None:
        """WANT-OPEN: the repo's all_open() returns exactly the wants the artist counts call open."""
        statuses = sorted(w.status for w in self.st.all_open())
        self.assertEqual(statuses, ["exhausted", "grabbed", "wanted"], "WANT-OPEN: all_open disagrees")


if __name__ == "__main__":
    unittest.main()
