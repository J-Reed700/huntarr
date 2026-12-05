"""Opening a pre-link state DB turns every legacy ``wants.source`` label into stable source links."""
from __future__ import annotations

import dataclasses
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from huntarr import config
from huntarr.db import reset_schema_cache
from huntarr.state import HuntarrState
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

    def test_labels_survive_the_backfill(self) -> None:
        """ACQ-3: a want still reports the label of the source that first wanted it."""
        self.assertEqual(self.st.want_by_key("alb-x").source, "playlist:Road Trip")
        self.assertEqual(self.st.want_by_key("release:rg:rg-2").source, "drop")
        self.assertEqual(self.st.want_by_key("sp-saved").source, "saved_albums")


if __name__ == "__main__":
    unittest.main()
