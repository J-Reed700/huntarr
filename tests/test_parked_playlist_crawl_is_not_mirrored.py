"""The Navidrome mirror reads only a playlist's last complete crawl.

A re-crawl parked halfway (budget spent) leaves new-generation links for
the pages it read and old-generation links for the rest. The mirror read
both, so Navidrome got a playlist that was neither the old one nor the new
one: removed tracks still there, positions interleaved.
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from music_scout.data.state import MusicScoutState
from music_scout.infra.db import reset_schema_cache
from music_scout.services.spsync import CachedSpotify

_PID = "pl1"


class ParkedCrawlTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.st = MusicScoutState(Path(self._tmp.name) / "music_scout.db")
        self.st.spotify.upsert_playlist(_PID, "Mix", 3)
        self._crawl(1, ["a", "b", "c"], finish=True)

    def tearDown(self) -> None:
        self.st.close()
        self._tmp.cleanup()

    def _crawl(self, gen: int, tracks: list[str], *, finish: bool) -> None:
        self.st.spotify.sp_playlist_begin(_PID)
        for pos, tid in enumerate(tracks):
            self.st.spotify.sp_upsert_track(tid, f"T{tid}", "Artist", "Album", "al1", 2020, 200)
            self.st.spotify.sp_link_track(_PID, tid, pos, gen)
        if finish:
            self.st.spotify.sp_playlist_done(_PID, gen, len(tracks))

    def _mirrored(self) -> dict[str, list[str]]:
        cached = CachedSpotify(self.st)
        return {p.id: [t.id for t in cached.playlist_tracks(p.id)] for p in cached.playlists()}

    def test_complete_crawl_is_mirrored(self) -> None:
        self.assertEqual(self._mirrored(), {_PID: ["a", "b", "c"]})

    def test_parked_recrawl_is_not_mirrored(self) -> None:
        # The playlist is now c, d, e: the first page (c, d) was read, then parked.
        self._crawl(2, ["c", "d"], finish=False)
        self.assertEqual(self._mirrored(), {}, "a half-crawled playlist was offered to the mirror")

    def test_finished_recrawl_is_mirrored(self) -> None:
        self._crawl(2, ["c", "d", "e"], finish=True)
        self.assertEqual(self._mirrored(), {_PID: ["c", "d", "e"]})

    def test_upgrade_keeps_a_synced_playlist_mirrored(self) -> None:
        """A DB from before ``tracks_gen``: its complete crawls stay mirrorable."""
        path = Path(self._tmp.name) / "music_scout.db"
        self.st.close()
        conn = sqlite3.connect(path)
        conn.execute("ALTER TABLE playlists DROP COLUMN tracks_gen")
        conn.commit()
        conn.close()
        reset_schema_cache()
        self.st = MusicScoutState(path)
        self.assertEqual(self._mirrored(), {_PID: ["a", "b", "c"]})


if __name__ == "__main__":
    unittest.main()
