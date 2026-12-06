"""m5: when beets refuses to drop a row after its file was quarantined, the
row stays, so the file goes back where beets expects it, and the run does
not count it as moved."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.library_fixture import BeetsLibrary


class RemovalDbFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))
        self.album_id = self.lib.add_album("A", "Alb", art=b"JPEG")
        self.tracks = [self.lib.add_item(self.album_id, "A", "Alb", f"0{i}") for i in (1, 2)]

    def tearDown(self) -> None:
        self._td.cleanup()

    def _refuse_delete(self, table: str, row_id: int) -> None:
        """beets' DB refuses to drop one row (locked, corrupt, read-only page)."""
        self.lib.sql(f"CREATE TRIGGER refuse BEFORE DELETE ON {table} WHEN OLD.id = {row_id}"
                     " BEGIN SELECT RAISE(ABORT, 'database is locked'); END")

    def test_a_track_whose_row_stays_goes_back(self) -> None:
        """m5: the item's file must not sit in quarantine under a row beets kept."""
        kept_id, kept_path = self.tracks[0]
        self._refuse_delete("items", kept_id)

        _, res = self.lib.run("--artist=A", "--apply")

        self.assertTrue(kept_path.is_file(), "m5: the file of a row beets kept stayed in quarantine")
        self.assertEqual(self.lib.sql("SELECT id FROM items"), [(kept_id,)])
        self.assertEqual(res["moved"], 1, f"m5: a track whose row stayed was counted as moved: {res}")
        self.assertFalse(res["ok"], res)

        _, res = self.lib.undo()

        self.assertTrue(res["ok"], res)
        self.assertEqual([p.read_bytes() for _, p in self.tracks], [b"audio", b"audio"])

    def test_art_whose_album_row_stays_goes_back(self) -> None:
        """m5: the cover of an album row beets kept goes back with it."""
        art = self.lib.music / "A" / "Alb" / "cover.jpg"
        self._refuse_delete("albums", self.album_id)

        _, res = self.lib.run("--artist=A", "--apply")

        self.assertTrue(art.is_file(), "m5: the art of an album row beets kept stayed in quarantine")
        self.assertEqual(self.lib.sql("SELECT id FROM albums"), [(self.album_id,)])
        self.assertEqual(res["albums_removed"], 0, res)

        _, res = self.lib.undo()

        self.assertTrue(res["ok"], res)
        self.assertEqual(art.read_bytes(), b"JPEG")
        self.assertEqual(len(self.lib.sql("SELECT id FROM items WHERE album_id=?", (self.album_id,))), 2)


if __name__ == "__main__":
    unittest.main()
