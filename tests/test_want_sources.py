"""A want is linked to every source that wants it, by stable id, and one album is one want."""
from __future__ import annotations

import dataclasses
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from huntarr import config, hunting, spsync
from huntarr.db import reset_schema_cache
from huntarr.slskd_client import SlskdClient
from huntarr.state import HuntarrState
from huntarr.web import common
from huntarr.web.context import Ctx
from huntarr.web.routes import spotify as spotify_routes


def _cfg(state_dir: Path) -> config.HuntarrConfig:
    with mock.patch.dict(os.environ, {"HUNTARR_STATE_DIR": str(state_dir)}):
        config.clear_config_cache()
        cfg = config.HuntarrConfig.from_env()
    return dataclasses.replace(
        cfg,
        state_db=state_dir / "huntarr.db",
        want_sources=("saved_albums", "playlists"),
        min_candidate_ratio=0.8,
        max_candidate_ratio=2.5,
        prefer_lossless=True,
        min_bitrate=192,
        ytmusic_fallback=False,
    )


class WantSourcesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = _cfg(Path(self._tmp.name))
        self.st = HuntarrState(self.cfg.state_db)
        patches = (
            mock.patch("huntarr.library.get_cached_library", return_value=None),
            mock.patch.object(common, "spawn_pass"),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        config.clear_config_cache()
        self._tmp.cleanup()

    def _playlist(self, pid: str, name: str, album_ids: list[str], *, hunt: bool) -> None:
        """A synced Spotify playlist; hunted playlists queue their albums as sync does."""
        self.st.upsert_playlist(pid, name, len(album_ids))
        self.st.set_playlist_flag(pid, "hunt", hunt)
        for pos, album_id in enumerate(album_ids):
            tid = f"{pid}:{album_id}"
            self.st._conn.execute(
                "INSERT INTO sp_tracks (track_id, title, artist, album, album_id, year, album_total)"
                " VALUES (?,?,?,?,?,?,?)",
                (tid, "Song", f"Artist {album_id}", f"Album {album_id}", album_id, 2024, 10),
            )
            self.st._conn.execute(
                "INSERT INTO sp_playlist_tracks (playlist_id, track_id, pos) VALUES (?,?,?)",
                (pid, tid, pos),
            )
        self.st._conn.commit()
        if hunt:
            spsync.ingest_playlist_wants(self.cfg, self.st, pid, name)

    def _toggle_hunt(self, pid: str, value: bool) -> None:
        body = {"id": pid, "field": "hunt", "value": value}
        spotify_routes.playlist_toggle(Ctx(mock.Mock(), self.cfg, "POST", "/api/playlist_toggle", {}, body))

    def _status(self, key: str) -> str:
        return self.st.want_by_key(key).status

    def test_album_on_two_hunted_playlists_survives_one_hunt_off(self) -> None:
        """ACQ-3(a): turning hunt off on one playlist must not park an album another hunted
        playlist still wants."""
        self._playlist("pl-road", "Road Trip", ["alb-x"], hunt=True)
        self._playlist("pl-gym", "Gym", ["alb-x"], hunt=True)
        self._toggle_hunt("pl-road", False)
        self.assertEqual(self._status("alb-x"), "wanted", "ACQ-3(a): parked although 'Gym' still hunts it")

    def test_hunt_on_for_second_playlist_resurrects_parked_album(self) -> None:
        """ACQ-3(a): an album parked by one playlist comes back when another playlist that
        holds it starts hunting."""
        self._playlist("pl-road", "Road Trip", ["alb-x"], hunt=True)
        self._playlist("pl-gym", "Gym", ["alb-x"], hunt=False)
        self._toggle_hunt("pl-road", False)
        self.assertEqual(self._status("alb-x"), "skipped")
        self._toggle_hunt("pl-gym", True)
        self.assertEqual(self._status("alb-x"), "wanted", "ACQ-3(a): hunt ON for 'Gym' resurrected nothing")

    def test_same_named_playlists_toggle_independently(self) -> None:
        """ACQ-3(c): two playlists named 'Favorites' are two sources."""
        self._playlist("pl-fav-1", "Favorites", ["alb-p"], hunt=True)
        self._playlist("pl-fav-2", "Favorites", ["alb-q"], hunt=True)
        self._toggle_hunt("pl-fav-1", False)
        self.assertEqual(self._status("alb-p"), "skipped")
        self.assertEqual(self._status("alb-q"), "wanted", "ACQ-3(c): the other 'Favorites' was parked too")

    def test_renamed_playlist_keeps_its_wants(self) -> None:
        """ACQ-3(c): a renamed playlist still controls the wants it created (linked by id)."""
        self._playlist("pl-1", "Old Name", ["alb-r"], hunt=True)
        self.st.upsert_playlist("pl-1", "New Name", 1)
        self._toggle_hunt("pl-1", False)
        self.assertEqual(self._status("alb-r"), "skipped", "ACQ-3(c): rename orphaned the playlist's wants")
        self._toggle_hunt("pl-1", True)
        self.assertEqual(self._status("alb-r"), "wanted", "ACQ-3(c): hunt ON after rename resurrected nothing")

    def test_forgotten_playlist_parks_only_its_own_wants(self) -> None:
        """ACQ-3: forgetting a playlist parks the albums no other active source wants."""
        self._playlist("pl-a", "Mix", ["alb-1", "alb-2"], hunt=True)
        self._playlist("pl-b", "Mix", ["alb-2"], hunt=True)
        body = {"id": "pl-a"}
        spotify_routes.playlist_forget(
            Ctx(mock.Mock(), self.cfg, "POST", "/api/spotify/playlist_forget", {}, body)
        )
        self.assertEqual(self._status("alb-1"), "skipped")
        self.assertEqual(self._status("alb-2"), "wanted", "ACQ-3: forget parked an album 'pl-b' still wants")

    def test_one_album_under_two_keys_is_hunted_once(self) -> None:
        """ACQ-3(b): a saved Spotify album and the same followed-artist release are one want."""
        self.st.upsert_want("sp_album_2", "Artist Z", "New Record", 2026, 12, "saved_albums")
        self.st.upsert_want("release:rg:rg-z", "Artist Z", "New Record", 2026, 12, "release:Artist Z")
        due = [w for w in self.st.eligible_for_hunt(50) if w.album == "New Record"]
        self.assertEqual(len(due), 1, f"ACQ-3(b): the same album is due {len(due)} times")
        self.assertTrue(self.st.has_want("release:rg:rg-z"), "ACQ-3(b): the second key is unknown")

    def test_hunter_grabs_an_album_once_per_pass(self) -> None:
        """ACQ-3(b): two open wants for one album (legacy duplicates) are grabbed once."""
        self.st.upsert_want("sp_album_2", "U2", "War", 1983, 2, "saved_albums")
        self.st._conn.execute("UPDATE wants SET status='skipped' WHERE spotify_album_id='sp_album_2'")
        self.st._conn.commit()
        self.st.upsert_want("release:rg:rg-war", "U2", "War", 1983, 2, "release:U2")
        self.st._conn.execute("UPDATE wants SET status='wanted' WHERE spotify_album_id='sp_album_2'")
        self.st._conn.commit()
        slskd = mock.MagicMock(spec=SlskdClient)
        slskd.search.return_value = [
            {
                "username": "p1",
                "hasFreeUploadSlot": True,
                "files": [
                    {"filename": "U2/War/01.flac", "size": 10_000_000},
                    {"filename": "U2/War/02.flac", "size": 10_000_000},
                ],
            }
        ]
        hunting.hunt(self.cfg, self.st, slskd, None, True, 2, time.time() + 60)
        self.assertEqual(slskd.enqueue.call_count, 1, "ACQ-3(b): one album grabbed twice in a pass")


if __name__ == "__main__":
    unittest.main()
