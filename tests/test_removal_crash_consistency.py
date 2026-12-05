"""DATA-1: a library removal is durable item by item, and undo only claims
success once everything the run recorded is back in place."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from library_fixture import BeetsLibrary


class RemovalCrashConsistencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))
        self.album_id = self.lib.add_album("A", "Alb")
        self.tracks = [self.lib.add_item(self.album_id, "A", "Alb", f"0{i}") for i in (1, 2, 3)]

    def tearDown(self) -> None:
        self._td.cleanup()

    def _item_ids(self) -> list[int]:
        return sorted(r[0] for r in self.lib.sql("SELECT id FROM items"))

    def test_undo_after_a_crash_restores_every_item_moved_before_it(self) -> None:
        """DATA-1: kill the removal after N file moves; undo must put those N back."""
        n = 2
        real_rename = os.rename
        calls: list[str] = []

        def dying_rename(src, dst):
            calls.append(str(src))
            if len(calls) > n:
                raise KeyboardInterrupt("simulated SIGKILL mid-removal")
            return real_rename(src, dst)

        with mock.patch("os.rename", dying_rename), self.assertRaises(KeyboardInterrupt):
            self.lib.run("--artist=A", "--apply")
        self.assertEqual(sum(1 for _, p in self.tracks if not p.exists()), n)

        _, res = self.lib.undo()

        for _, path in self.tracks:
            self.assertTrue(path.is_file(), f"DATA-1: {path.name} left in quarantine by undo after a crash")
        self.assertEqual(self._item_ids(), [iid for iid, _ in self.tracks],
                         "DATA-1: beets rows of the crashed run not restored")
        self.assertTrue(res["ok"], res)
        self.assertTrue(json.loads(self.lib.manifest().read_text())["undone_ts"])

    def test_partial_undo_reports_counts_and_stays_undoable(self) -> None:
        """DATA-1: a file lost from quarantine makes undo ok:false with counts,
        and undone_ts stays unset so the run can be undone again."""
        _, res = self.lib.run("--artist=A", "--apply")
        self.assertTrue(res["ok"], res)
        lost = sorted(self.lib.quarantine.rglob("*.flac"))[0]
        lost.unlink()

        _, res = self.lib.undo()

        self.assertFalse(res["ok"], f"DATA-1: undo claimed success with a file missing: {res}")
        self.assertEqual(res.get("missing"), 1, res)
        self.assertEqual(res.get("items_restored"), 2, res)
        self.assertIsNone(json.loads(self.lib.manifest().read_text())["undone_ts"],
                          "DATA-1: undone_ts set by a partial undo")
        self.assertEqual(len(self._item_ids()), 2, "DATA-1: a row was restored for a file that is gone")

    def test_row_is_kept_when_its_file_is_missing(self) -> None:
        """DATA-1: never delete the beets row of a track whose file is missing — report it."""
        gone_id, gone_path = self.tracks[0]
        gone_path.unlink()

        _, res = self.lib.run("--artist=A", "--apply")

        self.assertEqual(self._item_ids(), [gone_id], "DATA-1: row of a missing file was deleted")
        self.assertEqual(self.lib.sql("SELECT id FROM albums"), [(self.album_id,)],
                         "DATA-1: album row deleted while one of its rows remains")
        self.assertFalse(res["ok"], res)
        self.assertEqual(res.get("missing"), 1, res)


if __name__ == "__main__":
    unittest.main()
