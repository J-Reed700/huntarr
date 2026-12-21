"""DATA-3: when two removed files map to one quarantine path, the run records
where each actually went, and undo never renames a file it puts back."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from music_scout.data.removal import runs as removal_runs
from tests.library_fixture import BeetsLibrary


class CollisionDestinationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        root = Path(self._td.name)
        self.lib = BeetsLibrary(root)
        (self.lib.music / "keep").write_text("k")
        # Outside the music root, so both fall back to the same last-3-parts
        # quarantine path: A/Alb/01.flac.
        self.paths = [root / "x" / "A" / "Alb" / "01.flac", root / "y" / "A" / "Alb" / "01.flac"]
        for n, p in enumerate(self.paths, 1):
            self.lib.add_item(None, "A", "Alb", "t", path=p, data=f"copy{n}".encode())
        _, res = self.lib.run("--artist=A", "--apply")
        self.assertTrue(res["ok"], res)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_run_records_where_each_file_actually_went(self) -> None:
        """DATA-3: each item's recorded destination holds that item's file."""
        cfg = self.lib.cfg()
        detail = removal_runs.removal(cfg, self.lib.manifest().parent.name)
        dsts = {e["src"]: e["dst"] for e in detail["items"]}
        self.assertEqual(len(set(dsts.values())), 2, f"DATA-3: two files recorded at one destination: {dsts}")
        for n, src in enumerate(self.paths, 1):
            self.assertEqual(Path(dsts[str(src)]).read_text(), f"copy{n}",
                             "DATA-3: recorded destination holds another item's file")

    def test_undo_refuses_to_restore_over_a_file_that_came_back(self) -> None:
        """DATA-3: src exists again (re-downloaded) → that item is refused and
        reported; nothing is renamed and the other item gets its own file back."""
        first, second = self.paths
        first.parent.mkdir(parents=True, exist_ok=True)
        first.write_text("NEW-DOWNLOAD")

        _, res = self.lib.undo()

        self.assertEqual(first.read_text(), "NEW-DOWNLOAD")
        self.assertEqual(sorted(p.name for p in first.parent.iterdir()), ["01.flac"],
                         "DATA-3: undo renamed a restored file next to the re-downloaded one")
        self.assertTrue(second.is_file(), "DATA-3: the other item was not restored")
        self.assertEqual(second.read_text(), "copy2", "DATA-3: undo restored the wrong file")
        self.assertIn("copy1", [p.read_text() for p in self.lib.quarantine.rglob("*.flac")],
                      "DATA-3: the refused item's quarantined copy is gone")
        self.assertFalse(res["ok"], res)
        self.assertEqual(res.get("conflicts"), 1, res)


if __name__ == "__main__":
    unittest.main()
