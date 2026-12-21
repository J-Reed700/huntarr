"""Every "open wants" count agrees on what open means."""
from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.core import config, domain
from music_scout.data.audit import RefusalTally
from music_scout.data.state import MusicScoutState
from music_scout.infra.db import reset_schema_cache
from music_scout.infra.throttle import Throttle
from music_scout.services import reconcile, spotify_views
from music_scout.web.context import Ctx
from music_scout.web.routes import core as core_routes
from music_scout.web.routes import spotify as spotify_routes
from tests.support.configs import make_cfg
from tests.support.mountinfo import ROOT_ONLY_MOUNTINFO

CFG = make_cfg()  # no artist blocklist


class OpenWantsDefinitionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.st = MusicScoutState(Path(self._tmp.name) / "music_scout.db")
        for status in ("wanted", "grabbed", "exhausted", "skipped", "done"):
            key = f"k-{status}"
            self.st.wants.upsert_want(key, "Artist", f"Album {status}", 2020, 10, "manual", cfg=CFG)
            self.st._conn.execute("UPDATE wants SET status=? WHERE spotify_album_id=?", (status, key))
        self.st._conn.commit()

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        self._tmp.cleanup()

    def test_artist_list_and_artist_detail_count_the_same_wants(self) -> None:
        """WANT-OPEN: /api/artists (open_wants_by_artist) and the library artist detail
        (open_wants_count_for_artists) must report the same open_wants."""
        by_artist = self.st.want_queries.open_wants_by_artist().get("Artist", 0)
        detail = self.st.want_queries.open_wants_count_for_artists(["Artist"])
        self.assertEqual(by_artist, detail, "WANT-OPEN: artist list and artist detail disagree")
        self.assertEqual(detail, 3, "WANT-OPEN: open = wanted + grabbed + exhausted")

    def test_reconcile_exhausts_an_invalid_upgrade_key_once(self) -> None:
        """WANT-OPEN: reconcile now sees exhausted wants; it must not re-exhaust (and
        re-report) one every pass."""
        self.st.wants.upsert_want("upgrade:beets:abc", "Artist", "Broken", 2020, 10, "upgrade", cfg=CFG)
        lib = mock.MagicMock()
        lib.lookup_owned.return_value.owned = False
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": self._tmp.name}):
            config.clear_config_cache()
            cfg = config.MusicScoutConfig.from_env()
        self.addCleanup(config.clear_config_cache)
        first = reconcile.reconcile(cfg, self.st, lib, None, now=time.time())
        again = reconcile.reconcile(cfg, self.st, lib, None, now=time.time())
        self.assertEqual(first["exhausted"], 1)
        self.assertEqual(again["exhausted"], 0, "WANT-OPEN: an exhausted want was exhausted again")

    def test_all_open_uses_the_same_definition(self) -> None:
        """WANT-OPEN: the repo's all_open() returns exactly the wants the artist counts call open."""
        statuses = sorted(w.status for w in self.st.want_queries.all_open())
        self.assertEqual(statuses, ["exhausted", "grabbed", "wanted"], "WANT-OPEN: all_open disagrees")

    def test_spotify_views_call_the_same_wants_open(self) -> None:
        """WANT-OPEN (R1-E9): the Spotify playlist filters use the one open definition."""
        rows = [{"owned": False, "want": {"status": s}} for s in domain.WANT_STATUSES]
        wanted = sorted(r["want"]["status"] for r in spotify_views.filter_rows(rows, "wanted"))
        missing = sorted(r["want"]["status"] for r in spotify_views.filter_rows(rows, "missing"))
        self.assertEqual(wanted, sorted(domain.OPEN_STATUSES), "R1-E9: the 'wanted' filter disagrees on open")
        self.assertEqual(missing, ["done", "skipped"], "R1-E9: the 'missing' filter disagrees on open")

    def test_playlist_summary_counts_the_open_wants(self) -> None:
        """WANT-OPEN (R2-3): a playlist's wanted counts use the one open definition."""
        self.st.spotify.upsert_playlist("pl-1", "Mix", len(domain.WANT_STATUSES))
        for pos, status in enumerate(domain.WANT_STATUSES):
            self.st._conn.execute(
                "INSERT INTO sp_tracks (track_id, title, artist, album, album_id, year, album_total)"
                " VALUES (?,?,?,?,?,?,?)",
                (f"t-{status}", "Song", "Artist", f"Album {status}", f"k-{status}", 2020, 10),
            )
            self.st._conn.execute(
                "INSERT INTO sp_playlist_tracks (playlist_id, track_id, pos) VALUES (?,?,?)",
                ("pl-1", f"t-{status}", pos),
            )
        self.st._conn.commit()
        ctx = Ctx(mock.Mock(), self._cfg(), "GET", "/api/spotify/playlist_tracks", {"id": ["pl-1"]}, {}, throttle=Throttle(), refusals=RefusalTally())
        with mock.patch("music_scout.data.library.library.get_cached_library", return_value=None):
            summary = json.loads(spotify_routes.playlist_tracks(ctx).body)["summary"]
        open_count = len(domain.OPEN_STATUSES)
        self.assertEqual(summary["wanted"], open_count, "R2-3: the playlist's wanted tracks disagree on open")
        self.assertEqual(summary["albums_wanted"], open_count, "R2-3: the playlist's wanted albums disagree on open")

    def _cfg(self) -> config.MusicScoutConfig:
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": self._tmp.name}):
            config.clear_config_cache()
            cfg = config.MusicScoutConfig.from_env()
        self.addCleanup(config.clear_config_cache)
        return dataclasses.replace(cfg, mountinfo=ROOT_ONLY_MOUNTINFO)

    def test_status_api_publishes_the_open_statuses(self) -> None:
        """WANT-OPEN (R1-E9): the frontend reads what open means from /api/status."""
        ctx = Ctx(mock.Mock(), self._cfg(), "GET", "/api/status", {}, {}, throttle=Throttle(), refusals=RefusalTally())
        ctx.user = None
        body = json.loads(core_routes.status(ctx).body)
        self.assertEqual(body.get("open_statuses"), list(domain.OPEN_STATUSES), "R1-E9: /api/status lacks open_statuses")

    def test_cli_status_lists_open_wants_only(self) -> None:
        """WANT-OPEN (R1-E9): `music-scout status` lists the wants still to be acquired
        (wanted, grabbed, exhausted), not dropped or finished ones."""
        statuses = sorted(r["status"] for r in self.st.want_queries.recent_open(limit=40))
        self.assertEqual(statuses, sorted(domain.OPEN_STATUSES), "R1-E9: recent_open disagrees on open")


if __name__ == "__main__":
    unittest.main()
