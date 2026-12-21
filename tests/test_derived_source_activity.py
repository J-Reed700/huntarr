"""A want is hunted while one of its linked sources still wants it; that is read from the
sources (playlist hunt flag, followed artists, paused programs), never stored on the want,
and ``skipped`` is only ever an explicit drop, Clear, block or removal (ACQ-3, ACQ-10)."""
from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients.slskd_client import SlskdClient
from music_scout.clients.ytmusic import download as ytmusic_download
from music_scout.clients.ytmusic import search as ytmusic_search
from music_scout.core import config
from music_scout.data.audit import RefusalTally
from music_scout.data.state import MusicScoutState
from music_scout.infra.db import reset_schema_cache
from music_scout.infra.throttle import Throttle
from music_scout.services import hunting, reconcile, seeding, spsync
from music_scout.web import common
from music_scout.web.context import Ctx
from music_scout.web.routes import artists as artists_routes
from music_scout.web.routes import automation as automation_routes
from music_scout.web.routes import library as library_routes
from music_scout.web.routes import spotify as spotify_routes
from music_scout.web.routes import wants as wants_routes


class DerivedSourceActivityTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        state_dir = Path(self._tmp.name)
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": str(state_dir)}):
            config.clear_config_cache()
            self.cfg = dataclasses.replace(
                config.MusicScoutConfig.from_env(),
                state_db=state_dir / "music_scout.db",
                want_sources=("saved_albums", "playlists"),
                grab_stale_seconds=3600,
                max_attempts=3,
            )
        self.st = MusicScoutState(self.cfg.state_db)
        for p in (
            mock.patch.object(common, "request_pass"),
            mock.patch("music_scout.data.library.library.get_cached_library", return_value=None),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.lib = mock.MagicMock()
        self.lib.lookup_owned.return_value.owned = False
        self.lib.album_coverage.return_value.owned = False

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        config.clear_config_cache()
        self._tmp.cleanup()

    def _post(self, handler, body: dict) -> dict:
        resp = handler(Ctx(mock.Mock(), self.cfg, "POST", "/", {}, body, throttle=Throttle(), refusals=RefusalTally()))
        return json.loads(resp.body)

    def _playlist(self, pid: str, name: str, album_ids: list[str]) -> None:
        """A synced, hunted Spotify playlist that has queued its albums."""
        self.st.spotify.upsert_playlist(pid, name, len(album_ids))
        self.st.spotify.set_playlist_flag(pid, "hunt", True)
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
        spsync.ingest_playlist_wants(self.cfg, self.st, pid, name)

    def _toggle_hunt(self, pid: str, value: bool) -> dict:
        return self._post(spotify_routes.playlist_toggle, {"id": pid, "field": "hunt", "value": value})

    def _program(self, prog: str, action: str) -> dict:
        return self._post(automation_routes.program, {"program": prog, "action": action})

    def _id(self, key: str) -> int:
        return self.st.wants.want_id_by_key(key)

    def _status(self, key: str) -> str:
        return self.st.wants.want_by_key(key).status

    def _hunted(self, key: str) -> bool:
        """Whether the hunter would search for the album now, backoff aside."""
        self.st._conn.execute("UPDATE wants SET next_attempt_ts=0 WHERE id=?", (self._id(key),))
        self.st._conn.commit()
        return self._id(key) in {w.id for w in self.st.hunt_queue.eligible_for_hunt(1000)}

    def _grab_goes_stale(self, key: str) -> None:
        wid = self._id(key)
        self.assertTrue(self.st.grabs.mark_grabbed(wid, "p1", f"dir/{key}"))
        self.st._conn.execute("UPDATE wants SET grabbed_ts=? WHERE id=?", (int(time.time()) - 7200, wid))
        self.st._conn.commit()

    def _release(self, mbid: str, rgid: str) -> None:
        self.st.wants.upsert_want(f"release:rg:{rgid}", "Band", rgid, 2026, 10, "release:Band", source_ref=mbid, cfg=self.cfg)

    # --- E4: Clear, Drop and program pause reach every want --------------------------

    def test_clearing_a_playlist_reaches_its_idle_wants(self) -> None:
        """ACQ-3 (R1-E4): Clear stops a want whose playlist hunt is off, so turning hunt
        back on does not hunt what the user cleared."""
        self._playlist("pl-road", "Road Trip", ["alb-x"])
        self._toggle_hunt("pl-road", False)
        self._post(wants_routes.drop_source, {"source": "playlist:Road Trip"})
        self._toggle_hunt("pl-road", True)
        self.assertFalse(self._hunted("alb-x"), "R1-E4: hunt ON revived a cleared want")

    def test_resume_does_not_revive_a_cleared_program(self) -> None:
        """ACQ-3 (R1-E4): pause, clear, resume leaves the cleared program's wants alone."""
        for i in (1, 2):
            self.st.wants.upsert_want(f"gapfill:beets:{i}", "G", f"G{i}", 2000, 10, "gapfill", cfg=self.cfg)
        self._program("gapfill", "pause")
        self._program("gapfill", "clear")
        self._program("gapfill", "resume")
        for i in (1, 2):
            self.assertFalse(self._hunted(f"gapfill:beets:{i}"), "R1-E4: resume revived a cleared want")
            self.assertEqual(self._status(f"gapfill:beets:{i}"), "skipped")

    def test_paused_programs_failed_grab_is_not_hunted(self) -> None:
        """ACQ-3 (R1-E4): a grab in flight when its program is paused fails into a want the
        paused program does not hunt."""
        self.st.wants.upsert_want("gapfill:beets:9", "G", "G9", 2000, 10, "gapfill", cfg=self.cfg)
        self._grab_goes_stale("gapfill:beets:9")
        self._program("gapfill", "pause")
        reconcile.reconcile(self.cfg, self.st, self.lib, None, now=time.time())
        self.assertFalse(self._hunted("gapfill:beets:9"), "R1-E4: a paused program's failed grab hunts again")
        self._program("gapfill", "resume")
        self.assertTrue(self._hunted("gapfill:beets:9"), "R1-E4: resume left the program's want idle")

    def test_paused_program_is_not_reseeded(self) -> None:
        """ACQ-3 (R1-E4): the weekly re-seed skips a paused program, even with a grab in flight."""
        self.st.wants.upsert_want("gapfill:beets:9", "G", "G9", 2000, 10, "gapfill", cfg=self.cfg)
        self.st.grabs.mark_grabbed(self._id("gapfill:beets:9"), "p1", "G/G9")
        self._program("gapfill", "pause")
        with mock.patch.object(seeding, "seed_gaps", return_value=0) as seed_gaps, \
             mock.patch.object(seeding, "seed_upgrades", return_value=0):
            seeding.auto_reseed(self.cfg, self.st)
        seed_gaps.assert_not_called()

    def test_running_program_is_reseeded(self) -> None:
        """ACQ-3 (R1-E4): the weekly re-seed still runs a started, unpaused program."""
        self.st.wants.upsert_want("gapfill:beets:9", "G", "G9", 2000, 10, "gapfill", cfg=self.cfg)
        with mock.patch.object(seeding, "seed_gaps", return_value=0) as seed_gaps, \
             mock.patch.object(seeding, "seed_upgrades", return_value=0) as seed_upgrades:
            seeding.auto_reseed(self.cfg, self.st)
        seed_gaps.assert_called_once()
        seed_upgrades.assert_not_called()

    def test_retry_survives_a_failed_grab_of_an_unfollowed_release(self) -> None:
        """ACQ-10 (R1-E4): a user's Retry of an unfollowed artist's release keeps it hunted
        after its grab fails."""
        self.st.artists.follow_artist("mbid-band", "Band")
        self._release("mbid-band", "rg-1")
        self._post(artists_routes.unfollow, {"id": "mbid-band"})
        self.assertFalse(self._hunted("release:rg:rg-1"))
        self._post(wants_routes.retry, {"id": self._id("release:rg:rg-1")})
        self._grab_goes_stale("release:rg:rg-1")
        reconcile.reconcile(self.cfg, self.st, self.lib, None, now=time.time())
        self.assertTrue(self._hunted("release:rg:rg-1"), "R1-E4: a failed grab undid the user's Retry")

    def test_retry_during_a_failed_grabs_release_is_kept(self) -> None:
        """ACQ-10 (R1-E4): a Retry landing just after reconcile releases a failed grab stays."""
        self.st.artists.follow_artist("mbid-band", "Band")
        self._release("mbid-band", "rg-1")
        self._post(artists_routes.unfollow, {"id": "mbid-band"})
        self._grab_goes_stale("release:rg:rg-1")
        release = self.st.grabs.release_grab

        def release_then_retry(*args, **kwargs):
            moved = release(*args, **kwargs)
            with MusicScoutState(self.cfg.state_db) as ui:
                ui.want_status.retry_now(self._id("release:rg:rg-1"))
            return moved

        with mock.patch.object(self.st.grabs, "release_grab", side_effect=release_then_retry):
            reconcile.reconcile(self.cfg, self.st, self.lib, None, now=time.time())
        self.assertTrue(self._hunted("release:rg:rg-1"), "R1-E4: reconcile undid a Retry made meanwhile")

    def test_playlist_gone_from_spotify_stops_its_wants(self) -> None:
        """ACQ-3 (R1-E4): a playlist the sync no longer sees stops hunting its albums."""
        self._playlist("pl-road", "Road Trip", ["alb-x"])
        self._playlist("pl-gym", "Gym", ["alb-y"])
        self.st._conn.execute("UPDATE playlists SET gen=7 WHERE spotify_id='pl-gym'")
        self.st._conn.commit()
        self.st.spotify.sp_sweep_playlists(7)
        self.assertFalse(self._hunted("alb-x"), "R1-E4: a swept playlist's album is still hunted")
        self.assertTrue(self._hunted("alb-y"))

    def test_wants_rows_say_whether_a_source_wants_them(self) -> None:
        """ACQ-3 (R1-E4): the wants API tells an idle want from a hunted one."""
        self._playlist("pl-road", "Road Trip", ["alb-x"])
        self._playlist("pl-gym", "Gym", ["alb-y"])
        self._toggle_hunt("pl-road", False)
        resp = wants_routes.wants(Ctx(mock.Mock(), self.cfg, "GET", "/api/wants", {}, {}, throttle=Throttle(), refusals=RefusalTally()))
        rows = {r["spotify_album_id"]: r for r in json.loads(resp.body)["wants"]}
        self.assertIs(rows["alb-x"].get("active"), False, "R1-E4: wants rows lack active=false")
        self.assertIs(rows["alb-y"].get("active"), True, "R1-E4: wants rows lack active=true")

    def test_toggle_reports_the_wants_it_moved(self) -> None:
        """ACQ-3 (R1-E4): hunt off/on counts the wants that stopped and started hunting."""
        self._playlist("pl-road", "Road Trip", ["alb-x", "alb-y"])
        self._playlist("pl-gym", "Gym", ["alb-y"])
        self.assertEqual(self._toggle_hunt("pl-road", False)["moved"], 1)
        self.assertEqual(self._toggle_hunt("pl-road", True)["moved"], 1)

    def test_hunt_off_during_a_search_stops_its_grab(self) -> None:
        """ACQ-3 (R1-E4): the hunter claims a want only while a source still wants it, so a
        playlist turned off during the search sends nothing."""
        self._playlist("pl-road", "Road Trip", ["alb-x"])
        files = [
            {"filename": f"Artist alb-x/Album alb-x/{n:02}.flac", "size": 30_000_000}
            for n in range(1, 11)
        ]
        slskd = mock.MagicMock(spec=SlskdClient)

        def search(*_a, **_k):
            self._toggle_hunt("pl-road", False)
            return [{"username": "p1", "hasFreeUploadSlot": True, "files": files}]

        slskd.search.side_effect = search
        hunting.hunt(self.cfg, self.st, slskd, None, True, 1, time.time() + 60)
        self.assertFalse(slskd.enqueue.called, "R1-E4: the hunter grabbed an album no source wants any more")
        self.assertEqual(self._status("alb-x"), "wanted")

    def test_hunt_off_during_a_fallback_search_stops_its_grab(self) -> None:
        """ACQ-3 (R2-3): the Prowlarr and YouTube Music fallbacks claim a want only while
        a source still wants it, as the Soulseek hunt does."""
        self._playlist("pl-road", "Road Trip", ["alb-x"])

        def turned_off(found):
            def search(*_a, **_k):
                self._toggle_hunt("pl-road", False)
                return found
            return search

        rel = mock.Mock(key=("prowlarr:idx", "guid-1"), indexer="idx", protocol="torrent", size=1 << 30,
                        lossless=True, title="Album alb-x")
        prowlarr = mock.MagicMock()
        prowlarr.search.side_effect = turned_off([rel])
        want = self.st.wants.want_by_key("alb-x")
        with mock.patch.object(hunting, "rank_releases", return_value=[rel]):
            out = hunting._prowlarr_fallback(self.cfg, prowlarr, self.st, want, True, set())
        self.assertEqual(out, "changed")
        prowlarr.grab.assert_not_called()
        self.assertEqual(self._status("alb-x"), "wanted", "R2-3: Prowlarr grabbed an album no source wants any more")

        self._toggle_hunt("pl-road", True)
        want = self.st.wants.want_by_key("alb-x")
        cand = mock.Mock(playlist_id="OLAK-1", title="Album alb-x", track_count=10, score=1.0)
        with (
            mock.patch.object(ytmusic_search, "search_albums", side_effect=turned_off([cand])),
            mock.patch.object(ytmusic_download, "download_album") as download,
        ):
            out = hunting._ytmusic_fallback(self.cfg, self.st, want, True, set(), deadline=time.time() + 3600)
        self.assertEqual(out, "changed")
        download.assert_not_called()
        self.assertEqual(self._status("alb-x"), "wanted", "R2-3: YouTube Music grabbed an album no source wants any more")

    def test_library_request_is_hunted_while_its_program_is_paused(self) -> None:
        """ACQ-3 (R1-E4): completing or upgrading one library album is the user's own
        request: hunted while its program is paused, and kept when the program is cleared."""
        self.st.wants.upsert_want("gapfill:beets:7", "G", "G7", 2000, 10, "gapfill", cfg=self.cfg)
        self._program("gapfill", "pause")
        for album_id in (7, 8):
            album = {"artist": "G", "album": f"G{album_id}", "year": 2000, "tracks": 3, "tracktotal": 10}
            with mock.patch.object(seeding.libquery, "album", return_value=album):
                out = self._post(library_routes.want, {"album_id": album_id, "kind": "gapfill"})
            self.assertIs(out["added"], True, f"R1-E4: G{album_id} not reported queued")
            self.assertTrue(self._hunted(f"gapfill:beets:{album_id}"), "R1-E4: a library request waits for the paused program")
        self._program("gapfill", "clear")
        self.assertTrue(self._hunted("gapfill:beets:8"), "R1-E4: clearing the program dropped a library request")

    # --- E10: Clear unlinks one source ------------------------------------------------

    def test_clear_keeps_an_album_another_source_wants(self) -> None:
        """ACQ-3 (R1-E10): clearing one playlist unlinks it; an album another playlist still
        wants keeps hunting, one left without any source is skipped as cleared."""
        self._playlist("pl-road", "Road Trip", ["alb-x", "alb-y"])
        self._playlist("pl-gym", "Gym", ["alb-y"])
        out = self._post(wants_routes.drop_source, {"source": "playlist:Road Trip"})
        self.assertEqual(out["dropped"], 1)
        self.assertTrue(self._hunted("alb-y"), "R1-E10: Clear skipped an album 'Gym' still wants")
        self.assertEqual(self._status("alb-x"), "skipped")
        self.assertEqual(self.st.wants.want_by_key("alb-x").note, "cleared: playlist:Road Trip")
        self._toggle_hunt("pl-gym", False)
        self._toggle_hunt("pl-gym", True)
        self.assertTrue(self._hunted("alb-y"))

    def test_clearing_a_program_unlinks_its_done_wants_too(self) -> None:
        """ACQ-3 (R3-4): Clear ends the program: a done want stays done, an open one is
        skipped, and the program's links to both go, so it no longer counts either."""
        for i, status in ((1, "done"), (2, "wanted")):
            self.st.wants.upsert_want(f"gapfill:beets:{i}", "G", f"G{i}", 2000, 10, "gapfill", cfg=self.cfg)
            self.st.want_status.set_status(self._id(f"gapfill:beets:{i}"), status, "", from_statuses=("wanted",))
        self._program("gapfill", "clear")
        self.assertEqual((self._status("gapfill:beets:1"), self._status("gapfill:beets:2")), ("done", "skipped"))
        links = self.st._conn.execute(
            "SELECT want_id FROM want_sources WHERE want_id IN (?, ?)",
            (self._id("gapfill:beets:1"), self._id("gapfill:beets:2")),
        ).fetchall()
        self.assertEqual(links, [], "R3-4: Clear left the program linked to one of its wants")

    def test_drop_skips_one_want_whatever_its_links(self) -> None:
        """ACQ-3 (R1-E10): /api/drop is the user's explicit skip of one want."""
        self._playlist("pl-road", "Road Trip", ["alb-y"])
        self._playlist("pl-gym", "Gym", ["alb-y"])
        self.assertEqual(self._post(wants_routes.drop, {"id": self._id("alb-y")})["dropped"], 1)
        self.assertEqual(self._status("alb-y"), "skipped")
        self.assertFalse(self._hunted("alb-y"))

    # --- E3: links without a stable id ---------------------------------------------

    def test_a_drop_link_without_an_artist_is_idle(self) -> None:
        """ACQ-10 (R1-E3): a release-watch link with no artist id belongs to no followed
        artist, so it hunts nothing."""
        self.st.wants.upsert_want("release:rg:orphan", "Band", "Orphan", 2026, 10, "drop", cfg=self.cfg)
        self.assertFalse(self._hunted("release:rg:orphan"), "R1-E3: a ref-less drop link is hunted")

    def test_a_playlist_link_without_a_playlist_is_idle(self) -> None:
        """ACQ-3 (R1-E3): a playlist link with no playlist id hunts nothing."""
        self.st.wants.upsert_want("alb-z", "Z", "Album Z", 2024, 10, "playlist:Somewhere", cfg=self.cfg)
        self.assertFalse(self._hunted("alb-z"), "R1-E3: a ref-less playlist link is hunted")

    def test_a_pick_from_a_playlist_is_a_request(self) -> None:
        """ACQ-3 (R1-E3): an album the user picks from a playlist page is hunted whatever the
        playlist's hunt flag."""
        self._playlist("pl-road", "Road Trip", [])
        self._toggle_hunt("pl-road", False)
        item = {"album_id": "alb-pick", "artist": "Picked", "album": "Pick", "year": 2024}
        self._post(spotify_routes.request, {"items": [item], "source": "playlist:Road Trip", "force": True})
        self.assertTrue(self._hunted("alb-pick"), "R1-E3: a hand-picked album is idle")

    # --- E6: the playlist half of the activity predicate --------------------------

    def test_album_on_two_playlists_turned_off_in_turn(self) -> None:
        """ACQ-3 (R1-E6): an album stays hunted while one of its playlists hunts, and
        stops once neither does."""
        self._playlist("pl-road", "Road Trip", ["alb-x"])
        self._playlist("pl-gym", "Gym", ["alb-x"])
        self._toggle_hunt("pl-road", False)
        self.assertTrue(self._hunted("alb-x"), "R1-E6: 'Gym' still hunts the album")
        self._toggle_hunt("pl-gym", False)
        self.assertFalse(self._hunted("alb-x"), "R1-E6: no playlist hunts the album any more")

    def test_stale_grab_of_an_idle_playlist_album_is_not_hunted(self) -> None:
        """ACQ-3 (R1-E6): a grab whose only playlist turned off fails into an idle want."""
        self._playlist("pl-road", "Road Trip", ["alb-x"])
        self._grab_goes_stale("alb-x")
        self._toggle_hunt("pl-road", False)
        reconcile.reconcile(self.cfg, self.st, self.lib, None, now=time.time())
        self.assertEqual(self._status("alb-x"), "wanted")
        self.assertFalse(self._hunted("alb-x"), "R1-E6: an idle playlist's failed grab hunts again")


if __name__ == "__main__":
    unittest.main()
