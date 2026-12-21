"""Focused regression tests for the Music Scout backend audit fixes."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients.slskd_client import SlskdClient
from music_scout.clients.spotify import SpPlaylist
from music_scout.core import spotify_creds
from music_scout.data.library.libquery import albums as libquery_albums
from music_scout.data.library.libquery import stats as libquery_stats
from music_scout.data.state import MusicScoutState
from music_scout.services import pipeline, playlist_sync, recovery, spsync
from music_scout.services.beets import quarantine as beets_quarantine
from music_scout.web import framing
from tests.http_harness import LiveServer
from tests.support.configs import make_cfg


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


class AuditBackendFixesTests(unittest.TestCase):
    def test_json_depth_limit_rejects_deep_nesting_but_allows_quoted_braces(self) -> None:
        deep = b"[" * (framing.MAX_JSON_DEPTH + 5) + b"]" * (framing.MAX_JSON_DEPTH + 5)
        with self.assertRaises(framing.BodyError):
            framing.parse_json(deep)

        quoted = json.dumps({"payload": "[" * 200 + '\\"escaped\\"' + "]" * 200}).encode("utf-8")
        parsed = framing.parse_json(quoted)
        self.assertIn("payload", parsed)

    def test_mutagen_declared_in_manifests(self) -> None:
        root = _repo_root()
        reqs = (root / "requirements.txt").read_text(encoding="utf-8")
        pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
        self.assertRegex(reqs, r"(?m)^mutagen\b")
        self.assertIn('"mutagen', pyproject)

    def test_manual_playlist_survives_roster_sweep_and_resolve_url_triggers_sync(self) -> None:
        pl_obj = SpPlaylist(id="pl_manual", name="Manual Picks", track_count=12)
        client_cm = mock.MagicMock()
        client_cm.__enter__.return_value.playlist_info.return_value = pl_obj

        with (
            mock.patch.dict(
                os.environ,
                {"SPOTIFY_CLIENT_ID": "cid", "SPOTIFY_CLIENT_SECRET": "csec"},
            ),
            LiveServer() as srv,
        ):
            spotify_creds.save_spotify_token(srv.cfg, {"sp_dc": "cookie", "refresh_token": "r"})
            with (
                mock.patch("music_scout.services.link_resolver.spotify.SpotifyClient", return_value=client_cm),
                mock.patch(
                    "music_scout.services.spsync.start_ui_sync",
                    return_value=(spsync.SyncStart.STARTED, 0),
                ) as mock_sync,
            ):
                status, raw = srv.request(
                    "POST",
                    "/api/resolve_url",
                    {"url": "https://open.spotify.com/playlist/pl_manual"},
                )
            out = json.loads(raw)
            self.assertEqual(status, 200, out)
            self.assertEqual(out["kind"], "playlist")
            self.assertEqual(out["playlist_id"], "pl_manual")
            self.assertTrue(out["sync_started"])
            mock_sync.assert_called_once_with(srv.cfg, "playlist", "pl_manual", reset=False)

            with MusicScoutState(srv.cfg.state_db) as st:
                st.spotify.upsert_playlist("pl_lib", "In Library", 5)
                st.spotify.sp_mark_playlist("pl_lib", gen=77, owner="me")
                removed = st.spotify.sp_sweep_playlists(gen=77)
                self.assertEqual(removed, 0)
                pls = {r["spotify_id"]: dict(r) for r in st.spotify.playlists()}
                self.assertIn("pl_manual", pls)
                self.assertIn("pl_lib", pls)
                self.assertEqual(pls["pl_manual"]["hunt"], 0)
                self.assertEqual(pls["pl_manual"]["mirror"], 0)
                self.assertEqual(pls["pl_lib"]["mirror"], 1)

    def test_mirror_playlists_prioritizes_unmirrored_before_existing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = make_cfg(state_dir=root, state_db=root / "music_scout.db")
            with MusicScoutState(cfg.state_db) as st:
                st.events.set_meta("nd_playlists", json.dumps({"Already": "nd-1"}))
                st.spotify.upsert_playlist("p1", "Already", 1)
                st.spotify.sp_upsert_track("t1", "Song One", "Art One", "Alb1", "a1", 2020, 180)
                st.spotify.sp_link_track("p1", "t1", 0, 1)
                st.spotify.sp_playlist_done("p1", gen=1, track_count=1)

                st.spotify.upsert_playlist("p2", "Z Unmirrored New", 1)
                st.spotify.sp_upsert_track("t2", "Song Two", "Art Two", "Alb2", "a2", 2026, 180)
                st.spotify.sp_link_track("p2", "t2", 0, 1)
                st.spotify.sp_playlist_done("p2", gen=1, track_count=1)

                sub = mock.MagicMock()
                sub.playlists_multi.return_value = {"Already": ["nd-1"]}
                sub.search_songs.side_effect = [
                    [{"id": "s2", "title": "Song Two", "artist": "Art Two", "duration": 180}],
                    [{"id": "s1", "title": "Song One", "artist": "Art One", "duration": 180}],
                ]
                sub.create_or_replace.return_value = "nd-new"

                stats = playlist_sync.mirror_playlists(
                    spsync.CachedSpotify(st),
                    sub,
                    st,
                    exclude_re="",
                    prefix="",
                    lookup_cap=1,
                    apply=True,
                    deadline=time.time() + 30,
                    prioritize_unmirrored=True,
                )
                self.assertEqual(stats.lookups, 1)
                sub.create_or_replace.assert_called_once_with("Z Unmirrored New", ["s2"], None)

    def test_playlist_toggle_mirror_on_triggers_background_mirror_and_stage_mirrors(self) -> None:
        with (
            mock.patch.dict(
                os.environ,
                {
                    "NAVIDROME_URL": "http://nd:4533",
                    "NAVIDROME_USER": "admin",
                    "NAVIDROME_PASS": "pw",
                    "MUSIC_SCOUT_SYNC_PLAYLISTS": "1",
                },
            ),
            LiveServer() as srv,
        ):
            with MusicScoutState(srv.cfg.state_db) as st:
                st.spotify.upsert_playlist("pl_cached", "Best of 2026", 1)
                st.spotify.sp_upsert_track("tk1", "Track 1", "Art", "Alb", "al1", 2026, 200)
                st.spotify.sp_link_track("pl_cached", "tk1", 0, 1)
                st.spotify.sp_playlist_done("pl_cached", gen=1, track_count=1)

            with mock.patch(
                "music_scout.services.playlist_sync.start_mirror_playlist", return_value=True
            ) as mock_bg:
                status, raw = srv.request(
                    "POST",
                    "/api/playlist_toggle",
                    {"id": "pl_cached", "field": "mirror", "value": True},
                )
            out = json.loads(raw)
            self.assertEqual(status, 200, out)
            self.assertTrue(out["mirror_started"])
            mock_bg.assert_called_once_with(srv.cfg, "pl_cached")

            fake_gql = mock.MagicMock()
            fake_gql.__enter__.return_value = fake_gql
            fake_gql.playlist_page.return_value = ([], 0)
            fake_gql.pace = 1.0
            fake_sp = mock.MagicMock()
            with (
                MusicScoutState(srv.cfg.state_db) as st,
                mock.patch("music_scout.services.spsync.spgql.SpotifyGQL", return_value=fake_gql),
                mock.patch("music_scout.services.playlist_sync.mirror_one_playlist") as mock_one,
            ):
                job = {
                    "gen": 2,
                    "scope": "playlist",
                    "playlist_id": "pl_cached",
                    "plan": ["one_playlist"],
                    "cursor": {},
                    "stages": {},
                    "requests": 0,
                    "new_wants": 0,
                    "status": "running",
                }
                ctx = spsync._Ctx(
                    srv.cfg, st, fake_sp, fake_gql, job, time.monotonic() + 30, 10
                )
                spsync._stage_one_playlist(ctx)
                mock_one.assert_called_once()

            with mock.patch("music_scout.services.playlist_sync.mirror_one_playlist") as mock_one:
                shadow_cfg = make_cfg(
                    state_dir=srv.cfg.state_dir,
                    state_db=srv.cfg.state_db,
                    navidrome_url="http://nd:4533",
                    navidrome_user="admin",
                    navidrome_pass="pw",
                    sync_playlists=True,
                    apply=False,
                )
                with playlist_sync._MIRROR_LOCK:
                    playlist_sync._MIRRORING_IDS.discard("pl_cached")
                started = playlist_sync.start_mirror_playlist(shadow_cfg, "pl_cached")
                self.assertTrue(started)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not mock_one.called:
                    time.sleep(0.01)
                mock_one.assert_called_once_with(shadow_cfg, "pl_cached", apply=False)

    def test_saved_album_sorts_and_artists_total_and_limit(self) -> None:
        with LiveServer() as srv:
            with MusicScoutState(srv.cfg.state_db) as st, st.transaction():
                st.spotify.sp_upsert_saved_album("al1", "Zebra", "Alpha Name", 2010, 10, gen=1, saved_pos=3)
                st.spotify.sp_upsert_saved_album("al2", "Aaron", "Middle Name", 2025, 10, gen=1, saved_pos=2)
                st.spotify.sp_upsert_saved_album("al3", "Mid", "Zulu Name", 2018, 10, gen=1, saved_pos=1)
                for i in range(320):
                    st.spotify.sp_upsert_artist(f"ar{i:03d}", f"Artist {i:03d}", "rock", gen=1)

            s1, r1 = srv.request("GET", "/api/spotify/saved_albums?sort=year")
            self.assertEqual(s1, 200)
            years = [a["year"] for a in json.loads(r1)["albums"]]
            self.assertEqual(years, [2025, 2018, 2010])

            s2, r2 = srv.request("GET", "/api/spotify/saved_albums?sort=added")
            self.assertEqual(s2, 200)
            ids = [a["album_id"] for a in json.loads(r2)["albums"]]
            self.assertEqual(ids, ["al3", "al2", "al1"])

            # Verify incremental sync placing a brand-new saved album at saved_pos=1 puts it first.
            with MusicScoutState(srv.cfg.state_db) as st, st.transaction():
                st.spotify.sp_upsert_saved_album("al4", "New", "Brand New", 2026, 8, gen=2, saved_pos=1)
                st.spotify.sp_upsert_saved_album("al3", "Mid", "Zulu Name", 2018, 10, gen=2, saved_pos=2)
                st.spotify.sp_upsert_saved_album("al2", "Aaron", "Middle Name", 2025, 10, gen=2, saved_pos=3)
                st.spotify.sp_upsert_saved_album("al1", "Zebra", "Alpha Name", 2010, 10, gen=2, saved_pos=4)

            s2b, r2b = srv.request("GET", "/api/spotify/saved_albums?sort=added")
            self.assertEqual(s2b, 200)
            self.assertEqual([a["album_id"] for a in json.loads(r2b)["albums"]], ["al4", "al3", "al2", "al1"])

            s3, r3 = srv.request("GET", "/api/spotify/artists")
            self.assertEqual(s3, 200)
            d3 = json.loads(r3)
            self.assertEqual(d3["total"], 320)
            self.assertEqual(len(d3["artists"]), 320)

            s4, r4 = srv.request("GET", "/api/spotify/artists?limit=50&offset=10")
            self.assertEqual(s4, 200)
            d4 = json.loads(r4)
            self.assertEqual(d4["total"], 320)
            self.assertEqual(len(d4["artists"]), 50)

    def test_pipeline_reserves_tail_budget_for_sync_and_mirror(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "merged").mkdir()
            (root / "quarantine").mkdir()
            cfg = make_cfg(
                state_dir=root,
                state_db=root / "music_scout.db",
                beets_db=root / "beets.db",
                music_root=root / "merged",
                quarantine_dir=root / "quarantine",
                token_file=root / "sp_token.json",
                spotify_client_id="cid",
                spotify_client_secret="csec",
                slskd_url="http://slskd:5030",
                slskd_api_key="k",
                navidrome_url="http://nd:4533",
                navidrome_user="u",
                navidrome_pass="p",
                sync_playlists=True,
                pass_deadline=1200,
                prowlarr_fallback=False,
            )
            spotify_creds.save_spotify_token(cfg, {"sp_dc": "cookie", "refresh_token": "r"})
            seen_deadlines: list[float] = []

            def fake_hunt(_cfg, _state, _slskd, _prowlarr, _apply, _limit, dl):
                seen_deadlines.append(dl)
                return {"searched": 0, "grabbed": 0, "transport_error": 0}

            slskd_cm = mock.MagicMock()
            slskd_cm.__enter__.return_value.prune_completed.return_value = {
                "searches": 0,
                "transfers": 0,
            }
            seen_artists_deadlines: list[float] = []

            def fake_watch(_cfg, _state, _lib, dl):
                seen_artists_deadlines.append(dl)
                return {"checked": 0}

            with (
                mock.patch("music_scout.services.pipeline.open_library", return_value=mock.MagicMock()),
                mock.patch("music_scout.services.pipeline.reconcile", return_value={"done": 0}),
                mock.patch("music_scout.services.pipeline.apply_play_weights"),
                mock.patch("music_scout.services.pipeline.SlskdClient", return_value=slskd_cm),
                mock.patch("music_scout.services.pipeline.hunt", side_effect=fake_hunt),
                mock.patch("music_scout.services.spsync.needs_sync", return_value=True),
                mock.patch(
                    "music_scout.services.spsync.run_sync_job",
                    return_value={"status": "done", "requests": 1, "new_wants": 0},
                ) as mock_sync,
                mock.patch("music_scout.services.pipeline.watch_artists", side_effect=fake_watch),
                mock.patch("music_scout.services.pipeline.mirror", return_value={"playlists": 1}) as mock_mirror,
                mock.patch("music_scout.services.pipeline.auto_reseed", return_value={}),
            ):
                rc = pipeline.run_pass(cfg)
            self.assertEqual(rc, 0)
            self.assertEqual(len(seen_deadlines), 1)
            self.assertLess(seen_deadlines[0] - time.time(), 1020.0)
            mock_sync.assert_called_once()
            self.assertGreaterEqual(mock_sync.call_args.kwargs["budget_s"], 60.0)
            # watch_artists must reserve mirror_reserve (60s at pass_deadline=1200)
            self.assertLess(seen_artists_deadlines[0] - time.time(), 1160.0)
            mock_mirror.assert_called_once()

            # Verify mid-range pass_deadline=200 still grants >= 60s to spsync when mirror is also enabled
            seen_deadlines.clear()
            short_cfg = make_cfg(
                state_dir=root,
                state_db=root / "music_scout.db",
                beets_db=root / "beets.db",
                music_root=root / "merged",
                quarantine_dir=root / "quarantine",
                token_file=root / "sp_token.json",
                spotify_client_id="cid",
                spotify_client_secret="csec",
                slskd_url="http://slskd:5030",
                slskd_api_key="k",
                navidrome_url="http://nd:4533",
                navidrome_user="u",
                navidrome_pass="p",
                sync_playlists=True,
                pass_deadline=200,
                prowlarr_fallback=False,
            )
            with (
                mock.patch("music_scout.services.pipeline.open_library", return_value=mock.MagicMock()),
                mock.patch("music_scout.services.pipeline.reconcile", return_value={"done": 0}),
                mock.patch("music_scout.services.pipeline.apply_play_weights"),
                mock.patch("music_scout.services.pipeline.SlskdClient", return_value=slskd_cm),
                mock.patch("music_scout.services.pipeline.hunt", side_effect=fake_hunt),
                mock.patch("music_scout.services.spsync.needs_sync", return_value=True),
                mock.patch(
                    "music_scout.services.spsync.run_sync_job",
                    return_value={"status": "done", "requests": 1, "new_wants": 0},
                ) as mock_sync_short,
                mock.patch("music_scout.services.pipeline.watch_artists", return_value={"checked": 0}),
                mock.patch("music_scout.services.pipeline.mirror", return_value={"playlists": 1}),
                mock.patch("music_scout.services.pipeline.auto_reseed", return_value={}),
            ):
                self.assertEqual(pipeline.run_pass(short_cfg), 0)
            self.assertGreaterEqual(mock_sync_short.call_args.kwargs["budget_s"], 60.0)

    def test_slskd_prune_completed_keeps_active_grabbed_and_in_progress(self) -> None:
        cfg = make_cfg()
        with (
            mock.patch.object(SlskdClient, "_req_json") as req_json,
            mock.patch.object(SlskdClient, "_req") as req,
        ):
            req_json.side_effect = [
                [
                    {"id": "s_done", "isComplete": True, "state": "Completed, Errored"},
                    {"id": "s_live", "isComplete": False, "state": "InProgress"},
                ],
                [
                    {
                        "username": "peer1",
                        "directories": [
                            {
                                "directory": "Artist/ActiveAlb",
                                "files": [
                                    {
                                        "id": "f1",
                                        "filename": "Artist/ActiveAlb/01.flac",
                                        "state": "Completed, Succeeded",
                                    },
                                ],
                            },
                            {
                                "directory": "Artist/OldAlb",
                                "files": [
                                    {
                                        "id": "f2",
                                        "filename": "Artist/OldAlb/01.flac",
                                        "state": "Completed, Succeeded",
                                    },
                                    {
                                        "id": "f3",
                                        "filename": "Artist/OldAlb/02.flac",
                                        "state": "Queued, Remotely",
                                    },
                                ],
                            },
                        ],
                    }
                ],
            ]
            with SlskdClient("http://slskd:5030", "k", cfg=cfg) as client:
                out = client.prune_completed(active_dirs={("peer1", "Artist/ActiveAlb")})
        self.assertEqual(out, {"searches": 1, "transfers": 1})
        req.assert_any_call("DELETE", "/searches/s_done")
        req.assert_any_call("DELETE", "/transfers/downloads/peer1/f2?remove=true")
        self.assertEqual(req.call_count, 2)

    def test_libquery_scoped_album_and_quarantine_stale_cache_and_recovery_parallel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            beets_db = root / "musiclibrary.db"
            music_root = root / "merged"
            quarantine = root / "quarantine"
            (music_root / "Art").mkdir(parents=True)
            (quarantine / "music" / "2026-12-10" / "unverified").mkdir(parents=True)
            (quarantine / "music" / "2026-12-10" / "unverified" / "x.flac").write_bytes(b"a")

            con = sqlite3.connect(beets_db)
            con.executescript(
                """
                CREATE TABLE albums (
                    id INTEGER PRIMARY KEY, albumartist TEXT, album TEXT, year INTEGER,
                    genre TEXT, albumtype TEXT, mb_releasegroupid TEXT, mb_albumid TEXT,
                    comp INTEGER, label TEXT, country TEXT, mb_albumartistid TEXT,
                    added REAL, artpath BLOB, albumartist_sort TEXT, albumstatus TEXT,
                    albumdisambig TEXT, catalognum TEXT, original_year INTEGER
                );
                CREATE TABLE items (
                    id INTEGER PRIMARY KEY, album_id INTEGER, disc INTEGER,
                    disctotal INTEGER, tracktotal INTEGER, track INTEGER,
                    title TEXT, artist TEXT, albumartist TEXT, album TEXT,
                    year INTEGER, length REAL, bitrate INTEGER, bitdepth INTEGER,
                    samplerate INTEGER, channels INTEGER, format TEXT, genre TEXT, bpm REAL,
                    initial_key TEXT, mb_trackid TEXT, mb_albumid TEXT,
                    acoustid_id TEXT, path BLOB, added REAL, comments TEXT,
                    lyrics TEXT, mtime REAL
                );
                INSERT INTO albums (id, albumartist, album, year) VALUES (1, 'A', 'Alb', 2020);
                """
            )
            for i in range(1, 81):
                p = music_root / "Art" / f"{i:02d}.flac"
                if i <= 75:
                    p.write_bytes(b"ok")
                con.execute(
                    "INSERT INTO items (id, album_id, disc, disctotal, tracktotal, track, title, artist, albumartist, album, year, length, bitrate, channels, format, path, added, lyrics) "
                    "VALUES (?, 1, 1, 1, 80, ?, ?, 'A', 'A', 'Alb', 2020, 100.0, 900000, 2, 'FLAC', ?, 1.0, '')",
                    (i, i, f"T{i}", f"/merged/Art/{i:02d}.flac".encode()),
                )
            con.commit()
            con.close()

            cfg = make_cfg(
                state_dir=root,
                state_db=root / "music_scout.db",
                beets_db=beets_db,
                music_root=music_root,
                quarantine_dir=quarantine,
                beets_music_root="/merged",
            )
            alb = libquery_albums.album(cfg, 1)
            self.assertIsNotNone(alb)
            self.assertEqual(alb["tracktotal"], 80)

            recovery._SCAN_CACHE.clear()
            rec = recovery.scan(cfg, refresh=True)
            self.assertTrue(rec["trusted"])
            self.assertEqual(rec["items"], 80)
            self.assertEqual(rec["missing"], 5)

            beets_quarantine.cache.clear()
            ck = beets_quarantine._tree_cache_key(cfg)
            tree = beets_quarantine.quarantine_tree(cfg, ttl=120)
            self.assertTrue(tree["ok"])
            self.assertEqual(tree["total"], 1)
            # Backdate fresh entry past ttl=120 (within stale_ttl=3600) to verify SWR serves stale and refreshes in bg
            with beets_quarantine.cache._lock:
                stored_ts, stored_ttl, val = beets_quarantine.cache._d[ck]
                beets_quarantine.cache._d[ck] = (stored_ts - 125.0, stored_ttl, val)
            (quarantine / "music" / "2026-12-10" / "unverified" / "y.flac").write_bytes(b"b")
            stale_tree = beets_quarantine.quarantine_tree(cfg, ttl=120)
            self.assertEqual(stale_tree["total"], 1)
            deadline_swr = time.monotonic() + 2.0
            while time.monotonic() < deadline_swr:
                with beets_quarantine.cache._lock:
                    cur = beets_quarantine.cache._d.get(ck)
                if cur and cur[2]["total"] == 2:
                    break
                time.sleep(0.01)

            # force=True (?refresh=1) must bypass fresh/stale entries and scan synchronously
            forced_tree = beets_quarantine.quarantine_tree(cfg, ttl=120, force=True)
            self.assertEqual(forced_tree["total"], 2)

            # Partial scan results must honor their 5.0s TTL even when caller passes ttl=120
            beets_quarantine.cache.clear()
            partial_res = {
                "ok": True,
                "buckets": [],
                "total": 99,
                "by_reason": {},
                "path": str(quarantine / "music"),
                "all_buckets": 1,
                "partial": True,
            }
            with (
                mock.patch("music_scout.services.beets.quarantine._build_quarantine_tree", return_value=partial_res),
                mock.patch("music_scout.services.beets.quarantine._trigger_bg_tree_refresh"),
            ):
                out_p = beets_quarantine.quarantine_tree(cfg, ttl=120, force=True)
                self.assertTrue(out_p["partial"])
            # Backdate partial entry past stale_ttl so expired partial re-scans synchronously
            with beets_quarantine.cache._lock:
                stored_ts, stored_ttl, val = beets_quarantine.cache._d[ck]
                self.assertEqual(stored_ttl, 5.0)
                beets_quarantine.cache._d[ck] = (stored_ts - 4000.0, stored_ttl, val)
            refreshed = beets_quarantine.quarantine_tree(cfg, ttl=120)
            self.assertEqual(refreshed["total"], 2)
            self.assertFalse(refreshed["partial"])

            libquery_stats._STATS_CACHE.clear()
            pulse = libquery_stats.pulse_counts(cfg)
            self.assertEqual(pulse["items"], 80)


if __name__ == "__main__":
    unittest.main()
