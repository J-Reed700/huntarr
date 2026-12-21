"""Opening a state DB built by the last label-keyed release (f3384de) turns every legacy
``wants.source`` label into stable source links, keeps what that release would have
hunted, and backs the old DB up first."""
from __future__ import annotations

import dataclasses
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.core import config, domain
from music_scout.data.audit import RefusalTally
from music_scout.data.state import MusicScoutState
from music_scout.infra import db
from music_scout.infra.db import reset_schema_cache
from music_scout.infra.throttle import Throttle
from music_scout.services import spsync
from music_scout.web import common
from music_scout.web.context import Ctx
from music_scout.web.routes import artists as artists_routes
from music_scout.web.routes import automation as automation_routes
from music_scout.web.routes import spotify as spotify_routes
from music_scout.web.routes import wants as wants_routes

_BASE_SCHEMA = (Path(__file__).with_name("base_f3384de_schema.sql")).read_text(encoding="utf-8")

_LEGACY_ROWS = """
INSERT INTO artists (mbid, name, followed_ts) VALUES ('mbid-band', 'Band', 1);
INSERT INTO playlists (spotify_id, name, hunt, last_seen_ts) VALUES
    ('pl-road', 'Road Trip', 1, 1), ('pl-gym', 'Gym', 1, 1),
    ('pl-fav-1', 'Favorites', 1, 1), ('pl-fav-2', 'Favorites', 1, 1),
    ('pl-off', 'Off', 0, 1), ('pl-new', 'New Name', 1, 1);
INSERT INTO sp_tracks (track_id, title, artist, album, album_id) VALUES
    ('t1', 'Song', 'X', 'Album X', 'alb-x'), ('t2', 'Song', 'X', 'Album X', 'alb-x'),
    ('t3', 'Song', 'P', 'Album P', 'alb-p'), ('t4', 'Song', 'Q', 'Album Q', 'alb-q'),
    ('t5', 'Song', 'O', 'Album O', 'alb-off'), ('t6', 'Song', 'R', 'Album R', 'alb-rm'),
    ('t7', 'Song', 'N', 'Album N', 'alb-ren');
INSERT INTO sp_playlist_tracks (playlist_id, track_id) VALUES
    ('pl-road', 't1'), ('pl-gym', 't2'), ('pl-fav-1', 't3'), ('pl-fav-2', 't4'),
    ('pl-off', 't5'), ('pl-off', 't6'), ('pl-new', 't7');
INSERT INTO wants (spotify_album_id, artist, album, source, status, note, parked_prev_status,
                   created_ts, updated_ts) VALUES
    -- Hunted by label; 'Favorites' names two playlists.
    ('alb-x', 'X', 'Album X', 'playlist:Road Trip', 'wanted', '', '', 1, 1),
    ('alb-p', 'P', 'Album P', 'playlist:Favorites', 'wanted', '', '', 1, 1),
    ('alb-q', 'Q', 'Album Q', 'playlist:Favorites', 'wanted', '', '', 1, 1),
    -- A playlist renamed since its wants were labelled.
    ('alb-ren', 'N', 'Album N', 'playlist:Old Name', 'wanted', '', '', 1, 1),
    -- The release watch of a followed artist, and of one unfollowed since.
    ('release:rg:rg-1', 'Band', 'Release One', 'release:Band', 'wanted', '', '', 1, 1),
    ('release:rg:rg-2', 'Band', 'Fresh Drop', 'drop', 'wanted', '', '', 1, 1),
    ('release:rg:rg-gone', 'Gone Band', 'Old Single', 'release:Gone Band', 'wanted', '', '', 1, 1),
    ('release:rg:rg-gd', 'Gone Band', 'Gone Drop', 'drop', 'wanted', '', '', 1, 1),
    ('sp-saved', 'Band', 'Saved One', 'saved_albums', 'wanted', '', '', 1, 1),
    -- Parked by the old hunt off, which kept the note; explicit skips; a playlist since
    -- forgotten; and a removal job's park, still running.
    ('alb-off', 'O', 'Album O', 'playlist:Off', 'skipped', 'retry forced via ui', '', 1, 1),
    ('alb-drop', 'D', 'Album D', 'playlist:Off', 'skipped', 'dropped via ui', '', 1, 1),
    ('alb-blk', 'B', 'Album B', 'playlist:Off', 'skipped', 'blocked', '', 1, 1),
    ('alb-gone', 'F', 'Album F', 'playlist:Gone', 'skipped', 're-requested', '', 1, 1),
    ('alb-rm', 'R', 'Album R', 'playlist:Off', 'skipped', 'parked by removal job j1', 'wanted', 1, 1),
    -- Wanted though no hunted playlist holds them: a pick from a playlist that does not
    -- hunt, and one from a playlist since forgotten. The old code hunted both.
    ('alb-pick', 'K', 'Album K', 'playlist:Off', 'wanted', '', '', 1, 1),
    ('alb-lost', 'L', 'Album L', 'playlist:Gone', 'wanted', '', '', 1, 1),
    -- gapfill paused by the old code beside a finished want, a reseed since and two the
    -- user asked for since (from the library, and a Retry); upgrade running, one skipped.
    ('gapfill:beets:1', 'G', 'Album G1', 'gapfill', 'done', '', '', 1, 1),
    ('gapfill:beets:2', 'G', 'Album G2', 'gapfill', 'skipped', '', '', 1, 1),
    ('gapfill:beets:3', 'G', 'Album G3', 'gapfill', 'wanted', '', '', 1, 1),
    ('gapfill:beets:4', 'G', 'Album G4', 'gapfill', 'wanted', '', '', 1, 1),
    ('gapfill:beets:5', 'G', 'Album G5', 'gapfill', 'wanted', 'retry forced via ui', '', 1, 1),
    ('upgrade:beets:7', 'U', 'Album U7', 'upgrade', 'wanted', '', '', 1, 1),
    ('upgrade:beets:8', 'U', 'Album U8', 'upgrade', 'skipped', '', '', 1, 1);
UPDATE wants SET priority = -50 WHERE spotify_album_id = 'gapfill:beets:4';
INSERT INTO events (ts, kind, detail) VALUES
    (1, 'automation', 'gapfill resumed (0 wants back)'),
    (2, 'automation', 'gapfill paused (1 wants parked)');
"""


