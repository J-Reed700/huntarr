"""Unsaving an album, or dropping it from a playlist, unlinks that source.

The want kept its ``saved_albums`` or ``playlist`` link after the album left
Spotify, so the hunt went on downloading an album the user had removed. The
link goes after the next complete crawl; the want and any files stay, and
the album is hunted again only if another source still wants it.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data.library import library as lib_mod
from music_scout.data.state import MusicScoutState
from music_scout.services import spsync
from tests.support.configs import make_cfg
from tests.test_spotify_sync import _make_cfg

CFG = make_cfg()  # no artist blocklist

_PID = "pl1"


class SpotifyRemovalTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.st = MusicScoutState(Path(self._tmp.name) / "music_scout.db")
        self.st.spotify.upsert_playlist(_PID, "Mix", 1)
        self.st.spotify.set_playlist_flag(_PID, "hunt", True)

    def tearDown(self) -> None:
        self.st.close()
        self._tmp.cleanup()

    def _want(self, key: str, source: str, **kw) -> int:
        self.st.wants.upsert_want(key, "Artist", f"Album {key}", 2020, 10, source, **kw, cfg=CFG)
        wid = self.st.wants.want_id_by_key(key)
        assert wid is not None
        return wid

    def _hunted(self, wid: int) -> bool:
        return self.st.sources.hunted(wid)

    def _save(self, gen: int, *album_ids: str) -> None:
        for aid in album_ids:
            self.st.spotify.sp_upsert_saved_album(aid, "Artist", f"Album {aid}", 2020, 10, gen)
        self.st.spotify.sp_sweep_saved_albums(gen)
        self.st.sources.unlink_unsaved_albums()

    def _crawl(self, gen: int, *album_ids: str) -> None:
        self.st.spotify.sp_playlist_begin(_PID)
        for pos, aid in enumerate(album_ids):
            self.st.spotify.sp_upsert_track(f"t-{aid}", "Song", "Artist", f"Album {aid}", aid, 2020, 200)
            self.st.spotify.sp_link_track(_PID, f"t-{aid}", pos, gen)
        self.st.spotify.sp_playlist_done(_PID, gen, len(album_ids))
        self.st.sources.unlink_dropped_playlist_albums(_PID)

    def test_unsaved_album_is_no_longer_hunted(self) -> None:
        kept, gone = self._want("al1", "saved_albums"), self._want("al2", "saved_albums")
        self._save(1, "al1", "al2")
        self._save(2, "al1")
        self.assertTrue(self._hunted(kept))
        self.assertFalse(self._hunted(gone), "an unsaved album is still hunted")
        self.assertEqual(self.st.wants.get_want(gone).status, "wanted", "the want itself must stay")

    def test_album_dropped_from_a_playlist_is_no_longer_hunted(self) -> None:
        kept = self._want("al1", "playlist:Mix", source_ref=_PID)
        gone = self._want("al2", "playlist:Mix", source_ref=_PID)
        self._crawl(1, "al1", "al2")
        self._crawl(2, "al1")
        self.assertTrue(self._hunted(kept))
        self.assertFalse(self._hunted(gone), "an album dropped from the playlist is still hunted")

    def test_another_source_keeps_it_hunted(self) -> None:
        wid = self._want("al2", "saved_albums")
        self._want("al2", "request")
        self._save(1, "al2")
        self._save(2)
        self.assertTrue(self._hunted(wid))

    def test_saving_it_again_hunts_it_again(self) -> None:
        wid = self._want("al2", "saved_albums")
        self._save(1, "al2")
        self._save(2)
        self._want("al2", "saved_albums")
        self.assertTrue(self._hunted(wid))


class SyncUnlinksTest(unittest.TestCase):
    """The sync itself drops the link: run it twice, unsaving between."""

    def test_sync_after_an_unsave_stops_the_hunt(self) -> None:
        album = {
            "item": {
                "_uri": "spotify:album:alb1",
                "data": {
                    "name": "Dummy",
                    "artists": {"items": [{"profile": {"name": "Portishead"}}]},
                    "date": {"isoString": "1994-08-22"},
                },
            }
        }
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(Path(d))
            cfg.token_file.write_text(json.dumps({"sp_dc": "cookie"}), encoding="utf-8")
            for library in ([album], []):
                with mock.patch("music_scout.clients.spgql.SpotifyGQL") as gql_cls, mock.patch.object(
                    lib_mod, "get_cached_library", return_value=None
                ):
                    gql = gql_cls.return_value.__enter__.return_value
                    gql.pace = 0.8
                    gql.library_page.return_value = (library, len(library))
                    job = spsync.run_sync_job(cfg, scope="albums", ignore_cooldown=True)
                    self.assertEqual(job["status"], "done")
            with MusicScoutState(cfg.state_db) as st:
                wid = st.wants.want_id_by_key("alb1")
                self.assertIsNotNone(wid)
                self.assertFalse(st.sources.hunted(wid), "the sync left an unsaved album hunted")


if __name__ == "__main__":
    unittest.main()
