"""The leftovers sweep after a removal stays inside the music root. A beets
item can live outside it (an in-place import from a downloads folder); its
folder may hold anything, so the sweep must not quarantine what is left there."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.library_fixture import BeetsLibrary


class SweepStaysInMusicRootTest(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.lib = BeetsLibrary(Path(self._td.name))
        kept = self.lib.add_album("B", "Kept")  # so the music root is not empty
        self.lib.add_item(kept, "B", "Kept", "01")

    def test_folder_outside_the_music_root_is_not_swept(self) -> None:
        outside = Path(self._td.name) / "downloads" / "incoming"
        outside.mkdir(parents=True)
        album = self.lib.add_album("A", "Alb")
        self.lib.add_item(album, "A", "Alb", "01", path=outside / "01.flac")
        unrelated = outside / "notes.txt"
        unrelated.write_text("not beets'", encoding="utf-8")

        self.lib.run("--artist=A", "--apply")

        self.assertFalse((outside / "01.flac").exists(), "the removed track should be quarantined")
        self.assertTrue(unrelated.is_file(), "the sweep quarantined a file outside the music root")


if __name__ == "__main__":
    unittest.main()
