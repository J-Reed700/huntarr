"""A possessive version ("Speak Now (Taylor's Version)") is a re-recording,
another album, not an edition of the original. The album name rule stripped
it like "(Deluxe Version)", so owning the 2014 "1989" (19 of the re-recording's
21 tracks) made "1989 (Taylor's Version)" look owned, and it was never
downloaded."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from music_scout.core import domain
from music_scout.data.library.library import BeetsLibrary
from tests.beets_library import create_beets_db


class RerecordedVersionTest(unittest.TestCase):
    def test_norm_album_keeps_a_possessive_version(self) -> None:
        self.assertNotEqual(domain.norm_album("Speak Now (Taylor's Version)"), domain.norm_album("Speak Now"))
        self.assertNotEqual(domain.norm_album("Red (Taylor\u2019s Version)"), domain.norm_album("Red"))
        self.assertEqual(
            domain.norm_album("Speak Now (Taylor's Version) [Deluxe Edition]"),
            domain.norm_album("Speak Now (Taylor's Version)"),
        )

    def test_norm_album_still_strips_editions(self) -> None:
        for title in ("1989 (Deluxe Version)", "1989 (Deluxe Edition)", "1989 [Remastered]", "1989 - Deluxe Version"):
            with self.subTest(title=title):
                self.assertEqual(domain.norm_album(title), "1989")
        self.assertEqual(domain.norm_album("Alb (Live Version)"), "alb live version")

    def test_owning_the_original_does_not_own_the_rerecording(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "library.db"
            create_beets_db(db, Path(td) / "music")
            with sqlite3.connect(db) as conn:
                conn.execute(
                    "INSERT INTO albums (id, albumartist, album, mb_releasegroupid)"
                    " VALUES (2, 'Taylor Swift', '1989', 'original-rgid')"
                )
                conn.executemany(
                    "INSERT INTO items (album_id, albumartist, album, track, tracktotal, disc, disctotal, format)"
                    " VALUES (2, 'Taylor Swift', '1989', ?, 19, 1, 1, 'FLAC')",
                    [(n,) for n in range(1, 20)],
                )
            with BeetsLibrary(db) as lib:
                tv = lib.lookup_owned("Taylor Swift", "1989 (Taylor's Version)", rgid="tv-rgid", expected_tracks=21)
                original = lib.lookup_owned("Taylor Swift", "1989 (Deluxe)", expected_tracks=19)
        self.assertFalse(tv.owned)
        self.assertTrue(original.owned)

if __name__ == "__main__":
    unittest.main()
