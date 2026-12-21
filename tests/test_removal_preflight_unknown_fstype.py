"""A removal that requires a filesystem type refuses when it cannot read
the type, instead of running as if the check had passed."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data.removal import library_remove
from tests.library_fixture import BeetsLibrary


class PreflightUnknownFstypeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.lib = BeetsLibrary(Path(self._td.name))
        album = self.lib.add_album("A", "Alb")
        self.lib.add_item(album, "A", "Alb", "01")

    def _preflight(self, fstype: str) -> dict:
        with mock.patch.object(library_remove, "_mount_fstype", return_value=fstype):
            return library_remove._preflight(self.lib.db, self.lib.music, self.lib.quarantine, "ext4")

    def test_unreadable_fstype_refuses(self) -> None:
        res = self._preflight("")
        self.assertFalse(res[library_remove.Result.OK])
        self.assertIn("ext4", res[library_remove.Result.ERROR])

    def test_matching_fstype_passes(self) -> None:
        self.assertTrue(self._preflight("ext4")[library_remove.Result.OK])

    def test_other_fstype_refuses(self) -> None:
        self.assertFalse(self._preflight("fuse.mergerfs")[library_remove.Result.OK])


if __name__ == "__main__":
    unittest.main()
