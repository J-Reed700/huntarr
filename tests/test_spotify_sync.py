"""Unit tests for music_scout.spotify, music_scout.spgql, and music_scout.spsync."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import ClassVar
from unittest.mock import MagicMock, patch

import requests

from music_scout.clients import spgql
from music_scout.clients.spotify import (
    SpotifyClient,
    SpotifyError,
    SpotifyRateLimitError,
    _album_from_json,
)
from music_scout.core import spotify_creds
from music_scout.core.config import MusicScoutConfig, clear_config_cache
from music_scout.data.library import library as lib_mod
from music_scout.data.state import MusicScoutState
from music_scout.infra.db import reset_schema_cache
from music_scout.services import spsync
from tests.support.clients import client_cfg


def _make_cfg(tmp: Path, *, want_sources=("saved_albums", "playlists")) -> MusicScoutConfig:
    beets_db = tmp / "musiclibrary.db"
    return MusicScoutConfig(
        spotify_client_id="cid",
        spotify_client_secret="csec",
        spotify_creds_saved=False,
        token_file=tmp / "spotify_token.json",
        want_sources=tuple(want_sources),
        playlist_exclude="",
        slskd_url="http://slskd:5030",
        slskd_api_key="k",
        search_timeout=15,
        max_grabs_per_pass=4,
        min_candidate_ratio=0.8,
        max_candidate_ratio=2.5,
        prefer_lossless=True,
        min_bitrate=192,
        owned_coverage=0.8,
        max_attempts=3,
        search_miss_cap=8,
        peer_ban_strikes=3,
        drop_window_hours=48,
        backoff_seconds=(60, 120),
        grab_stale_seconds=3600,
        prowlarr_url="",
        prowlarr_api_key="",
        prowlarr_fallback=False,
        prowlarr_after_misses=2,
        sync_playlists=True,
        playlist_match_cap=100,
        playlist_prefix="",
        navidrome_url="http://nd:4533",
        navidrome_user="",
        navidrome_pass="",
        webhook_url="",
        notify_min_interval=1800,
        artist_check_hours=24,
        ui_port=0,
        ui_token="",
        apply=False,
        interval=1800,
        beets_db=beets_db,
        navidrome_db=tmp / "navidrome.db",
        audiomuse_url="",
        audiomuse_token="",
        quarantine_dir=tmp / "q",
        state_dir=tmp,
        state_db=tmp / "music_scout.db",
        log_dir=tmp / "logs",
        log_keep_days=7,
        pass_deadline=600,
        docker_sock="",
        beets_container="beets",
        beets_exec_user="abc",
        beets_automation_dir=tmp / "auto",
        music_root=tmp / "merged",
        spotify_proxy="http://proxy:8888",
    )


def _resp(status: int = 200, json_data=None, text: str = "", headers: dict | None = None):
    r = MagicMock(spec=requests.Response)
    r.status_code = status
    r.text = text
    r.headers = headers or {}
    if json_data is ValueError:
        r.json.side_effect = ValueError("bad json")
    else:
        r.json.return_value = json_data
    return r


class TestSpotifyClient(unittest.TestCase):
    def test_proxy_param_totp_retry_and_public_api(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            tok_file = tmp / "spotify_token.json"
            tok_file.write_text(json.dumps({"sp_dc": "cookie123"}), encoding="utf-8")

            with patch.dict(os.environ, {"SPOTIFY_PROXY": "http://env-proxy:1234"}):
                with SpotifyClient("id", "sec", tok_file, cfg=client_cfg()) as sp:
                    self.assertEqual(sp.proxies, {})
                with SpotifyClient("id", "sec", tok_file, cfg=client_cfg(spotify_proxy="http://cfg-proxy:8888")) as sp:
                    self.assertEqual(sp.proxies["https"], "http://cfg-proxy:8888")

                    reasons: list[str] = []
                    totps: list[str] = []

                    def fake_get(url, **kw):
                        reasons.append(kw["params"]["reason"])
                        totps.append(kw["params"]["totp"])
                        if kw["params"]["reason"] == "transport":
                            return _resp(403, text="URL Blocked")
                        return _resp(
                            200,
                            {
                                "accessToken": "web_tok_1",
                                "isAnonymous": False,
                                "accessTokenExpirationTimestampMs": int((time.time() + 3600) * 1000),
                            },
                        )

                    with patch("music_scout.infra.http_client.HttpSession.request", return_value=_resp(200, headers={"Date": "Thu, 01 Jan 1970 00:00:00 GMT"})), \
                         patch("music_scout.infra.http_client.HttpSession.get", side_effect=fake_get):
                        tok = sp.get_access_token()
                    self.assertEqual(tok, "web_tok_1")
                    self.assertEqual(reasons, ["transport", "init"])
                    # TOTP advanced to next 30s window on retry
                    self.assertNotEqual(totps[0], totps[1])

    def test_401_after_429_negative_retry_after_and_no_double_sleep(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            tok_file = tmp / "spotify_token.json"
            tok_file.write_text(json.dumps({"refresh_token": "rt1"}), encoding="utf-8")

            with SpotifyClient("cid", "csec", tok_file, cfg=client_cfg()) as sp:
                sp._access_token = "tok0"
                sp._expires_at = time.monotonic() + 3600

                calls = {"n": 0}

                def fake_get(url, **kw):
                    calls["n"] += 1
                    if calls["n"] == 1:
                        return _resp(429, headers={"Retry-After": "-5"})
                    if calls["n"] == 2:
                        return _resp(401, text="expired")
                    return _resp(200, {"id": "me1"})

                with patch.object(sp._http, "get", side_effect=fake_get), \
                     patch.object(sp, "_refresh", side_effect=lambda: setattr(sp, "_access_token", "tok1") or setattr(sp, "_expires_at", time.monotonic() + 3600)), \
                     patch("music_scout.clients.spotify.time.sleep") as mock_sleep:
                    out = sp.me()
                self.assertEqual(out["id"], "me1")
                # Negative Retry-After clamped cleanly; one pace sleep before 401 retry and one before 200 retry
                self.assertEqual(mock_sleep.call_count, 2)
                self.assertTrue(all(c[0][0] >= 0.0 for c in mock_sleep.call_args_list))

    def test_rate_limit_exhaustion_raises_typed_error_without_final_sleep(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            tok_file = tmp / "spotify_token.json"
            tok_file.write_text(json.dumps({"refresh_token": "rt1"}), encoding="utf-8")

            with SpotifyClient("cid", "csec", tok_file, cfg=client_cfg()) as sp:
                sp._RL_ATTEMPTS = 3
                sp._access_token = "tok0"
                sp._expires_at = time.monotonic() + 3600
                with (
                    patch.object(
                        sp._http,
                        "get",
                        return_value=_resp(429, headers={"Retry-After": "4"}),
                    ),
                    patch("music_scout.clients.spotify.time.sleep") as mock_sleep,
                    self.assertRaises(SpotifyRateLimitError) as ctx,
                ):
                    sp.me()
                self.assertEqual(ctx.exception.retry_after, 4.0)
                # 3 attempts -> sleeps only before attempts 2 and 3 (never after final attempt)
                self.assertEqual(mock_sleep.call_count, 2)

                # Final attempt ending in 401 after 429 must raise SpotifyError, NOT SpotifyRateLimitError
                with (
                    patch.object(
                        sp._http,
                        "get",
                        side_effect=[_resp(429), _resp(429), _resp(401)],
                    ),
                    patch.object(sp, "_refresh"),
                    patch("music_scout.clients.spotify.time.sleep"),
                ):
                    with self.assertRaises(SpotifyError) as err_ctx:
                        sp.me()
                    self.assertNotIsInstance(err_ctx.exception, SpotifyRateLimitError)

    def test_refresh_token_rotation_merges_without_wiping_sp_dc(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            tok_file = tmp / "spotify_token.json"
            tok_file.write_text(
                json.dumps({"sp_dc": "keep_me", "refresh_token": "rt_old"}),
                encoding="utf-8",
            )
            clear_config_cache()
            with SpotifyClient("cid", "csec", tok_file, cfg=client_cfg()) as sp:
                # Force OAuth path by clearing sp_dc in memory return, while file still has sp_dc
                with (
                    patch.object(
                        sp._http,
                        "post",
                        return_value=_resp(
                            200,
                            {
                                "access_token": "acc_new",
                                "expires_in": 3600,
                                "refresh_token": "rt_new",
                            },
                        ),
                    ),
                    patch.object(sp, "_state", return_value={"refresh_token": "rt_old"}),
                ):
                    sp._refresh()
                saved = json.loads(tok_file.read_text(encoding="utf-8"))
                self.assertEqual(saved["sp_dc"], "keep_me")
                self.assertEqual(saved["refresh_token"], "rt_new")
                self.assertEqual(saved["client_id"], "cid", "D-31: a rotated token lost its app")
                self.assertEqual(tok_file.stat().st_mode & 0o777, 0o600)

    def test_null_safe_parsers(self) -> None:
        alb = _album_from_json({"id": "a1", "artists": [None, {"name": "Artist"}], "name": "Alb", "release_date": "2021"})
        self.assertEqual(alb.artist, "Artist")
        self.assertEqual(_album_from_json(None).id, "")

        with tempfile.TemporaryDirectory() as d:
            tok_file = Path(d) / "tok.json"
            with SpotifyClient("cid", "csec", tok_file, cfg=client_cfg()) as sp:
                with patch.object(
                    sp,
                    "_paginate",
                    return_value=[
                        {"track": None},
                        {"track": {"id": "t1", "name": "Song", "artists": [None], "album": None, "duration_ms": 180000}},
                    ],
                ):
                    tracks = sp.playlist_tracks("pl1")
                self.assertEqual(len(tracks), 1)
                self.assertEqual(tracks[0].artist, "")


class RefreshRecordsGrantTests(unittest.TestCase):
    """What a successful OAuth refresh writes to the token file (D-33): the
    app that refreshed, and a rotated token, and a change another writer asks
    for while the refresh is in flight waits for it and survives (Review D-34)."""

    NO_ROTATION: ClassVar[dict[str, object]] = {"access_token": "acc", "expires_in": 3600}
    ROTATION: ClassVar[dict[str, object]] = {**NO_ROTATION, "refresh_token": "R2-this-process"}

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.addCleanup(clear_config_cache)
        self.token_file = Path(self._td.name) / "spotify_token.json"

    def _refresh_while(self, start: dict, other_writer, body: dict) -> dict | None:
        """Refresh with app "cid"; *other_writer*, on another thread, tries to
        change the token file while Spotify is answering. The refresh holds the
        token-file lock, so the writer waits for it and its change lands last.
        Returns the token file afterwards (None if gone)."""
        self.token_file.write_text(json.dumps(start), encoding="utf-8")
        writer = threading.Thread(target=other_writer or (lambda _f: None), args=(self.token_file,))

        def post(*_args, **_kwargs):
            if other_writer is None:
                return _resp(200, body)
            writer.start()
            writer.join(0.3)
            self.assertTrue(writer.is_alive(), "a token write ran in the middle of a refresh")
            return _resp(200, body)

        with SpotifyClient("cid", "csec", self.token_file, cfg=client_cfg()) as sp, \
                patch.object(sp._http, "post", side_effect=post):
            sp._refresh()
        if writer.ident is not None:
            writer.join(10)
        return json.loads(self.token_file.read_text(encoding="utf-8")) if self.token_file.exists() else None

    def test_a_change_made_during_the_refresh_survives_it(self) -> None:
        """D-34: the refresh records its grant only over the token it refreshed."""
        others = {
            "disconnect": (spotify_creds.delete_spotify_token, None),
            "rotated or relinked elsewhere": (
                lambda f: spotify_creds.save_spotify_grant(f, "R1", "cid"),
                {"refresh_token": "R1", "client_id": "cid"},
            ),
        }
        for rotation, body in (("no rotation", self.NO_ROTATION), ("rotation", self.ROTATION)):
            for other, (write, survivor) in others.items():
                with self.subTest(other=other, here=rotation):
                    after = self._refresh_while({"refresh_token": "R0"}, write, body)
                    self.assertEqual(after, survivor, f"D-34: the refresh undid a {other}")

    def test_an_undisturbed_refresh_records_its_app_and_rotation(self) -> None:
        for body, token in ((self.NO_ROTATION, "R0"), (self.ROTATION, "R2-this-process")):
            with self.subTest(token=token):
                after = self._refresh_while({"refresh_token": "R0", "sp_dc": ""}, None, body)
                self.assertEqual(after, {"refresh_token": token, "client_id": "cid", "sp_dc": ""})

    def test_a_failed_refresh_records_nothing(self) -> None:
        """Review D-36: a refresh Spotify refuses proves nothing about the
        token's app, so the file stays exactly as it was. Recording the app
        here would hand a token of unknown app to the wrong one (D-33)."""
        answers = {
            "400 invalid_client": _resp(400, {"error": "invalid_client"}, text='{"error":"invalid_client"}'),
            "200 without access_token": _resp(200, {"expires_in": 3600}),
        }
        for label, answer in answers.items():
            with self.subTest(answer=label):
                self.token_file.write_text(json.dumps({"refresh_token": "rt"}), encoding="utf-8")
                before = self.token_file.read_bytes()
                with SpotifyClient("cid", "csec", self.token_file, cfg=client_cfg()) as sp, \
                        patch.object(sp._http, "post", return_value=answer), \
                        self.assertRaises(SpotifyError):
                    sp._refresh()
                self.assertEqual(self.token_file.read_bytes(), before, f"D-36: a refresh answered {label} recorded a grant")


class TestSpotifyGQL(unittest.TestCase):
    def test_http_200_persisted_query_not_found_self_heals(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            ops_file = tmp / "sp_ops.json"
            ops_file.write_text(json.dumps({
                spgql.OP_LIBRARY: "oldhash",
                spgql.OP_LIKED: "oldhash2",
                spgql.OP_PLAYLIST: "oldhash3",
            }), encoding="utf-8")
            sp = MagicMock(spec=SpotifyClient)
            sp.proxies = {}
            sp.get_access_token.return_value = "tok"

            with spgql.SpotifyGQL(sp, tmp) as gql:
                calls = {"n": 0}

                def fake_post(url, **kw):
                    calls["n"] += 1
                    if calls["n"] == 1:
                        return _resp(200, {"errors": [{"message": "PersistedQueryNotFound"}]})
                    return _resp(200, {"data": {"me": {"libraryV3": {"items": [], "totalCount": 0}}}})

                new_ops = {
                    spgql.OP_LIBRARY: "newhash",
                    spgql.OP_LIKED: "newhash2",
                    spgql.OP_PLAYLIST: "newhash3",
                }
                with patch.object(gql._http, "post", side_effect=fake_post), \
                     patch.object(gql, "_extract_ops", return_value=new_ops) as mock_ext:
                    items, total = gql.library_page("Albums", 0)
                self.assertEqual(items, [])
                self.assertEqual(total, 0)
                mock_ext.assert_called_once()

    def test_library_page_flattens_playlists_and_skips_folder_items(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            sp = MagicMock(spec=SpotifyClient)
            sp.proxies = {}
            sp.get_access_token.return_value = "tok"

            with spgql.SpotifyGQL(sp, tmp) as gql:
                (tmp / "sp_ops.json").write_text(
                    json.dumps({
                        spgql.OP_LIBRARY: "h1",
                        spgql.OP_LIKED: "h2",
                        spgql.OP_PLAYLIST: "h3",
                    }),
                    encoding="utf-8",
                )
                seen_vars: list[dict] = []

                def fake_post(_url, **kw):
                    seen_vars.append(kw["json"]["variables"])
                    return _resp(200, {"data": {"me": {"libraryV3": {"items": [], "totalCount": 0}}}})

                with patch.object(gql._http, "post", side_effect=fake_post):
                    gql.library_page("Playlists", 0)
                    gql.library_page("Albums", 0)
                self.assertTrue(seen_vars[0]["flatten"])
                self.assertFalse(seen_vars[1]["flatten"])

        self.assertIsNone(
            spgql.parse_library_playlist({
                "item": {
                    "_uri": "spotify:user:josh:folder:f1",
                    "data": {"__typename": "Folder", "name": "House"},
                }
            })
        )
        self.assertIsNone(
            spgql.parse_library_playlist({
                "item": {
                    "_uri": "spotify:playlist:p1",
                    "data": {"__typename": "Folder", "name": "Not A Playlist"},
                }
            })
        )
        self.assertEqual(
            spgql.parse_library_playlist({
                "item": {
                    "_uri": "spotify:playlist:p_nested",
                    "data": {
                        "__typename": "Playlist",
                        "name": "Nested Mix",
                        "ownerV2": {"data": {"name": "josh"}},
                        "contents": {"totalCount": 12},
                    },
                }
            }),
            ("p_nested", "Nested Mix", "josh", 12),
        )

    def test_bundle_allowlist_size_cap_and_parsers(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            sp = MagicMock(spec=SpotifyClient)
            sp.proxies = {}
            with spgql.SpotifyGQL(sp, tmp) as gql:
                html = (
                    '<script src="https://evil.example.com/bad.js"></script>'
                    '<script src="https://open.spotifycdn.com/huge.js"></script>'
                    '<script src="https://open.spotifycdn.com/app.js"></script>'
                )
                good_js = (
                    'new a.b("libraryV3","query","' + "a" * 64 + '");'
                    'new a.b("fetchLibraryTracks","query","' + "b" * 64 + '");'
                    'new a.b("fetchPlaylist","query","' + "c" * 64 + '");'
                )

                def fake_get(url, **kw):
                    if url == spgql.OPEN_URL:
                        return _resp(200, text=html)
                    if "evil.example.com" in url:
                        raise AssertionError("untrusted host should not be fetched")
                    if "huge.js" in url:
                        return _resp(200, text="x", headers={"Content-Length": str(20 * 1024 * 1024)})
                    return _resp(200, text=good_js)

                with patch.object(gql._http, "get", side_effect=fake_get):
                    ops = gql._extract_ops()
                self.assertEqual(ops[spgql.OP_LIBRARY], "a" * 64)
                self.assertTrue((tmp / "sp_ops.json").exists())

        # Strict URI filtering + null safety + album_artist/album_total
        self.assertIsNone(spgql.parse_track({"_uri": "spotify:local:foo:bar:1", "data": {"name": "x"}}))
        self.assertIsNone(spgql.parse_track({"_uri": "spotify:episode:ep1", "data": {"name": "pod"}}))
        self.assertIsNone(spgql.parse_track(None))
        parsed = spgql.parse_track({
            "_uri": "spotify:track:t1",
            "data": {
                "name": "Track",
                "artists": {"items": [None, {"profile": {"name": "Track Artist"}}]},
                "albumOfTrack": {
                    "uri": "spotify:album:alb1",
                    "name": "Alb",
                    "artists": {"items": [{"profile": {"name": "Album Artist"}}]},
                    "date": {"isoString": "2023-05-01T00:00:00Z"},
                    "tracks": {"totalCount": 12},
                },
                "trackDuration": {"totalMilliseconds": 200_000},
            },
        })
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["artist"], "Track Artist")
        self.assertEqual(parsed["album_artist"], "Album Artist")
        self.assertEqual(parsed["album_total"], 12)
        self.assertIsNone(spgql.parse_library_playlist(None))
        self.assertIsNone(spgql.parse_library_album({"item": None}))
        self.assertIsNone(spgql.parse_library_artist({"item": {"_uri": "spotify:artist:1", "data": None}}))


class TestSpSync(unittest.TestCase):
    def tearDown(self) -> None:
        lib_mod.invalidate_library_cache()
        reset_schema_cache()

    def test_ensure_job_respects_requested_scope_and_playlist_id(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(Path(d))
            with MusicScoutState(cfg.state_db) as st:
                j1 = spsync.ensure_job(st, "all")
                j1["status"] = "partial"
                spsync._save(st, j1)

                # Different scope starts a new targeted job
                j2 = spsync.ensure_job(st, "playlist", "pl_99")
                self.assertEqual(j2["scope"], "playlist")
                self.assertEqual(j2["playlist_id"], "pl_99")
                self.assertEqual(j2["plan"], ["one_playlist"])

                # Same scope & playlist_id resumes
                j2["status"] = "partial"
                spsync._save(st, j2)
                j3 = spsync.ensure_job(st, "playlist", "pl_99")
                self.assertEqual(j3["gen"], j2["gen"])

    def test_page_done_handles_overreported_total_and_degraded_first_page(self) -> None:
        self.assertTrue(spsync._page_done([], 50, 52, "pl"))
        self.assertTrue(spsync._page_done([], 0, 0, "pl"))
        with self.assertRaises(SpotifyError):
            spsync._page_done([], 0, 10, "pl")

    def test_playlist_tracks_uses_done_ids_not_positional_idx_and_rate_limit_typed(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cfg = _make_cfg(tmp)
            cfg.token_file.write_text(json.dumps({"sp_dc": "cookie"}), encoding="utf-8")

            with MusicScoutState(cfg.state_db) as st:
                st.spotify.upsert_playlist("p1", "Beta", 1)
                st.spotify.upsert_playlist("p2", "Alpha", 1)

            # First run: rate-limit on p2 after completing p1 (or p2 first, then p1 renamed)
            with patch("music_scout.clients.spgql.SpotifyGQL") as mock_gql_cls, \
                 patch.object(lib_mod, "get_cached_library", return_value=None):
                gql = mock_gql_cls.return_value.__enter__.return_value
                gql.pace = 0.8

                def page_side_effect(pid, offset, limit=100):
                    if pid == "p2":
                        return ([{
                            "itemV2": {
                                "_uri": "spotify:track:t2",
                                "data": {
                                    "name": "Song 2",
                                    "artists": {"items": [{"profile": {"name": "Art"}}]},
                                    "albumOfTrack": {"uri": "spotify:album:a2", "name": "Alb2"},
                                    "duration": {"totalMilliseconds": 180_000},
                                },
                            }
                        }], 1)
                    raise SpotifyRateLimitError("429 quota", retry_after=10.0)

                gql.library_page.return_value = (
                    [
                        {
                            "item": {
                                "_uri": "spotify:playlist:p1",
                                "data": {"name": "Beta", "ownerV2": {"data": {"name": "u"}}, "contents": {"totalCount": 1}},
                            }
                        },
                        {
                            "item": {
                                "_uri": "spotify:playlist:p2",
                                "data": {"name": "Alpha", "ownerV2": {"data": {"name": "u"}}, "contents": {"totalCount": 1}},
                            }
                        },
                    ],
                    2,
                )
                gql.playlist_page.side_effect = page_side_effect
                job = spsync.run_sync_job(cfg, scope="playlists", max_requests=10)
                # First playlist in roster ("Alpha" = p2) completed, second ("Beta" = p1) hit rate limit
                self.assertEqual(job["status"], "cooldown")
                self.assertIn("p2", job["cursor"]["done_ids"])

            # Verify ignore_cooldown=True works and non-429 SpotifyError with "rate" word does NOT trigger cooldown
            with patch("music_scout.clients.spgql.SpotifyGQL") as mock_gql_cls, \
                 patch.object(lib_mod, "get_cached_library", return_value=None):
                gql = mock_gql_cls.return_value.__enter__.return_value
                gql.pace = 0.8
                gql.playlist_page.side_effect = SpotifyError("invalid bitrate field")
                job2 = spsync.run_sync_job(
                    cfg, scope="playlists", max_requests=10, ignore_cooldown=True
                )
                self.assertEqual(job2["status"], "error")

    def test_saved_albums_source_and_oauth_only_error(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cfg = _make_cfg(tmp)
            # OAuth refresh token only, no sp_dc -> clear error
            cfg.token_file.write_text(json.dumps({"refresh_token": "rt"}), encoding="utf-8")
            job = spsync.run_sync_job(cfg, scope="albums")
            self.assertEqual(job["status"], "error")
            self.assertIn("sp_dc", job["detail"])

            # With sp_dc -> saved albums use source "saved_albums", None items skipped cleanly
            cfg.token_file.write_text(json.dumps({"sp_dc": "cookie"}), encoding="utf-8")
            with patch("music_scout.clients.spgql.SpotifyGQL") as mock_gql_cls, \
                 patch.object(lib_mod, "get_cached_library", return_value=None):
                gql = mock_gql_cls.return_value.__enter__.return_value
                gql.pace = 0.8
                gql.library_page.return_value = (
                    [
                        None,
                        {
                            "item": {
                                "_uri": "spotify:album:alb1",
                                "data": {
                                    "name": "Dummy",
                                    "artists": {"items": [{"profile": {"name": "Portishead"}}]},
                                    "date": {"isoString": "1994-08-22"},
                                },
                            }
                        },
                    ],
                    1,
                )
                job2 = spsync.run_sync_job(cfg, scope="albums", ignore_cooldown=True)
                self.assertEqual(job2["status"], "done")
            with MusicScoutState(cfg.state_db) as st:
                w = st.wants.want_by_key("alb1")
                self.assertIsNotNone(w)
                self.assertEqual(st.want_queries.want_row(w.id)["source"], "saved_albums")
                ov = spsync.overview(st, cfg)
                self.assertFalse(ov["busy"])

    def test_owned_gate_reflects_live_beets_library_and_lock_busy(self) -> None:
        import sqlite3

        from music_scout.core.lock import hold

        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cfg = _make_cfg(tmp)
            conn = sqlite3.connect(cfg.beets_db)
            conn.executescript(
                "CREATE TABLE albums (id INTEGER PRIMARY KEY, albumartist TEXT, album TEXT, mb_releasegroupid TEXT);"
                "CREATE TABLE items (id INTEGER PRIMARY KEY, album_id INTEGER, disc INTEGER, disctotal INTEGER DEFAULT 1, tracktotal INTEGER, format TEXT);"
                "INSERT INTO albums VALUES (1, 'Portishead', 'Dummy', 'rg-dummy');"
                "INSERT INTO items VALUES (1, 1, 1, 1, 1, 'FLAC');"
            )
            conn.commit()
            conn.close()

            lib_mod.invalidate_library_cache()
            self.assertTrue(spsync._have(cfg, "Portishead", "Dummy", 1))
            self.assertFalse(spsync._have(cfg, "Portishead", "Third", 10))

            with MusicScoutState(cfg.state_db) as st:
                with hold(cfg.state_dir / "sp_sync.lock"):
                    self.assertTrue(spsync.overview(st, cfg)["busy"])
                self.assertFalse(spsync.overview(st, cfg)["busy"])

    def test_playlist_want_uses_album_artist_over_track_artist(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cfg = _make_cfg(tmp)
            cfg.token_file.write_text(json.dumps({"sp_dc": "cookie"}), encoding="utf-8")
            with MusicScoutState(cfg.state_db) as st:
                st.spotify.upsert_playlist("pl_aa", "Collab Mix", 1)
                st.spotify.set_playlist_flag("pl_aa", "hunt", True)

            with patch("music_scout.clients.spgql.SpotifyGQL") as mock_gql_cls, \
                 patch.object(lib_mod, "get_cached_library", return_value=None):
                gql = mock_gql_cls.return_value.__enter__.return_value
                gql.pace = 0.8
                gql.playlist_page.return_value = (
                    [
                        {
                            "itemV2": {
                                "_uri": "spotify:track:tr1",
                                "data": {
                                    "name": "Guest Track",
                                    "artists": {"items": [{"profile": {"name": "Featured Guest"}}]},
                                    "albumOfTrack": {
                                        "uri": "spotify:album:alb_aa",
                                        "name": "Main Album",
                                        "artists": {"items": [{"profile": {"name": "Main Album Artist"}}]},
                                    },
                                    "duration": {"totalMilliseconds": 200_000},
                                },
                            }
                        }
                    ],
                    1,
                )
                job = spsync.run_sync_job(cfg, scope="playlist", playlist_id="pl_aa")
                self.assertEqual(job["status"], "done")

            with MusicScoutState(cfg.state_db) as st:
                w = st.wants.want_by_key("alb_aa")
                self.assertIsNotNone(w)
                self.assertEqual(w.artist, "Main Album Artist")

    def test_start_ui_sync_reset_rebuilds_plan_and_preserves_cooldown_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(Path(d))
            cfg.token_file.write_text(json.dumps({"sp_dc": "cookie"}), encoding="utf-8")
            stale_job = {
                "status": "partial",
                "scope": "all",
                "playlist_id": "",
                "gen": 1000,
                "plan": ["playlist_tracks", "saved_albums", "liked", "artists"],
                "cursor": {"offset": 50},
                "stages": {"playlists": {"ts": 10, "count": 1}},
            }
            with MusicScoutState(cfg.state_db) as st:
                spsync._save(st, dict(stale_job))
                st.events.set_meta(spsync.COOLDOWN_META, str(time.time() + 120))

                # Cooldown blocks reset=True without wiping the resumable cursor.
                res, cool_s = spsync.start_ui_sync(cfg, "all", None, reset=True)
                self.assertEqual(res, spsync.SyncStart.COOLDOWN)
                self.assertGreater(cool_s, 0)
                self.assertEqual(spsync.get_job(st)["plan"], stale_job["plan"])

                # Without reset, ensure_job resumes the partial plan; with reset, it starts from playlists.
                resumed = spsync.ensure_job(st, "all")
                self.assertEqual(resumed["plan"], stale_job["plan"])
                st.events.set_meta(spsync.COOLDOWN_META, "0")

            seen_plans: list[list[str]] = []

            def fake_run(c: MusicScoutConfig, scope: str, pid: str | None, **_kw: object) -> dict:
                with MusicScoutState(c.state_db) as st2:
                    j = spsync.ensure_job(st2, scope, pid)
                    seen_plans.append(list(j["plan"]))
                return {"status": "done"}

            with patch.object(spsync, "run_sync_job", side_effect=fake_run):
                res, _ = spsync.start_ui_sync(cfg, "all", None, reset=True)
                self.assertEqual(res, spsync.SyncStart.STARTED)
                for t in list(threading.enumerate()):
                    if t.name == "sp-sync":
                        t.join(5)
            self.assertEqual(seen_plans, [["playlists", "playlist_tracks", "saved_albums", "liked", "artists"]])

    def test_sp_roster_for_sync_prioritizes_pending_then_oldest_synced(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(Path(d))
            with MusicScoutState(cfg.state_db) as st:
                st.spotify.upsert_playlist("p_new_cached", "Alpha Cached Recent", 10)
                st.spotify.upsert_playlist("p_old_cached", "Zeta Cached Old", 10)
                st.spotify.upsert_playlist("p_pending", "Best of 2026", 0)
                st.spotify.upsert_playlist("p_error", "Errored Mix", 5)
                st.spotify.set_playlist_flag("p_new_cached", "hunt", True)
                st.spotify.set_playlist_flag("p_old_cached", "hunt", True)
                with st.transaction():
                    st.db.execute(
                        "UPDATE playlists SET tracks_state='ok', tracks_synced_ts=2000 WHERE spotify_id='p_new_cached'"
                    )
                    st.db.execute(
                        "UPDATE playlists SET tracks_state='ok', tracks_synced_ts=1000 WHERE spotify_id='p_old_cached'"
                    )
                    st.db.execute(
                        "UPDATE playlists SET tracks_state='error', tracks_synced_ts=500 WHERE spotify_id='p_error'"
                    )
                order = [r["spotify_id"] for r in st.spotify.sp_roster_for_sync()]
            self.assertEqual(order, ["p_pending", "p_error", "p_old_cached", "p_new_cached"])

    def test_start_ui_sync_passes_ui_max_requests_400(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(Path(d))
            cfg.token_file.write_text(json.dumps({"sp_dc": "cookie"}), encoding="utf-8")
            captured: list[int] = []

            def fake_run(_c: MusicScoutConfig, _s: str, _p: str | None, **kw: object) -> dict:
                captured.append(int(kw["max_requests"]))  # type: ignore[call-overload]
                return {"status": "done"}

            with patch.object(spsync, "run_sync_job", side_effect=fake_run):
                res, _ = spsync.start_ui_sync(cfg, "all", None, reset=True)
                self.assertEqual(res, spsync.SyncStart.STARTED)
                for t in list(threading.enumerate()):
                    if t.name == "sp-sync":
                        t.join(5)
            self.assertEqual(spsync.UI_MAX_REQUESTS, 400)
            self.assertEqual(captured, [400])

    def test_single_playlist_sync_preserves_paused_full_sync(self) -> None:
        from music_scout.services import spotify_service

        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.token_file.write_text(json.dumps({"sp_dc": "cookie"}), encoding="utf-8")
            paused_full = {
                "status": "partial",
                "scope": "all",
                "playlist_id": "",
                "gen": 111,
                "plan": ["playlist_tracks", "saved_albums"],
                "cursor": {"done_ids": ["pl_old"]},
                "stages": {"playlists": {"ts": 1000, "count": 2}},
                "pace": 0,
                "requests": 5,
                "new_wants": 1,
                "detail": "",
                "started_ts": 1000,
                "updated_ts": 1005,
            }
            with MusicScoutState(cfg.state_db) as st:
                st.events.set_meta(spsync.JOB_META, json.dumps(paused_full))
                st.spotify.upsert_playlist("pl_old", "Old Mix", 1)
                st.spotify.upsert_playlist("pl_new", "New Mix", 1)

            fake_gql = MagicMock()
            fake_gql.__enter__.return_value = fake_gql
            fake_gql.__exit__.return_value = False
            fake_gql.pace = 1.0
            fake_gql.playlist_page.return_value = (
                [
                    {
                        "id": "tk1",
                        "title": "Song 1",
                        "artist": "Artist 1",
                        "album": "Album 1",
                        "album_id": "al1",
                        "year": 2024,
                        "duration_s": 180,
                        "album_total": 1,
                    }
                ],
                1,
            )

            with (
                patch("music_scout.services.spsync.SpotifyClient", return_value=MagicMock()),
                patch("music_scout.services.spsync.spgql.SpotifyGQL", return_value=fake_gql),
                patch("music_scout.data.library.library.open_library", return_value=None),
            ):
                res = spotify_service.toggle_playlist_and_sync(
                    cfg, "pl_new", "hunt", True
                )
                self.assertIsNotNone(res)
                self.assertTrue(res["sync_started"])
                for t in list(threading.enumerate()):
                    if t.name == "sp-sync":
                        t.join(5)

            with MusicScoutState(cfg.state_db) as st:
                meta = st.spotify.playlist_meta("pl_new")
                self.assertIsNotNone(meta)
                self.assertEqual(meta["tracks_state"], "ok")
                saved = spsync.get_job(st)
                self.assertIsNotNone(saved)
                self.assertEqual(saved["scope"], "all")
                self.assertEqual(saved["status"], "partial")
                self.assertEqual(saved["plan"], ["playlist_tracks", "saved_albums"])
                self.assertEqual(saved["cursor"]["done_ids"], ["pl_new", "pl_old"])

            # Starting a full sync with reset=True clears the paused job cleanly.
            with patch("music_scout.services.spsync.run_sync_job") as m_run:
                res_all, _ = spsync.start_ui_sync(cfg, "all", None, reset=True)
                self.assertEqual(res_all, spsync.SyncStart.STARTED)
                for t in list(threading.enumerate()):
                    if t.name == "sp-sync":
                        t.join(5)
                m_run.assert_called_once()

    def test_interrupted_playlist_sync_crash_recovery_restores_paused_full_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.token_file.write_text(json.dumps({"sp_dc": "cookie"}), encoding="utf-8")
            stashed_full = {
                "status": "partial",
                "scope": "all",
                "playlist_id": "",
                "gen": 222,
                "plan": ["playlist_tracks", "saved_albums"],
                "cursor": {"done_ids": ["pl_old"]},
                "stages": {"playlists": {"ts": 1000, "count": 2}},
                "pace": 0,
                "requests": 7,
                "new_wants": 2,
                "detail": "",
                "started_ts": 1000,
                "updated_ts": 1005,
            }
            crashed_playlist = {
                "status": "running",
                "scope": "playlist",
                "playlist_id": "pl_crashed",
                "gen": 333,
                "plan": ["one_playlist"],
                "cursor": {},
                "stages": stashed_full["stages"],
                "pace": 0,
                "requests": 2,
                "new_wants": 0,
                "detail": "",
                "started_ts": 1010,
                "updated_ts": 1012,
                "resume_job": stashed_full,
            }

            with MusicScoutState(cfg.state_db) as st:
                st.events.set_meta(spsync.JOB_META, json.dumps(crashed_playlist))
                resumed = spsync.ensure_job(st, "all", None)
                self.assertEqual(resumed["scope"], "all")
                self.assertEqual(resumed["status"], "partial")
                self.assertEqual(resumed["plan"], ["playlist_tracks", "saved_albums"])
                self.assertEqual(resumed["requests"], 9)
                self.assertEqual(resumed["cursor"]["done_ids"], ["pl_old"])

            # Resetting another single playlist while a crashed playlist job holds
            # resume_job must still preserve the paused full sync across restart.
            with MusicScoutState(cfg.state_db) as st:
                st.events.set_meta(spsync.JOB_META, json.dumps(crashed_playlist))
            with patch("music_scout.services.spsync.run_sync_job"):
                res, _ = spsync.start_ui_sync(cfg, "playlist", "pl_other", reset=True)
                self.assertEqual(res, spsync.SyncStart.STARTED)
                for t in list(threading.enumerate()):
                    if t.name == "sp-sync":
                        t.join(5)
            with MusicScoutState(cfg.state_db) as st:
                kept = spsync.get_job(st)
                self.assertIsNotNone(kept)
                self.assertEqual(kept["scope"], "all")
                self.assertEqual(kept["status"], "partial")
                self.assertEqual(kept["cursor"]["done_ids"], ["pl_old"])


if __name__ == "__main__":
    unittest.main()
