"""DATA-10: recording that Music Scout owns a Navidrome playlist is an atomic
read-modify-write of the ``nd_playlists`` map, so the pass mirror and
playlists created from the web UI never drop each other's entries."""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from music_scout.clients.spotify import SpAlbum, SpPlaylist, SpTrack
from music_scout.core.config import MusicScoutConfig
from music_scout.data.state import MusicScoutState
from music_scout.services import pipeline, playlist_sync


def _owned(cfg: MusicScoutConfig) -> dict[str, str]:
    with MusicScoutState(cfg.state_db) as st:
        return json.loads(st.events.get_meta("nd_playlists", "{}"))


class NavidromeOwnershipRaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        env = {"MUSIC_SCOUT_STATE_DIR": self._td.name, "NAVIDROME_USER": "nd", "NAVIDROME_PASS": "pw"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.cfg = MusicScoutConfig.from_env()

    def test_mirror_keeps_a_playlist_created_from_the_web_mid_pass(self) -> None:
        """DATA-10: the mirror's stale ownership snapshot must not erase a
        playlist the web UI recorded while the pass was running."""
        spotify = mock.MagicMock()
        spotify.playlists.return_value = [SpPlaylist("p1", "Road Trip", 1)]
        spotify.playlist_tracks.return_value = [
            SpTrack("t1", "One", "Art", 180, SpAlbum("a1", "Art", "Alb", 2020, 1))
        ]
        sub = mock.MagicMock()
        sub.__enter__.return_value = sub
        sub.playlists_multi.return_value = {}
        sub.search_songs.return_value = [{"id": "nd-1", "title": "One", "artist": "Art", "duration": 180}]

        def create_or_replace(name: str, _ids: list[str], _existing: str | None) -> str:
            # The web UI records its own playlist while the mirror is mid-write.
            with MusicScoutState(self.cfg.state_db) as web:
                web.events.set_meta("nd_playlists", json.dumps({**json.loads(web.events.get_meta("nd_playlists", "{}")), "Web Mix": "nd-web"}))
            return "nd-road"

        sub.create_or_replace.side_effect = create_or_replace
        with MusicScoutState(self.cfg.state_db) as st, \
             mock.patch("music_scout.services.playlist_sync.SubsonicClient", return_value=sub):
            st.spotify.upsert_playlist("p1", "Road Trip", 1)
            st.spotify.set_playlist_flag("p1", "mirror", True)
            pipeline.mirror(self.cfg, spotify, st, True, time.time() + 60)
        self.assertEqual(
            _owned(self.cfg),
            {"Web Mix": "nd-web", "Road Trip": "nd-road"},
            "DATA-10: the mirror overwrote the ownership map with a stale copy",
        )

    def test_concurrent_web_creates_keep_both_playlists(self) -> None:
        """DATA-10: two playlists created at the same time are both recorded."""
        def client(*_a: object, **_k: object) -> mock.MagicMock:
            sub = mock.MagicMock()
            sub.__enter__.return_value = sub
            sub.playlists_multi.return_value = {}
            sub.create_or_replace.side_effect = lambda name, _ids, _existing: f"nd-{name}"
            return sub

        # Both writers reach the save before either commits (bounded wait, so a
        # correctly serialized save just proceeds after the timeout).
        barrier = threading.Barrier(2, timeout=0.2)
        real_save = playlist_sync._save_owned_playlists

        def save_after_rendezvous(state: MusicScoutState, owned: dict[str, str]) -> None:
            with contextlib.suppress(threading.BrokenBarrierError):
                barrier.wait()
            real_save(state, owned)

        results: list[dict] = []

        def create(name: str) -> None:
            results.append(playlist_sync.create_navidrome_playlist(self.cfg, name, song_ids=["s1"]))

        with mock.patch("music_scout.services.playlist_sync.SubsonicClient", side_effect=client), \
             mock.patch("music_scout.services.playlist_sync._save_owned_playlists", side_effect=save_after_rendezvous):
            threads = [threading.Thread(target=create, args=(n,)) for n in ("Alpha", "Beta")]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
        self.assertEqual([r["ok"] for r in results], [True, True])
        self.assertEqual(
            _owned(self.cfg),
            {"Alpha": "nd-Alpha", "Beta": "nd-Beta"},
            "DATA-10: a concurrent playlist create lost the other's ownership entry",
        )

    def test_ownership_is_serialized_by_the_database_not_a_side_file(self) -> None:
        """D-18: the read-modify-write runs in one ``BEGIN IMMEDIATE``
        transaction, so no ``nd_playlists.lock`` file is left in the state dir."""
        sub = mock.MagicMock()
        sub.__enter__.return_value = sub
        sub.playlists_multi.return_value = {}
        sub.create_or_replace.return_value = "nd-solo"
        with mock.patch("music_scout.services.playlist_sync.SubsonicClient", return_value=sub):
            result = playlist_sync.create_navidrome_playlist(self.cfg, "Solo", song_ids=["s1"])
        self.assertTrue(result["ok"])
        self.assertEqual(_owned(self.cfg), {"Solo": "nd-solo"})
        self.assertFalse(
            (self.cfg.state_dir / "nd_playlists.lock").exists(),
            "D-18: playlist ownership still takes the nd_playlists.lock side file",
        )


if __name__ == "__main__":
    unittest.main()