def _legacy_db(path: Path) -> None:
    """A state DB as the f3384de release left it."""
    conn = sqlite3.connect(path)
    conn.executescript(_BASE_SCHEMA + _LEGACY_ROWS)
    conn.close()


def _schema(path: Path) -> list[tuple]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall()
    finally:
        conn.close()


def _columns(path: Path) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(wants)")}
    finally:
        conn.close()


class LegacySourceBackfillTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name)
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": str(self.state_dir)}):
            config.clear_config_cache()
            self.cfg = dataclasses.replace(
                config.MusicScoutConfig.from_env(), state_db=self.state_dir / "music_scout.db"
            )
        _legacy_db(self.cfg.state_db)
        reset_schema_cache()
        self.st = MusicScoutState(self.cfg.state_db)
        for p in (
            mock.patch.object(common, "request_pass"),
            mock.patch("music_scout.data.library.library.get_cached_library", return_value=None),
        ):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        config.clear_config_cache()
        self._tmp.cleanup()

    def _post(self, handler, body: dict, cfg: config.MusicScoutConfig | None = None) -> dict:
        return json.loads(handler(Ctx(mock.Mock(), cfg or self.cfg, "POST", "/", {}, body, throttle=Throttle(), refusals=RefusalTally())).body)

    def _toggle_hunt(self, pid: str, value: bool) -> None:
        self._post(spotify_routes.playlist_toggle, {"id": pid, "field": "hunt", "value": value})

    def _status(self, key: str) -> str:
        return self.st.wants.want_by_key(key).status

    def _hunted(self, key: str, st: MusicScoutState | None = None) -> bool:
        """Whether the hunter would search for the album now, backoff aside."""
        st = st or self.st
        wid = st.wants.want_id_by_key(key)
        st._conn.execute("UPDATE wants SET next_attempt_ts=0 WHERE id=?", (wid,))
        st._conn.commit()
        return wid in {w.id for w in st.hunt_queue.eligible_for_hunt(1000)}

    def _open_legacy(self, rows: str, name: str = "other.db") -> MusicScoutState:
        """Another DB as the f3384de release left it, holding only ``rows``, upgraded."""
        path = self.state_dir / name
        conn = sqlite3.connect(path)
        conn.executescript(_BASE_SCHEMA + rows)
        conn.close()
        st = MusicScoutState(path)
        self.addCleanup(st.close)
        return st

    def _legacy_by_name(self, name: str, *wants: tuple[str, str, str]) -> MusicScoutState:
        """Another legacy DB holding wants asked for by name, each (old key, artist, album),
        made in the order given; upgraded."""
        def sql(text: str) -> str:
            return "'" + text.replace("'", "''") + "'"

        return self._open_legacy(
            "INSERT INTO wants (spotify_album_id, artist, album, source, created_ts, updated_ts) VALUES "
            + ", ".join(f"({sql(key)}, {sql(artist)}, {sql(album)}, 'manual', 1, 1)" for key, artist, album in wants)
            + ";",
            name=name,
        )

    def _ask(self, st: MusicScoutState, artist: str, album: str) -> tuple[bool, str]:
        """Ask for an album by name, as ``music-scout add`` does: whether that queued it (a new
        want, or a dropped one revived), and the title of the want the name reaches."""
        key = domain.manual_key(artist, album)
        new = st.wants.upsert_want(key, artist, album, 0, None, "manual", resurrect=True, cfg=self.cfg)
        return new, st.wants.want_by_key(key).album

    @staticmethod
    def _titled(st: MusicScoutState, album: str) -> int:
        return st._conn.execute("SELECT id FROM wants WHERE album = ?", (album,)).fetchone()[0]

    def test_legacy_playlist_labels_become_playlist_links(self) -> None:
        """ACQ-3: backfilled wants follow playlists by id, including hunted playlists the
        first-writer-wins label lost, and same-named playlists stay apart."""
        self._toggle_hunt("pl-road", False)
        self.assertTrue(self._hunted("alb-x"), "ACQ-3: backfill lost the 'Gym' link")
        self._toggle_hunt("pl-fav-1", False)
        self.assertFalse(self._hunted("alb-p"))
        self.assertTrue(self._hunted("alb-q"), "ACQ-3: backfill merged same-named playlists")

    def test_legacy_release_labels_follow_the_artist(self) -> None:
        """ACQ-3/ACQ-10: backfilled release and drop wants belong to the followed artist."""
        self.assertTrue(self._hunted("release:rg:rg-1"))
        self._post(artists_routes.unfollow, {"id": "mbid-band"})
        self.assertFalse(self._hunted("release:rg:rg-1"), "ACQ-10: release want kept hunting")
        self.assertFalse(self._hunted("release:rg:rg-2"), "ACQ-10: drop want kept hunting")
        self.assertTrue(self._hunted("sp-saved"))

    def test_releases_of_an_artist_unfollowed_before_the_upgrade_are_not_hunted(self) -> None:
        """ACQ-10 (R1-E3): release and drop wants of an artist no longer followed belong to
        no followed artist, so they are not hunted."""
        self.assertFalse(self._hunted("release:rg:rg-gone"), "R1-E3: an unfollowed artist's release hunts on")
        self.assertFalse(self._hunted("release:rg:rg-gd"), "R1-E3: an unfollowed artist's drop hunts on")

    def test_renamed_legacy_playlist_is_found_by_its_albums(self) -> None:
        """ACQ-3 (R1-E3): a label naming no current playlist links to the playlists that
        hold the album, so hunt off on the renamed playlist stops it."""
        self.assertTrue(self._hunted("alb-ren"))
        self._toggle_hunt("pl-new", False)
        self.assertFalse(self._hunted("alb-ren"), "R1-E3: hunt off on a renamed playlist left its want hunting")

    def test_hunt_off_park_becomes_an_idle_want(self) -> None:
        """ACQ-3 (R1-E4): a want the old hunt off skipped is wanted by an idle playlist and
        hunted when the playlist hunts again."""
        self.assertEqual(self._status("alb-off"), "wanted", "R1-E4: a legacy hunt-off park stayed skipped")
        self.assertFalse(self._hunted("alb-off"))
        self._toggle_hunt("pl-off", True)
        self.assertTrue(self._hunted("alb-off"), "R1-E4: hunt on did not hunt the legacy park")

    def test_paused_program_stays_paused(self) -> None:
        """ACQ-3 (R1-E4): a program whose last Pause/Resume/Clear in the old code was Pause is
        paused: its parked want and its reseed wait for resume, the wants the user asked for
        since (library request, Retry) keep hunting, its finished want stays done."""
        self.assertEqual(self._status("gapfill:beets:2"), "wanted", "R1-E4: a legacy paused want stayed skipped")
        self.assertFalse(self._hunted("gapfill:beets:2"), "R1-E4: the paused program hunts")
        self.assertFalse(self._hunted("gapfill:beets:3"), "R1-E4: a reseed of the paused program hunts")
        self.assertTrue(self._hunted("gapfill:beets:4"), "R1-E4: a library request the old code hunted stopped")
        self.assertTrue(self._hunted("gapfill:beets:5"), "R1-E4: a Retry the old code hunted stopped")
        resp = automation_routes.automation(Ctx(mock.Mock(), self.cfg, "GET", "/", {}, {}, throttle=Throttle(), refusals=RefusalTally()))
        self.assertIs(json.loads(resp.body)["programs"].get("gapfill_paused"), True, "R1-E4: pause not migrated")
        self._post(automation_routes.program, {"program": "gapfill", "action": "resume"})
        self.assertTrue(self._hunted("gapfill:beets:2"), "R1-E4: resume did not hunt the paused want")
        self.assertTrue(self._hunted("gapfill:beets:3"), "R1-E4: resume did not hunt the reseed")
        self.assertEqual(self._status("gapfill:beets:1"), "done")

    def test_skips_of_a_running_program_stay_skipped(self) -> None:
        """ACQ-3 (R1-E4): a skipped want of a program that was still hunting stays skipped,
        resume or not."""
        self.assertEqual(self._status("upgrade:beets:8"), "skipped")
        self._post(automation_routes.program, {"program": "upgrade", "action": "pause"})
        self._post(automation_routes.program, {"program": "upgrade", "action": "resume"})
        self.assertEqual(self._status("upgrade:beets:8"), "skipped", "R1-E4: resume revived a running program's skip")
        self.assertTrue(self._hunted("upgrade:beets:7"))

    def test_cleared_program_is_not_paused(self) -> None:
        """ACQ-3 (R1-E4): a program the old code last cleared is not paused, and its cleared
        wants stay skipped."""
        st = self._open_legacy(
            "INSERT INTO events (ts, kind, detail) VALUES"
            " (1, 'automation', 'upgrade paused (1 wants parked)'),"
            " (2, 'automation', 'upgrade CLEARED via ui (1 wants skipped)');"
            "INSERT INTO wants (spotify_album_id, artist, album, source, status, created_ts, updated_ts)"
            " VALUES ('upgrade:beets:5', 'U', 'Album U5', 'upgrade', 'skipped', 1, 1);"
        )
        self.assertEqual(st.wants.want_by_key("upgrade:beets:5").status, "skipped", "R1-E4: a cleared want came back")
        self.assertFalse(st.sources.program_paused("upgrade"), "R1-E4: a cleared program was taken for paused")

    def test_wanted_albums_no_hunted_playlist_holds_keep_hunting(self) -> None:
        """ACQ-3 (R1-E3): an album the old code hunted though no hunted playlist holds it (a
        pick from a playlist that does not hunt, a playlist since forgotten) keeps hunting as
        the user's own want, under its label."""
        self.assertTrue(self._hunted("alb-pick"), "R1-E3: a legacy pick from a hunt-off playlist stopped hunting")
        self.assertTrue(self._hunted("alb-lost"), "R1-E3: a legacy want of a forgotten playlist stopped hunting")
        self.assertEqual(self.st.want_queries.want_row(self.st.wants.want_id_by_key("alb-pick"))["source"], "playlist:Off")

    def test_park_on_a_renamed_idle_playlist_returns_with_it(self) -> None:
        """ACQ-3 (R2-3): a label naming no current playlist links a parked want to the
        playlist that holds its album, hunt on or off, so hunt on hunts it."""
        st = self._open_legacy(
            "INSERT INTO playlists (spotify_id, name, hunt, last_seen_ts) VALUES ('pl-cold', 'Cold New', 0, 1);"
            "INSERT INTO sp_tracks (track_id, title, artist, album, album_id) VALUES ('t1', 'Song', 'C', 'Album C', 'alb-cold');"
            "INSERT INTO sp_playlist_tracks (playlist_id, track_id) VALUES ('pl-cold', 't1');"
            "INSERT INTO wants (spotify_album_id, artist, album, source, status, note, created_ts, updated_ts)"
            " VALUES ('alb-cold', 'C', 'Album C', 'playlist:Cold Old', 'skipped', '', 1, 1);"
        )
        self.assertEqual(sum(st.sources.playlist_want_counts().get("pl-cold", {}).values()), 1,
                         "R2-3: the renamed playlist does not hold its parked want")
        self.assertFalse(self._hunted("alb-cold", st))
        st.spotify.set_playlist_flag("pl-cold", "hunt", True)
        self.assertTrue(self._hunted("alb-cold", st), "R2-3: hunt on for the renamed playlist hunted nothing")

    def test_park_beside_a_hunted_namesake_returns_with_its_playlist(self) -> None:
        """ACQ-3 (R2-2): a want parked by hunt off on one of two playlists named 'Mix'
        returns, idle, though the other 'Mix' still hunts; hunt on for its own playlist
        hunts it."""
        st = self._open_legacy(
            "INSERT INTO playlists (spotify_id, name, hunt, last_seen_ts) VALUES"
            " ('pl-mix-1', 'Mix', 1, 1), ('pl-mix-2', 'Mix', 0, 1);"
            "INSERT INTO sp_tracks (track_id, title, artist, album, album_id) VALUES ('t1', 'Song', 'M', 'Album M', 'alb-mix2');"
            "INSERT INTO sp_playlist_tracks (playlist_id, track_id) VALUES ('pl-mix-2', 't1');"
            "INSERT INTO wants (spotify_album_id, artist, album, source, status, note, created_ts, updated_ts)"
            " VALUES ('alb-mix2', 'M', 'Album M', 'playlist:Mix', 'skipped', '', 1, 1);"
        )
        self.assertEqual(st.wants.want_by_key("alb-mix2").status, "wanted",
                         "R2-2: a hunt-off park stayed skipped because a namesake hunts")
        self.assertFalse(self._hunted("alb-mix2", st))
        st.spotify.set_playlist_flag("pl-mix-2", "hunt", True)
        self.assertTrue(self._hunted("alb-mix2", st), "R2-2: hunt on for its own playlist hunted nothing")

    def test_hunt_off_on_one_of_two_namesake_playlists_reads_the_same_either_way(self) -> None:
        """ACQ-3 (R4-4): two playlists named 'Mix' both hold the album and both hunted,
        then the old release skipped it, labelled 'playlist:Mix', with hunt off on one.
        Whether that one was made first or second changes nothing: the want is linked to
        both, and as a playlist holding it still hunts, the skip counts as a Clear."""
        seen = {}
        for off, hunt in (("first", (0, 1)), ("second", (1, 0))):
            st = self._open_legacy(
                "INSERT INTO playlists (spotify_id, name, hunt, last_seen_ts) VALUES"
                f" ('pl-a', 'Mix', {hunt[0]}, 1), ('pl-b', 'Mix', {hunt[1]}, 1);"
                "INSERT INTO sp_tracks (track_id, title, artist, album, album_id) VALUES"
                " ('t0', 'Song', 'M', 'Album M', 'alb-m'), ('t1', 'Song', 'M', 'Album M', 'alb-m');"
                "INSERT INTO sp_playlist_tracks (playlist_id, track_id) VALUES ('pl-a', 't0'), ('pl-b', 't1');"
                "INSERT INTO wants (spotify_album_id, artist, album, source, status, note, created_ts, updated_ts)"
                " VALUES ('alb-m', 'M', 'Album M', 'playlist:Mix', 'skipped', '', 1, 1);",
                name=f"mix-{off}.db",
            )
            links = st._conn.execute(
                "SELECT ref FROM want_sources WHERE want_id = ? AND kind = 'playlist' ORDER BY ref",
                (st.wants.want_id_by_key("alb-m"),),
            ).fetchall()
            seen[off] = (st.wants.want_by_key("alb-m").status, [row[0] for row in links])
        self.assertEqual(seen["first"], seen["second"], "R4-4: which namesake was made first changed the upgrade")
        self.assertEqual(seen["first"], ("skipped", ["pl-a", "pl-b"]))

    def test_park_of_a_forgotten_playlist_returns_beside_a_hunted_holder(self) -> None:
        """ACQ-3 (R2r-2): a want the old release parked when its playlist was forgotten
        returns, hunted at once, when another hunted playlist holds the album: the holder
        is not taken for the forgotten playlist renamed."""
        st = self._open_legacy(
            "INSERT INTO playlists (spotify_id, name, hunt, last_seen_ts) VALUES ('pl-rt', 'Road Trip', 1, 1);"
            "INSERT INTO sp_tracks (track_id, title, artist, album, album_id) VALUES ('t1', 'Song', 'G', 'Album G', 'alb-fg');"
            "INSERT INTO sp_playlist_tracks (playlist_id, track_id) VALUES ('pl-rt', 't1');"
            "INSERT INTO wants (spotify_album_id, artist, album, source, status, note, created_ts, updated_ts)"
            " VALUES ('alb-fg', 'G', 'Album G', 'playlist:Gone', 'skipped', '', 1, 1);"
            "INSERT INTO events (ts, kind, detail) VALUES"
            " (5, 'automation', 'playlist ''Gone'' forgotten via ui (1 wants parked)');"
        )
        self.assertEqual(st.wants.want_by_key("alb-fg").status, "wanted", "R2r-2: the forgotten playlist's park stayed skipped")
        self.assertTrue(self._hunted("alb-fg", st))

    def test_skip_on_a_still_hunted_playlist_stays_skipped(self) -> None:
        """ACQ-3 (R2-3): a skipped want of a playlist that was still hunting was not parked
        by hunt off (a Clear or a drop), so the upgrade leaves it skipped."""
        st = self._open_legacy(
            "INSERT INTO playlists (spotify_id, name, hunt, last_seen_ts) VALUES ('pl-road', 'Road Trip', 1, 1);"
            "INSERT INTO sp_tracks (track_id, title, artist, album, album_id) VALUES ('t1', 'Song', 'C', 'Album C', 'alb-clr');"
            "INSERT INTO sp_playlist_tracks (playlist_id, track_id) VALUES ('pl-road', 't1');"
            "INSERT INTO wants (spotify_album_id, artist, album, source, status, note, created_ts, updated_ts)"
            " VALUES ('alb-clr', 'C', 'Album C', 'playlist:Road Trip', 'skipped', '', 1, 1);"
        )
        self.assertEqual(st.wants.want_by_key("alb-clr").status, "skipped", "R2-3: the upgrade revived a cleared want")
        self.assertFalse(self._hunted("alb-clr", st))

    def test_a_legacy_single_does_not_stand_in_for_its_album(self) -> None:
        """ACQ-3 (R2-1): a title-track single and its album wanted by the old release stay
        two wants after the upgrade, and the single's grab does not hold the album back."""
        st = self._open_legacy(
            "INSERT INTO wants (spotify_album_id, artist, album, year, track_count, source, status,"
            " grabbed_ts, grabbed_username, grabbed_dir, created_ts, updated_ts) VALUES"
            " ('sp-single', 'Taylor Swift', 'Lover', 2019, 1, 'manual', 'grabbed', 1, 'p1', 'TS/Lover', 1, 1),"
            " ('sp-album', 'Taylor Swift', 'Lover', 2019, 18, 'manual', 'wanted', NULL, NULL, NULL, 1, 1);"
        )
        self.assertNotEqual(st.wants.want_id_by_key("sp-single"), st.wants.want_id_by_key("sp-album"))
        self.assertTrue(self._hunted("sp-album", st), "R2-1: the legacy single held back its album")
        st.wants.upsert_want("manual:taylor swift:lover", "Taylor Swift", "Lover", 2019, 18, "manual", cfg=self.cfg)
        self.assertEqual(st.wants.want_id_by_key("manual:taylor swift:lover"), st.wants.want_id_by_key("sp-album"),
                         "R2-1: the album's own listing did not join it")

    def test_legacy_wants_asked_for_by_name_are_keyed_by_their_titles(self) -> None:
        """ACQ-3 (R2r-1, R3-1): the old release keyed a want asked for by name without its
        edition, so an edition held the plain title's key. The upgrade keys each as
        manual_key reads its title: the plain album asked for after its edition is a want
        of its own, and a title asked for again is the want it was, whichever was made
        first of two wants where one's new key is the other's old one."""
        fearless = "'manual:taylor swift:fearless', 'Taylor Swift', 'Fearless (Taylor''s Version)', 2021, 'done'"
        dont_stop = "'manual:x:don t stop', 'X', 'Don''t Stop', 0, 'wanted'"
        deluxe = "'manual:x:dont stop', 'X', 'Dont Stop (Deluxe)', 0, 'wanted'"
        asks = (("Taylor Swift", "Fearless", 2008, True), ("X", "Don't Stop", 0, False), ("X", "Dont Stop (Deluxe)", 0, False))
        for order, rows in (("plain-first", (fearless, dont_stop, deluxe)), ("deluxe-first", (fearless, deluxe, dont_stop))):
            st = self._open_legacy(
                "INSERT INTO wants (spotify_album_id, artist, album, year, status, source, created_ts, updated_ts)"
                " VALUES " + ", ".join(f"({row}, 'manual', 1, 1)" for row in rows) + ";",
                name=f"{order}.db",
            )
            for artist, album, year, new in asks:
                with self.subTest(order=order, album=album):
                    key = domain.manual_key(artist, album)
                    self.assertEqual(st.wants.upsert_want(key, artist, album, year, None, "manual", resurrect=True, cfg=self.cfg), new,
                                     "R2r-1/R3-1: a legacy key answered for another title, or its own was left behind")
                    self.assertEqual(st.wants.want_by_key(key).album, album)

    def test_legacy_titles_sharing_one_new_key_both_survive(self) -> None:
        """ACQ-3 (R3-2, K1, R4-1): "Rock & Roll" and "Rock and Roll" had two keys in the old
        release and share one now; the upgrade opens the DB and keeps both wants. The one
        already holding the shared key keeps it; the other is still listed and handled by
        id, but no name reaches it: not its title, nor the title its old key now means."""
        try:
            st = self._legacy_by_name(
                "shared.db",
                ("manual:band r:rock roll", "Band R", "Rock & Roll"),
                ("manual:band r:rock and roll", "Band R", "Rock and Roll"),
            )
        except sqlite3.IntegrityError as exc:
            self.fail(f"R3-2/K1: the upgrade could not open a DB whose titles share a new key: {exc}")
        keys = {
            row["album"]: row["spotify_album_id"]
            for row in st._conn.execute("SELECT album, spotify_album_id FROM wants")
        }
        self.assertEqual(set(keys), {"Rock & Roll", "Rock and Roll"}, "R3-2/K1: the upgrade lost a want")
        self.assertEqual(len(set(keys.values())), 2)
        dup = self._titled(st, "Rock & Roll")
        cfg = dataclasses.replace(self.cfg, state_db=self.state_dir / "shared.db")
        listed = json.loads(wants_routes.wants(Ctx(mock.Mock(), cfg, "GET", "/", {}, {}, throttle=Throttle(), refusals=RefusalTally())).body)["wants"]
        self.assertIn(dup, [w["id"] for w in listed], "R4-1: the duplicate is not listed")
        self.assertEqual(self._post(wants_routes.drop, {"id": dup}, cfg), {"dropped": 1})
        self.assertEqual(self._ask(st, "Band R", "Rock & Roll"), (False, "Rock and Roll"))
        self.assertEqual(self._ask(st, "Band R", "Rock Roll"), (True, "Rock Roll"),
                         "R4-1: the duplicate's old key answered for another title")
        spelled = keys["Rock & Roll"].rsplit(":", 1)[1]  # its key's title part, as typed
        self.assertNotEqual(self._ask(st, "Band R", spelled)[1], "Rock & Roll", "R4-1: a title reached the duplicate")
        self.assertEqual(st.wants.get_want(dup).status, "skipped", "R4-1: asking by name brought back the dropped duplicate")
        self.assertEqual(self._post(wants_routes.retry, {"id": dup}, cfg),
                         {"retried": 1, "pass_request": "queued"})
        self.assertEqual(st.wants.get_want(dup).status, "wanted")

    def test_a_title_behind_two_spellings_of_one_edition_is_keyed_by_its_title(self) -> None:
        """ACQ-3 (R4-1): "Dont Stop (Deluxe)" and "Dont Stop Deluxe" share one new key, and
        the old key of the one that does not keep it is "Don't Stop"'s new key. Whichever
        order they were made in, asking for "Don't Stop" finds it, never the dropped
        edition."""
        wants = (
            ("manual:band d:don t stop", "Band D", "Don't Stop"),
            ("manual:band d:dont stop", "Band D", "Dont Stop (Deluxe)"),
            ("manual:band d:dont stop deluxe", "Band D", "Dont Stop Deluxe"),
        )
        for order, made in (("ascending", wants), ("descending", wants[::-1])):
            with self.subTest(order):
                st = self._legacy_by_name(f"s5-{order}.db", *made)
                deluxe = self._titled(st, "Dont Stop (Deluxe)")
                st.want_status.set_status(deluxe, "skipped", "dropped via ui", from_statuses=domain.OPEN_STATUSES)
                self.assertEqual(self._ask(st, "Band D", "Don't Stop"), (False, "Don't Stop"),
                                 "R4-1: a title stuck behind a duplicate answered for another")
                self.assertEqual(self._ask(st, "Band D", "Dont Stop Deluxe"), (False, "Dont Stop Deluxe"))
                self.assertEqual(st.wants.get_want(deluxe).status, "skipped", "R4-1: asking by name brought back a dropped edition")

    def test_a_chain_of_three_titles_is_keyed_by_its_titles(self) -> None:
        """ACQ-3 (R4-1): each of three wants holds, as its old key, the new key of the next;
        whichever order they were made in, each is keyed by its own title."""
        wants = (
            ("manual:band c:rock roll", "Band C", "Rock & Roll"),
            ("manual:band c:rock and roll", "Band C", "Rock and Roll (Deluxe)"),
            ("manual:band c:rock and roll deluxe", "Band C", "Rock and Roll Deluxe (Remastered)"),
        )
        for order, made in (("ascending", wants), ("descending", wants[::-1])):
            st = self._legacy_by_name(f"chain-{order}.db", *made)
            for _, artist, album in wants:
                with self.subTest(order=order, album=album):
                    self.assertEqual(self._ask(st, artist, album), (False, album), "R4-1: a chained title answered for another")

    def test_two_wants_holding_each_others_new_keys_are_keyed_by_their_titles(self) -> None:
        """ACQ-3 (R4-1): a cycle, made by hand (the old release's keys cannot make one):
        each want holds the other's new key. Each is keyed by its own title."""
        st = self._legacy_by_name(
            "cycle.db",
            ("manual:band c:rock and roll deluxe", "Band C", "Rock & Roll"),
            ("manual:band c:rock and roll", "Band C", "Rock and Roll (Deluxe)"),
        )
        for album in ("Rock & Roll", "Rock and Roll (Deluxe)"):
            with self.subTest(album):
                self.assertEqual(self._ask(st, "Band C", album), (False, album), "R4-1: a title in a cycle answered for another")

    def test_three_spellings_of_one_edition_keep_the_first_made(self) -> None:
        """ACQ-3 (R4-1): three titles share one new key and none holds it: whichever order
        they were made in, the first made keeps it and each other gets an inert key of its
        own, so every spelling reaches the first made."""
        wants = (
            ("manual:band d:don t stop", "Band D", "Don't Stop (Deluxe)"),
            ("manual:band d:dont stop", "Band D", "Dont Stop (Deluxe)"),
            ("manual:band d:don t stop deluxe", "Band D", "Don't Stop Deluxe"),
        )
        for order, made in (("ascending", wants), ("descending", wants[::-1])):
            with self.subTest(order):
                st = self._legacy_by_name(f"three-{order}.db", *made)
                first = self._titled(st, made[0][2])
                for _, artist, album in wants:
                    self.assertEqual(st.wants.want_id_by_key(domain.manual_key(artist, album)), first,
                                     "R4-1: a shared key went to a want other than the first made")

    def test_backfill_keeps_explicit_skips(self) -> None:
        """ACQ-3: a legacy user drop or blocklist skip does not return with its playlist."""
        self._toggle_hunt("pl-off", True)
        self.assertEqual(self._status("alb-drop"), "skipped", "ACQ-3: legacy user drop resurrected")
        self.assertEqual(self._status("alb-blk"), "skipped", "ACQ-3: legacy blocklist skip resurrected")

    def test_legacy_park_on_a_forgotten_playlist_returns_with_it(self) -> None:
        """ACQ-3 (R1-E3): an album parked by a playlist since forgotten waits, idle, and is
        hunted once the playlist is synced and hunted again."""
        self.assertEqual(self._status("alb-gone"), "wanted", "R1-E3: legacy park of a forgotten playlist lost")
        self.assertFalse(self._hunted("alb-gone"), "R1-E3: a forgotten playlist's want is hunted")
        self.st.spotify.upsert_playlist("pl-gone", "Gone", 1)
        self.st.spotify.set_playlist_flag("pl-gone", "hunt", True)
        self.st._conn.execute(
            "INSERT INTO sp_tracks (track_id, title, artist, album, album_id) VALUES ('t9', 'Song', 'F', 'Album F', 'alb-gone')"
        )
        self.st._conn.execute("INSERT INTO sp_playlist_tracks (playlist_id, track_id) VALUES ('pl-gone', 't9')")
        self.st._conn.commit()
        spsync.ingest_playlist_wants(self.cfg, self.st, "pl-gone", "Gone")
        self.assertTrue(self._hunted("alb-gone"), "R1-E3: the returning playlist did not hunt its album")

    def test_backfill_keeps_a_removal_park(self) -> None:
        """ACQ-3: the backfill leaves a removal job's parked wants for that job to restore."""
        self.assertEqual(self.st.want_status.restore_parked("parked by removal job j1"), 1,
                         "ACQ-3: backfill took over a removal job's parked want")
        self.assertEqual(self._status("alb-rm"), "wanted")

    def test_opening_a_migrated_db_needs_no_write_lock(self) -> None:
        """ACQ-3: once migrated, opening the DB does not wait for another writer."""
        reset_schema_cache()
        writer = sqlite3.connect(self.cfg.state_db)
        writer.execute("BEGIN IMMEDIATE")
        try:
            conn = db.open_music_scout_db(self.cfg.state_db, timeout=0.2)
        except sqlite3.OperationalError as exc:
            self.fail(f"ACQ-3: opening a migrated DB waited for the write lock: {exc}")
        else:
            conn.close()
        finally:
            writer.rollback()
            writer.close()

    def test_labels_survive_the_backfill(self) -> None:
        """ACQ-3: a want still shows the label of the source that first wanted it."""
        def label(key: str) -> str:
            return self.st.want_queries.want_row(self.st.wants.want_id_by_key(key))["source"]

        self.assertEqual(label("alb-x"), "playlist:Road Trip")
        self.assertEqual(label("release:rg:rg-2"), "drop")
        self.assertEqual(label("sp-saved"), "saved_albums")

    # --- E5: a one-way upgrade -------------------------------------------------------

    def test_upgrade_backs_up_the_legacy_db_once(self) -> None:
        """ACQ-3 (R1-E5): the upgrade first copies the legacy DB beside it, once."""
        backup = self.cfg.state_db.with_name("music_scout.db.pre-want-sources")
        self.assertTrue(backup.exists(), "R1-E5: no backup of the legacy DB")
        self.assertIn("source", _columns(backup), "R1-E5: the backup is not the legacy DB")
        before = backup.read_bytes()
        self.st.close()
        reset_schema_cache()
        self.st = MusicScoutState(self.cfg.state_db)
        self.assertEqual(backup.read_bytes(), before, "R1-E5: reopening rewrote the backup")

    def test_backup_is_the_legacy_db_before_any_change(self) -> None:
        """ACQ-3 (R1-E5): the backup is taken before the upgrade changes the schema."""
        reference = self.state_dir / "reference.db"
        _legacy_db(reference)
        backup = self.cfg.state_db.with_name("music_scout.db.pre-want-sources")
        self.assertEqual(_schema(backup), _schema(reference), "R1-E5: the backup holds upgraded schema")

    def test_upgrade_never_overwrites_a_backup(self) -> None:
        """ACQ-3 (R1-E5): an existing backup is kept as it is."""
        other = self.state_dir / "other.db"
        _legacy_db(other)
        backup = other.with_name("other.db.pre-want-sources")
        backup.write_bytes(b"kept")
        db.open_music_scout_db(other).close()
        self.assertNotIn("source", _columns(other))
        self.assertEqual(backup.read_bytes(), b"kept", "R1-E5: the upgrade overwrote a backup")

    def test_pruning_backups_keeps_the_upgrade_backup(self) -> None:
        """ACQ-3 (R2-3): pruning old daily and manual backups never deletes the backup the
        upgrade took."""
        backup = self.cfg.state_db.with_name("music_scout.db.pre-want-sources")
        manual = self.cfg.state_db.with_name("music_scout.db.20260101_000000.manual")
        manual.write_bytes(b"old")
        old = time.time() - 365 * 86_400
        for path in (backup, manual):
            os.utime(path, (old, old))
        db.prune_backups(self.state_dir, keep_days=0, keep_min=0)
        self.assertFalse(manual.exists())
        self.assertTrue(backup.exists(), "R2-3: pruning deleted the upgrade backup")

    def test_old_sqlite_stops_the_upgrade_before_any_change(self) -> None:
        """ACQ-3 (R1-E5): on SQLite older than 3.35 the upgrade refuses before touching the DB."""
        other = self.state_dir / "other.db"
        _legacy_db(other)
        before = other.read_bytes()
        with mock.patch.object(sqlite3, "sqlite_version_info", (3, 34, 1)):
            with self.assertRaisesRegex(RuntimeError, r"SQLite ≥ 3\.35 \(found 3\.34\.1\)"):
                db.open_music_scout_db(other)
            fresh = self.state_dir / "fresh.db"
            db.open_music_scout_db(fresh).close()
        self.assertEqual(other.read_bytes(), before, "R1-E5: the refused upgrade changed the DB")
        self.assertFalse(other.with_name("other.db.pre-want-sources").exists())

    # --- E11: one pass over playlist membership -----------------------------------

    def test_backfill_reads_playlist_membership_once(self) -> None:
        """ACQ-3 (R1-E11): the backfill reads playlist membership in one query, not one per want."""
        other = self.state_dir / "other.db"
        _legacy_db(other)
        statements: list[str] = []
        connect = db._connect_rw

        def traced(path, timeout):
            conn = connect(path, timeout)
            conn.set_trace_callback(statements.append)
            return conn

        with mock.patch.object(db, "_connect_rw", side_effect=traced):
            db.open_music_scout_db(other).close()
        reads = [s for s in statements if "sp_playlist_tracks" in s and s.lstrip().upper().startswith("SELECT")]
        self.assertEqual(len(reads), 1, f"R1-E11: {len(reads)} playlist membership queries")


if __name__ == "__main__":
    unittest.main()
