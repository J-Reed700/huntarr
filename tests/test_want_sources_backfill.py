"""Opening a pre-link state DB turns every legacy ``wants.source`` label into stable source links."""
from __future__ import annotations

import dataclasses
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from huntarr import config, db
from huntarr.db import reset_schema_cache
from huntarr.state import HuntarrState
from huntarr.web import common
from huntarr.web.context import Ctx
from huntarr.web.routes import artists as artists_routes
from huntarr.web.routes import spotify as spotify_routes

_LEGACY = """
CREATE TABLE wants (
    id INTEGER PRIMARY KEY,
    spotify_album_id TEXT UNIQUE NOT NULL,
    artist TEXT NOT NULL,
    album TEXT NOT NULL,
    year INTEGER NOT NULL DEFAULT 0,
    track_count INTEGER,
    source TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'wanted',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_ts INTEGER NOT NULL DEFAULT 0,
    grabbed_ts INTEGER,
    grabbed_username TEXT,
    grabbed_dir TEXT,
    note TEXT NOT NULL DEFAULT '',
    parked_prev_status TEXT NOT NULL DEFAULT '',
    created_ts INTEGER NOT NULL,
    updated_ts INTEGER NOT NULL
);
CREATE TABLE artists (
    mbid TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    followed_ts INTEGER NOT NULL,
    last_check_ts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE playlists (
    spotify_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    track_count INTEGER NOT NULL DEFAULT 0,
    hunt INTEGER NOT NULL DEFAULT 0,
    mirror INTEGER NOT NULL DEFAULT 1,
    last_seen_ts INTEGER NOT NULL
);
CREATE TABLE sp_tracks (
    track_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    album TEXT NOT NULL,
    album_id TEXT NOT NULL DEFAULT '',
    year INTEGER NOT NULL DEFAULT 0,
    duration_s INTEGER NOT NULL DEFAULT 0,
    album_total INTEGER NOT NULL DEFAULT 0,
    liked_gen INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE sp_playlist_tracks (
    playlist_id TEXT NOT NULL,
    track_id TEXT NOT NULL,
    pos INTEGER NOT NULL DEFAULT 0,
    gen INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (playlist_id, track_id)
);
INSERT INTO artists VALUES ('mbid-band', 'Band', 1, 0);
INSERT INTO playlists (spotify_id, name, hunt, last_seen_ts) VALUES
    ('pl-road', 'Road Trip', 1, 1), ('pl-gym', 'Gym', 1, 1),
    ('pl-fav-1', 'Favorites', 1, 1), ('pl-fav-2', 'Favorites', 1, 1);
INSERT INTO sp_tracks (track_id, title, artist, album, album_id) VALUES
    ('t1', 'Song', 'X', 'Album X', 'alb-x'), ('t2', 'Song', 'X', 'Album X', 'alb-x'),
    ('t3', 'Song', 'P', 'Album P', 'alb-p'), ('t4', 'Song', 'Q', 'Album Q', 'alb-q');
INSERT INTO sp_playlist_tracks (playlist_id, track_id) VALUES
    ('pl-road', 't1'), ('pl-gym', 't2'), ('pl-fav-1', 't3'), ('pl-fav-2', 't4');
INSERT INTO wants (spotify_album_id, artist, album, source, created_ts, updated_ts) VALUES
    ('alb-x', 'X', 'Album X', 'playlist:Road Trip', 1, 1),
    ('alb-p', 'P', 'Album P', 'playlist:Favorites', 1, 1),
    ('alb-q', 'Q', 'Album Q', 'playlist:Favorites', 1, 1),
    ('release:rg:rg-1', 'Band', 'Release One', 'release:Band', 1, 1),
    ('release:rg:rg-2', 'Band', 'Fresh Drop', 'drop', 1, 1),
    ('sp-saved', 'Band', 'Saved One', 'saved_albums', 1, 1);
-- Parked by the old code: a playlist with hunt off and a paused upgrade program.
INSERT INTO playlists (spotify_id, name, hunt, last_seen_ts) VALUES ('pl-off', 'Off', 0, 1);
INSERT INTO sp_tracks (track_id, title, artist, album, album_id) VALUES ('t5', 'Song', 'O', 'Album O', 'alb-off');
INSERT INTO sp_playlist_tracks (playlist_id, track_id) VALUES ('pl-off', 't5');
INSERT INTO wants (spotify_album_id, artist, album, source, status, created_ts, updated_ts) VALUES
    ('alb-off', 'O', 'Album O', 'playlist:Off', 'skipped', 1, 1),
    ('upgrade:beets:7', 'U', 'Album U', 'upgrade', 'skipped', 1, 1);
-- Program wants: one done, one parked by the old pause.
INSERT INTO wants (spotify_album_id, artist, album, source, status, created_ts, updated_ts) VALUES
    ('gapfill:beets:1', 'G', 'Album G1', 'gapfill', 'done', 1, 1),
    ('gapfill:beets:2', 'G', 'Album G2', 'gapfill', 'skipped', 1, 1);
-- Explicit skips on the hunt-off playlist, and a park on a playlist since forgotten.
INSERT INTO wants (spotify_album_id, artist, album, source, status, note, created_ts, updated_ts) VALUES
    ('alb-drop', 'D', 'Album D', 'playlist:Off', 'skipped', 'dropped via ui', 1, 1),
    ('alb-blk', 'B', 'Album B', 'playlist:Off', 'skipped', 'blocked', 1, 1),
    ('alb-gone', 'F', 'Album F', 'playlist:Gone', 'skipped', 're-requested', 1, 1);
-- Parked by a removal job that is still running.
INSERT INTO sp_tracks (track_id, title, artist, album, album_id) VALUES ('t6', 'Song', 'R', 'Album R', 'alb-rm');
INSERT INTO sp_playlist_tracks (playlist_id, track_id) VALUES ('pl-off', 't6');
INSERT INTO wants (spotify_album_id, artist, album, source, status, note, parked_prev_status,
                   created_ts, updated_ts) VALUES
    ('alb-rm', 'R', 'Album R', 'playlist:Off', 'skipped', 'parked by removal job j1', 'wanted', 1, 1);
"""


class LegacySourceBackfillTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        state_dir = Path(self._tmp.name)
        with mock.patch.dict(os.environ, {"HUNTARR_STATE_DIR": str(state_dir)}):
            config.clear_config_cache()
            self.cfg = dataclasses.replace(
                config.HuntarrConfig.from_env(), state_db=state_dir / "huntarr.db"
            )
        legacy = sqlite3.connect(self.cfg.state_db)
        legacy.executescript(_LEGACY)
        legacy.close()
        reset_schema_cache()
        self.st = HuntarrState(self.cfg.state_db)
        for p in (
            mock.patch.object(common, "spawn_pass"),
            mock.patch("huntarr.library.get_cached_library", return_value=None),
        ):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        config.clear_config_cache()
        self._tmp.cleanup()

    def _post(self, handler, body: dict) -> None:
        handler(Ctx(mock.Mock(), self.cfg, "POST", "/", {}, body))

    def _status(self, key: str) -> str:
        return self.st.want_by_key(key).status

    def test_legacy_playlist_labels_become_playlist_links(self) -> None:
        """ACQ-3: backfilled wants follow playlists by id, including hunted playlists the
        first-writer-wins label lost, and same-named playlists stay apart."""
        self._post(spotify_routes.playlist_toggle, {"id": "pl-road", "field": "hunt", "value": False})
        self.assertEqual(self._status("alb-x"), "wanted", "ACQ-3: backfill lost the 'Gym' link")
        self._post(spotify_routes.playlist_toggle, {"id": "pl-fav-1", "field": "hunt", "value": False})
        self.assertEqual(self._status("alb-p"), "skipped")
        self.assertEqual(self._status("alb-q"), "wanted", "ACQ-3: backfill merged same-named playlists")

    def test_legacy_release_labels_follow_the_artist(self) -> None:
        """ACQ-3/ACQ-10: backfilled release and drop wants belong to the followed artist."""
        self._post(artists_routes.unfollow, {"id": "mbid-band"})
        self.assertEqual(self._status("release:rg:rg-1"), "skipped", "ACQ-10: release want kept hunting")
        self.assertEqual(self._status("release:rg:rg-2"), "skipped", "ACQ-10: drop want kept hunting")
        self.assertEqual(self._status("sp-saved"), "wanted")

    def test_legacy_parked_wants_resume_with_their_source(self) -> None:
        """ACQ-3: wants the old code parked (hunt off, program paused) still come back when
        their source is turned on again."""
        self._post(spotify_routes.playlist_toggle, {"id": "pl-off", "field": "hunt", "value": True})
        self.assertEqual(self._status("alb-off"), "wanted", "ACQ-3: legacy hunt-off park not resumed")
        self.assertEqual(self.st.resume_source("upgrade"), 1, "ACQ-3: legacy paused program not resumed")

    def test_legacy_paused_program_resumes_beside_done_wants(self) -> None:
        """ACQ-3: a program paused by the old code resumes even though some of its wants
        are done."""
        self.assertEqual(self.st.resume_source("gapfill"), 1, "ACQ-3: legacy paused program not resumed")
        self.assertEqual(self._status("gapfill:beets:1"), "done")

    def test_backfill_keeps_explicit_skips(self) -> None:
        """ACQ-3: a legacy user drop or blocklist skip does not return with its playlist."""
        self._post(spotify_routes.playlist_toggle, {"id": "pl-off", "field": "hunt", "value": True})
        self.assertEqual(self._status("alb-drop"), "skipped", "ACQ-3: legacy user drop resurrected")
        self.assertEqual(self._status("alb-blk"), "skipped", "ACQ-3: legacy blocklist skip resurrected")

    def test_legacy_park_on_a_forgotten_playlist_returns_with_it(self) -> None:
        """ACQ-3: an album parked by a playlist since forgotten comes back when the playlist
        is synced and hunted again."""
        self.st.upsert_want("alb-gone", "F", "Album F", 0, None, "playlist:Gone", source_ref="pl-gone")
        self.assertEqual(self._status("alb-gone"), "wanted", "ACQ-3: legacy park of a forgotten playlist lost")

    def test_backfill_keeps_a_removal_park(self) -> None:
        """ACQ-3: the backfill leaves a removal job's parked wants for that job to restore."""
        self.assertEqual(self.st.restore_parked("parked by removal job j1"), 1,
                         "ACQ-3: backfill took over a removal job's parked want")
        self.assertEqual(self._status("alb-rm"), "wanted")

    def test_opening_a_migrated_db_needs_no_write_lock(self) -> None:
        """ACQ-3: once migrated, opening the DB does not wait for another writer."""
        reset_schema_cache()
        writer = sqlite3.connect(self.cfg.state_db)
        writer.execute("BEGIN IMMEDIATE")
        try:
            conn = db.open_huntarr_db(self.cfg.state_db, timeout=0.2)
        except sqlite3.OperationalError as exc:
            self.fail(f"ACQ-3: opening a migrated DB waited for the write lock: {exc}")
        else:
            conn.close()
        finally:
            writer.rollback()
            writer.close()

    def test_labels_survive_the_backfill(self) -> None:
        """ACQ-3: a want still reports the label of the source that first wanted it."""
        self.assertEqual(self.st.want_by_key("alb-x").source, "playlist:Road Trip")
        self.assertEqual(self.st.want_by_key("release:rg:rg-2").source, "drop")
        self.assertEqual(self.st.want_by_key("sp-saved").source, "saved_albums")


if __name__ == "__main__":
    unittest.main()
