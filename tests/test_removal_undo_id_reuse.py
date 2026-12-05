"""DATA-2: undo never replaces a beets row — not even one that reused the
ids of the removed album after it was gone."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from library_fixture import BeetsLibrary


class UndoIdReuseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_undo_keeps_the_newer_album_that_reused_the_ids(self) -> None:
        """DATA-2: remove the newest album, import another (SQLite hands out the
        same ids), undo — the new album's rows and attributes stay intact."""
        lib = self.lib
        keep = lib.add_album("Keep", "Stays")
        lib.add_item(keep, "Keep", "Stays", "01")
        gone = lib.add_album("Gone", "Removed")
        gone_items = [lib.add_item(gone, "Gone", "Removed", f"0{i}") for i in (1, 2)]
        lib.add_attr("album_attributes", gone, "mood", "sad")
        lib.add_attr("item_attributes", gone_items[0][0], "rating", "5")

        _, res = lib.run("--artist=Gone", "--apply")
        self.assertTrue(res["ok"], res)

        new = lib.add_album("New", "Arrival")
        new_items = [lib.add_item(new, "New", "Arrival", f"0{i}") for i in (1, 2)]
        lib.add_attr("album_attributes", new, "mood", "happy")
        lib.add_attr("item_attributes", new_items[0][0], "rating", "1")
        self.assertEqual(new, gone, "precondition: SQLite reused the album id")
        self.assertEqual([i for i, _ in new_items], [i for i, _ in gone_items],
                         "precondition: SQLite reused the item ids")

        lib.undo()

        self.assertEqual(lib.sql("SELECT albumartist, album FROM albums WHERE id=?", (new,)),
                         [("New", "Arrival")], "DATA-2: undo overwrote the newer album row")
        for iid, path in new_items:
            self.assertEqual(lib.sql("SELECT album_id, path FROM items WHERE id=?", (iid,)),
                             [(new, str(path).encode())], "DATA-2: undo overwrote a newer item row")
        self.assertEqual(lib.attr("album_attributes", new, "mood"), "happy",
                         "DATA-2: undo overwrote the newer album's attributes")
        self.assertEqual(lib.attr("item_attributes", new_items[0][0], "rating"), "1",
                         "DATA-2: undo overwrote the newer item's attributes")

        (restored,) = lib.sql("SELECT id FROM albums WHERE albumartist='Gone'")
        restored_id = restored[0]
        self.assertNotEqual(restored_id, new)
        self.assertEqual(lib.attr("album_attributes", restored_id, "mood"), "sad")
        rows = lib.sql("SELECT id, album_id, path FROM items WHERE albumartist='Gone' ORDER BY path")
        self.assertEqual([(a, p) for _, a, p in rows],
                         [(restored_id, str(path).encode()) for _, path in gone_items],
                         "DATA-2: restored items not remapped onto the restored album")
        first_restored = rows[0][0]
        self.assertEqual(lib.attr("item_attributes", first_restored, "rating"), "5")
        for _, path in gone_items:
            self.assertTrue(path.is_file())


if __name__ == "__main__":
    unittest.main()
