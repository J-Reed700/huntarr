"""DATA-4: the leftovers sweep after a removal never quarantines a file beets
still tracks, and the helper agrees with Music Scout on what audio is."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from music_scout.core import domain
from music_scout.data.removal import library_remove
from tests.library_fixture import BeetsLibrary


class ExtrasSweepTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_helper_audio_extensions_equal_domain(self) -> None:
        """DATA-4: the standalone helper keeps its own copy of the audio set; it must match."""
        self.assertEqual(frozenset(library_remove.AUDIO_EXTS), frozenset(domain.AUDIO_EXTENSIONS),
                         "DATA-4: helper AUDIO_EXTS drifted from domain.AUDIO_EXTENSIONS")

    def test_sweep_skips_a_directory_that_still_holds_a_tracked_file(self) -> None:
        """DATA-4: a live .m4b (outside the audio set) shares a directory with
        the removed tracks; the sweep must leave that directory alone."""
        lib = self.lib
        gone = lib.add_album("A", "Mixed")
        lib.add_item(gone, "A", "Mixed", "01")
        shared = lib.music / "A" / "Mixed"
        book = lib.add_album("B", "Book")
        _, live = lib.add_item(book, "B", "Book", "chapter", path=shared / "chapter.m4b")
        cover = shared / "cover.jpg"
        cover.write_bytes(b"jpg")

        lib.run("--artist=A", "--apply")

        self.assertTrue(live.is_file(), "DATA-4: extras sweep quarantined a track beets still tracks")
        self.assertTrue(cover.is_file(), "DATA-4: extras sweep ran in a directory beets still uses")


if __name__ == "__main__":
    unittest.main()
