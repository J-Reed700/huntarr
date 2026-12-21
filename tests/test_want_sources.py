"""A want is linked to every source that wants it, by stable id, and one album is one want."""
from __future__ import annotations

import dataclasses
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients import mb
from music_scout.clients.slskd_client import SlskdClient
from music_scout.core import config, domain
from music_scout.data.audit import RefusalTally
from music_scout.data.state import MusicScoutState
from music_scout.infra.db import reset_schema_cache
from music_scout.infra.throttle import Throttle
from music_scout.services import hunting, pipeline, reconcile, spsync
from music_scout.web import common
from music_scout.web.context import Ctx
from music_scout.web.routes import spotify as spotify_routes
from music_scout.web.routes import wants as wants_routes


def _cfg(state_dir: Path) -> config.MusicScoutConfig:
    with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": str(state_dir)}):
        config.clear_config_cache()
        cfg = config.MusicScoutConfig.from_env()
    return dataclasses.replace(
        cfg,
        state_db=state_dir / "music_scout.db",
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
        self.st = MusicScoutState(self.cfg.state_db)
        patches = (
            mock.patch("music_scout.data.library.library.get_cached_library", return_value=None),
            mock.patch.object(common, "request_pass"),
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
        self.st.spotify.upsert_playlist(pid, name, len(album_ids))
        self.st.spotify.set_playlist_flag(pid, "hunt", hunt)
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
        spotify_routes.playlist_toggle(Ctx(mock.Mock(), self.cfg, "POST", "/api/playlist_toggle", {}, body, throttle=Throttle(), refusals=RefusalTally()))

    def _status(self, key: str) -> str:
        return self.st.wants.want_by_key(key).status

    def _hunted(self, key: str) -> bool:
        """Whether the hunter would search for the album now, backoff aside."""
        wid = self.st.wants.want_id_by_key(key)
        self.st._conn.execute("UPDATE wants SET next_attempt_ts=0 WHERE id=?", (wid,))
        self.st._conn.commit()
        return wid in {w.id for w in self.st.hunt_queue.eligible_for_hunt(1000)}

    def test_album_on_two_hunted_playlists_survives_one_hunt_off(self) -> None:
        """ACQ-3(a): turning hunt off on one playlist must not park an album another hunted
        playlist still wants."""
        self._playlist("pl-road", "Road Trip", ["alb-x"], hunt=True)
        self._playlist("pl-gym", "Gym", ["alb-x"], hunt=True)
        self._toggle_hunt("pl-road", False)
        self.assertTrue(self._hunted("alb-x"), "ACQ-3(a): parked although 'Gym' still hunts it")

    def test_hunt_on_for_second_playlist_resurrects_parked_album(self) -> None:
        """ACQ-3(a): an album parked by one playlist comes back when another playlist that
        holds it starts hunting."""
        self._playlist("pl-road", "Road Trip", ["alb-x"], hunt=True)
        self._playlist("pl-gym", "Gym", ["alb-x"], hunt=False)
        self._toggle_hunt("pl-road", False)
        self.assertFalse(self._hunted("alb-x"))
        self._toggle_hunt("pl-gym", True)
        self.assertTrue(self._hunted("alb-x"), "ACQ-3(a): hunt ON for 'Gym' resurrected nothing")

    def test_same_named_playlists_toggle_independently(self) -> None:
        """ACQ-3(c): two playlists named 'Favorites' are two sources."""
        self._playlist("pl-fav-1", "Favorites", ["alb-p"], hunt=True)
        self._playlist("pl-fav-2", "Favorites", ["alb-q"], hunt=True)
        self._toggle_hunt("pl-fav-1", False)
        self.assertFalse(self._hunted("alb-p"))
        self.assertTrue(self._hunted("alb-q"), "ACQ-3(c): the other 'Favorites' was parked too")

    def test_renamed_playlist_keeps_its_wants(self) -> None:
        """ACQ-3(c): a renamed playlist still controls the wants it created (linked by id)."""
        self._playlist("pl-1", "Old Name", ["alb-r"], hunt=True)
        self.st.spotify.upsert_playlist("pl-1", "New Name", 1)
        self._toggle_hunt("pl-1", False)
        self.assertFalse(self._hunted("alb-r"), "ACQ-3(c): rename orphaned the playlist's wants")
        self._toggle_hunt("pl-1", True)
        self.assertTrue(self._hunted("alb-r"), "ACQ-3(c): hunt ON after rename resurrected nothing")

    def test_renamed_playlist_relabels_its_wants(self) -> None:
        """ACQ-3 (R2-3): a want's source label follows its playlist's new name."""
        self._playlist("pl-1", "Old Name", ["alb-r"], hunt=True)
        self.st.spotify.upsert_playlist("pl-1", "New Name", 1)
        spsync.ingest_playlist_wants(self.cfg, self.st, "pl-1", "New Name")
        row = self.st.want_queries.want_row(self.st.wants.want_id_by_key("alb-r"))
        self.assertEqual(row["source"], "playlist:New Name", "R2-3: the label kept the old playlist name")

    def test_a_request_is_hunted_before_a_program_want(self) -> None:
        """ACQ-3 (R2-3): the hunt order ranks a want by its most urgent source: a request
        before a gap-fill queued earlier at the same priority."""
        self.st.wants.upsert_want("gapfill:beets:1", "G", "G1", 2000, 10, "gapfill", cfg=self.cfg)
        self.st.wants.upsert_want("request:r1", "R", "R1", 2000, 10, "request", cfg=self.cfg)
        for key in ("gapfill:beets:1", "request:r1"):
            self.st.wants.set_priority(key, 0)
        due = [w.spotify_album_id for w in self.st.hunt_queue.eligible_for_hunt(1)]
        self.assertEqual(due, ["request:r1"], "R2-3: a gap-fill was hunted before a request")

    def test_forgotten_playlist_parks_only_its_own_wants(self) -> None:
        """ACQ-3: forgetting a playlist parks the albums no other active source wants."""
        self._playlist("pl-a", "Mix", ["alb-1", "alb-2"], hunt=True)
        self._playlist("pl-b", "Mix", ["alb-2"], hunt=True)
        body = {"id": "pl-a"}
        spotify_routes.playlist_forget(
            Ctx(mock.Mock(), self.cfg, "POST", "/api/spotify/playlist_forget", {}, body, throttle=Throttle(), refusals=RefusalTally())
        )
        self.assertFalse(self._hunted("alb-1"))
        self.assertTrue(self._hunted("alb-2"), "ACQ-3: forget parked an album 'pl-b' still wants")

    def test_one_album_under_two_keys_is_hunted_once(self) -> None:
        """ACQ-3(b): a saved Spotify album and the same followed-artist release are one want."""
        self.st.wants.upsert_want("sp_album_2", "Artist Z", "New Record", 2026, 12, "saved_albums", cfg=self.cfg)
        self.st.wants.upsert_want("release:rg:rg-z", "Artist Z", "New Record", 2026, 12, "release:Artist Z", cfg=self.cfg)
        due = [w for w in self.st.hunt_queue.eligible_for_hunt(50) if w.album == "New Record"]
        self.assertEqual(len(due), 1, f"ACQ-3(b): the same album is due {len(due)} times")
        self.assertTrue(self.st.wants.has_want("release:rg:rg-z"), "ACQ-3(b): the second key is unknown")

    def test_hunt_on_again_keeps_a_user_drop(self) -> None:
        """ACQ-3: hunt ON returns what hunt OFF parked, not an album the user dropped."""
        self._playlist("pl-road", "Road Trip", ["alb-x", "alb-y"], hunt=True)
        drop = {"id": self.st.wants.want_id_by_key("alb-y")}
        wants_routes.drop(Ctx(mock.Mock(), self.cfg, "POST", "/api/drop", {}, drop, throttle=Throttle(), refusals=RefusalTally()))
        self._toggle_hunt("pl-road", False)
        self._toggle_hunt("pl-road", True)
        self.assertTrue(self._hunted("alb-x"))
        self.assertEqual(self._status("alb-y"), "skipped", "ACQ-3: hunt ON resurrected a user drop")

    def test_an_active_source_unparks_a_parked_album(self) -> None:
        """ACQ-3: a want is active while any linked source is, so a parked album comes back
        when an active source (saved albums) asks for it; a dropped one stays dropped."""
        self._playlist("pl-road", "Road Trip", ["alb-x", "alb-y"], hunt=True)
        drop = {"id": self.st.wants.want_id_by_key("alb-y")}
        wants_routes.drop(Ctx(mock.Mock(), self.cfg, "POST", "/api/drop", {}, drop, throttle=Throttle(), refusals=RefusalTally()))
        self._toggle_hunt("pl-road", False)
        self.st.wants.upsert_want("alb-x", "Artist alb-x", "Album alb-x", 2024, 10, "saved_albums", cfg=self.cfg)
        self.st.wants.upsert_want("alb-y", "Artist alb-y", "Album alb-y", 2024, 10, "saved_albums", cfg=self.cfg)
        self.assertTrue(self._hunted("alb-x"), "ACQ-3: saved album left parked")
        self.assertEqual(self._status("alb-y"), "skipped", "ACQ-3: a new source resurrected a user drop")

    def test_same_title_albums_from_different_years_stay_apart(self) -> None:
        """ACQ-3: identity by names must not merge an artist's distinct same-titled albums."""
        self.assertTrue(self.st.wants.upsert_want("sp-blue", "Weezer", "Weezer", 1994, 10, "saved_albums", cfg=self.cfg))
        self.assertTrue(
            self.st.wants.upsert_want("sp-green", "Weezer", "Weezer", 2001, 10, "saved_albums", cfg=self.cfg),
            "ACQ-3: the 2001 album was merged into the 1994 one",
        )
        self.assertTrue(
            self.st.wants.upsert_want("release:rg:rg-white", "Weezer", "Weezer", 2016, 10, "release:Weezer", cfg=self.cfg),
            "ACQ-3: the 2016 release was merged into an older namesake",
        )

    def test_removal_finds_a_want_by_its_alias(self) -> None:
        """ACQ-3: library removal parks the want for an album it knows by a second key."""
        self.st.wants.upsert_want("sp_album_2", "Artist Z", "New Record", 2026, 12, "saved_albums", cfg=self.cfg)
        self.st.wants.upsert_want("release:rg:rg-z", "Artist Z", "New Record", 2026, 12, "release:Artist Z", cfg=self.cfg)
        keys = ["release:rg:rg-z"]
        self.assertEqual(self.st.want_queries.open_wants_count_for_keys(keys), 1, "ACQ-3: removal plan misses an aliased want")
        self.assertEqual(len(self.st.want_queries.wants_for_artists_and_keys([], keys)), 1, "ACQ-3: removal plan misses an aliased want")
        self.assertEqual(self.st.want_status.park_wants([], keys, "parked by removal job 1"), 1, "ACQ-3: removal left an aliased want hunting")
        self.assertEqual(self._status("sp_album_2"), "skipped")

    def test_reconcile_matches_a_merged_album_by_release_group(self) -> None:
        """ACQ-3: a want that gained a release-group key is checked against the library by it."""
        self.st.wants.upsert_want("sp_album_2", "Artist Z", "New Record", 2026, 12, "saved_albums", cfg=self.cfg)
        self.st.wants.upsert_want("release:rg:rg-z", "Artist Z", "New Record", 2026, 12, "release:Artist Z", cfg=self.cfg)
        lib = mock.MagicMock()
        lib.lookup_owned.return_value.owned = False
        reconcile.reconcile(self.cfg, self.st, lib, None, now=time.time())
        self.assertEqual(lib.lookup_owned.call_args.kwargs["rgid"], "rg-z", "ACQ-3: merged want lost its release group")

    def _release_fresh_today(self) -> None:
        """Band, followed a month ago, releases "Fresh" today; the artist watch sees it."""
        self.cfg = dataclasses.replace(self.cfg, drop_window_hours=48)
        self.st.artists.follow_artist("mbid-band", "Band")
        self.st._conn.execute("UPDATE artists SET followed_ts=?", (int(time.time()) - 30 * 86400,))
        self.st._conn.commit()
        today = time.strftime("%Y-%m-%d")
        rgs = [{"rgid": "rg-fresh", "album": "Fresh", "year": 2026, "date": today, "type": "Album", "secondary": []}]
        with mock.patch.object(mb, "artist_release_groups", return_value=rgs), \
             mock.patch.object(mb, "rg_track_count", return_value=10):
            pipeline.watch_artists(self.cfg, self.st, None, time.time() + 60)

    def test_fresh_release_of_a_wanted_album_opens_its_drop_window(self) -> None:
        """ACQ-3/ACQ-4: a new release merged into an open want still gets its drop window."""
        self.st.wants.upsert_want("sp-fresh", "Band", "Fresh", 2026, 10, "saved_albums", cfg=self.cfg)
        self._release_fresh_today()
        w = self.st.wants.want_by_key("release:rg:rg-fresh")
        self.assertEqual(w.spotify_album_id, "sp-fresh")
        self.assertTrue(w.in_drop_window(time.time()), "ACQ-3: merged new release has no drop window")

    def test_fresh_release_of_an_exhausted_album_is_hunted(self) -> None:
        """ACQ-3/ACQ-4: a new release merged into an exhausted want is hunted in its window."""
        self.st.wants.upsert_want("sp-fresh", "Band", "Fresh", 2026, 10, "saved_albums", cfg=self.cfg)
        self.st._conn.execute("UPDATE wants SET status='exhausted', search_misses=9")
        self.st._conn.commit()
        self._release_fresh_today()
        due = [w.spotify_album_id for w in self.st.hunt_queue.eligible_for_hunt(50)]
        self.assertIn("sp-fresh", due, "ACQ-3: the fresh release of an exhausted album is not hunted")

    def test_blocking_an_artist_holds_its_parked_album(self) -> None:
        """ACQ-3: an album parked by hunt OFF whose artist is then blocked stays out when
        hunt is turned back on."""
        self._playlist("pl-road", "Road Trip", ["alb-x"], hunt=True)
        self._toggle_hunt("pl-road", False)
        blocked = self.st.want_status.drop_wants_for_blocked({domain.blocklist_norm("Artist alb-x")})
        self.assertEqual(blocked, 1, "ACQ-3: the blocklist passed over a parked album")
        self._toggle_hunt("pl-road", True)
        self.assertEqual(self._status("alb-x"), "skipped", "ACQ-3: hunt ON resurrected a blocked artist")

    def test_removal_holds_a_parked_album(self) -> None:
        """ACQ-3: a removal job parks an album hunt OFF parked, so hunt ON does not hunt it
        again; a failed removal hands it back to its source."""
        self._playlist("pl-road", "Road Trip", ["alb-x", "alb-y"], hunt=True)
        self._toggle_hunt("pl-road", False)
        self.assertEqual(self.st.want_status.park_wants([], ["alb-x"], "parked by removal job 1"), 1,
                         "ACQ-3: removal passed over a parked album")
        self.assertEqual(self.st.want_status.park_wants([], ["alb-y"], "parked by removal job 2"), 1)
        self.assertEqual(self.st.want_status.restore_parked("parked by removal job 2"), 1)
        self._toggle_hunt("pl-road", True)
        self.assertEqual(self._status("alb-x"), "skipped", "ACQ-3: hunt ON resurrected a removed album")
        self.assertTrue(self._hunted("alb-y"), "ACQ-3: a failed removal kept the album from its source")

    def test_hunter_grabs_an_album_once_per_pass(self) -> None:
        """ACQ-3(b): two open wants for one album (legacy duplicates) are grabbed once."""
        self.st.wants.upsert_want("sp_album_2", "U2", "War", 1983, 2, "saved_albums", cfg=self.cfg)
        self.st._conn.execute("UPDATE wants SET status='skipped' WHERE spotify_album_id='sp_album_2'")
        self.st._conn.commit()
        self.st.artists.follow_artist("mbid-u2", "U2")
        self.st.wants.upsert_want("release:rg:rg-war", "U2", "War", 1983, 2, "release:U2", source_ref="mbid-u2", cfg=self.cfg)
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
