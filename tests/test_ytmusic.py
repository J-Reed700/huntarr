"""Unit tests for YouTube Music Tier-3 fallback (cookies, scoring, probe, download, pipeline guardrails)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients.ytmusic import (
    account as ytmusic_account,
)
from music_scout.clients.ytmusic import (
    cookies as ytmusic_cookies,
)
from music_scout.clients.ytmusic import (
    download as ytmusic_download,
)
from music_scout.clients.ytmusic import (
    errors as ytmusic_errors,
)
from music_scout.clients.ytmusic import (
    search as ytmusic_search,
)
from music_scout.core.config import MusicScoutConfig
from music_scout.data.state import MusicScoutState
from music_scout.services import hunting, pipeline


def _make_cfg(tmp: Path, *, fallback: bool = True, drop_dir: Path | None = None) -> MusicScoutConfig:
    with mock.patch.dict(
        os.environ,
        {
            "MUSIC_SCOUT_STATE_DIR": str(tmp),
            "MUSIC_SCOUT_YTMUSIC_FALLBACK": "1" if fallback else "0",
            "MUSIC_SCOUT_YTMUSIC_AFTER_MISSES": "4",
            "MUSIC_SCOUT_YTMUSIC_MAX_PER_PASS": "2",
            "MUSIC_SCOUT_YTMUSIC_DROP_DIR": str(drop_dir) if drop_dir else "",
            "MUSIC_SCOUT_YTMUSIC_SLEEP_SECONDS": "0",
        },
        clear=True,
    ):
        return MusicScoutConfig.from_env()


class _FakeYtm:
    def __init__(self, search_results: dict[str, list[dict]], albums: dict[str, dict]):
        self._search = search_results
        self._albums = albums

    def search(self, query: str, filter: str = "albums", limit: int = 8):
        return self._search.get(filter, [])

    def get_album(self, browse_id: str):
        return self._albums.get(browse_id, {})


class YtMusicTests(unittest.TestCase):
    def test_parse_and_save_cookies_netscape_and_header_with_0600_perms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "yt_cookies.txt"
            # 1. Netscape cookies.txt format
            netscape = (
                "# Netscape HTTP Cookie File\n"
                ".youtube.com\tTRUE\t/\tTRUE\t2000000000\tSAPISID\tsecret_sapisid_value\n"
                ".example.com\tTRUE\t/\tFALSE\t2000000000\tOTHER\tignored\n"
            )
            st = ytmusic_cookies.save_cookies(p, netscape)
            self.assertTrue(st["connected"])
            self.assertEqual(st["cookie_count"], 1)
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
            self.assertNotIn("example.com", p.read_text(encoding="utf-8"))
            # Status never leaks raw values
            self.assertNotIn("secret_sapisid_value", json.dumps(st))

            # 2. Raw DevTools Cookie: header format
            hdr = "Cookie: VISITOR_INFO1_LIVE=abc; __Secure-3PAPISID=xyz987; LOGIN_INFO=tok123"
            st2 = ytmusic_cookies.save_cookies(p, hdr)
            self.assertTrue(st2["connected"])
            self.assertEqual(st2["cookie_count"], 3)
            self.assertIn(".youtube.com\tTRUE\t/\tTRUE\t", p.read_text(encoding="utf-8"))

            # 3. Missing auth cookies rejected
            with self.assertRaises(ValueError):
                ytmusic_cookies.parse_cookies_input("VISITOR_INFO1_LIVE=abc; PREF=f4=4000000")

            ytmusic_cookies.delete_cookies(p)
            self.assertFalse(ytmusic_cookies.cookies_status(p)["connected"])

    def test_score_album_match_and_junk_rejection(self) -> None:
        exact = ytmusic_search.score_album_match(
            "LustSickPuppy",
            "SHAKER",
            ("LustSickPuppy",),
            "SHAKER",
            want_year=2025,
            cand_year=2025,
            expected_tracks=1,
            cand_tracks=1,
        )
        self.assertGreaterEqual(exact, 95.0)

        # Rejects karaoke / slowed+reverb / wrong artist / bad track ratio
        self.assertEqual(
            ytmusic_search.score_album_match("Ashnikko", "DEMIDEVIL", ("Ashnikko",), "DEMIDEVIL (Slowed + Reverb)"),
            0.0,
        )
        self.assertEqual(
            ytmusic_search.score_album_match("Ashnikko", "DEMIDEVIL", ("Karaoke Stars",), "DEMIDEVIL"),
            0.0,
        )
        self.assertEqual(
            ytmusic_search.score_album_match("Eidola", "Eviscerate", ("Eidola",), "Eviscerate", expected_tracks=13, cand_tracks=1),
            0.0,
        )

    def test_search_albums_returns_verified_official_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            fake = _FakeYtm(
                search_results={
                    "albums": [
                        {
                            "browseId": "MPREb_good",
                            "title": "Damballah",
                            "artists": [{"name": "Eidola"}],
                            "year": "2025",
                            "thumbnails": [{"url": "https://img/thumb.jpg"}],
                        },
                        {
                            "browseId": "MPREb_junk",
                            "title": "Damballah (Karaoke Tribute)",
                            "artists": [{"name": "Eidola"}],
                            "year": "2025",
                        },
                    ],
                    "songs": [
                        {
                            "title": "SHAKER",
                            "artists": [{"name": "LustSickPuppy"}],
                            "album": {"name": "SHAKER", "id": "MPREb_shaker"},
                        }
                    ],
                },
                albums={
                    "MPREb_good": {
                        "title": "Damballah",
                        "artists": [{"name": "Eidola"}],
                        "year": "2025",
                        "audioPlaylistId": "OLAK5uy_test123456",
                        "trackCount": 2,
                        "type": "Single",
                        "tracks": [{"title": "Damballah"}, {"title": "Intro"}],
                    },
                    "MPREb_shaker": {
                        "title": "SHAKER",
                        "artists": [{"name": "LustSickPuppy"}],
                        "year": "2026",
                        "audioPlaylistId": "OLAK5uy_shaker999",
                        "trackCount": 1,
                        "type": "Single",
                        "tracks": [{"title": "SHAKER"}],
                    },
                },
            )
            cands = ytmusic_search.search_albums(cfg, "Eidola", "Damballah", year=2025, expected_tracks=2, ytm_client=fake)
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0].playlist_id, "OLAK5uy_test123456")
            self.assertEqual(cands[0].track_count, 2)
            self.assertEqual(cands[0].tracks, ("Damballah", "Intro"))

            # Songs fallback resolves official single browseId cleanly
            cands2 = ytmusic_search.search_albums(cfg, "LustSickPuppy", "SHAKER", ytm_client=fake)
            self.assertEqual(len(cands2), 1)
            self.assertEqual(cands2[0].playlist_id, "OLAK5uy_shaker999")

    def test_probe_account_detects_premium_format_141_and_free_tier(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            prem_payload = json.dumps({
                "formats": [
                    {"format_id": "140", "vcodec": "none", "acodec": "mp4a.40.2", "ext": "m4a", "abr": 128},
                    {"format_id": "141", "vcodec": "none", "acodec": "mp4a.40.2", "ext": "m4a", "abr": 256},
                    {"format_id": "251", "vcodec": "none", "acodec": "opus", "ext": "webm", "abr": 160},
                ]
            })
            free_payload = json.dumps({
                "formats": [
                    {"format_id": "140", "vcodec": "none", "acodec": "mp4a.40.2", "ext": "m4a", "abr": 128},
                    {"format_id": "251", "vcodec": "none", "acodec": "opus", "ext": "webm", "abr": 160},
                ]
            })
            with mock.patch("music_scout.clients.ytmusic.ytdlp.ytdlp_available", return_value=True):
                with mock.patch(
                    "music_scout.clients.ytmusic.ytdlp.run_ytdlp",
                    return_value=subprocess.CompletedProcess(["yt-dlp"], 0, stdout=prem_payload, stderr=""),
                ):
                    r_prem = ytmusic_account.probe_account(cfg)
                    self.assertTrue(r_prem["ok"])
                    self.assertTrue(r_prem["premium"])
                    self.assertEqual(r_prem["best_format_id"], "141")

                with mock.patch(
                    "music_scout.clients.ytmusic.ytdlp.run_ytdlp",
                    return_value=subprocess.CompletedProcess(["yt-dlp"], 0, stdout=free_payload, stderr=""),
                ):
                    r_free = ytmusic_account.probe_account(cfg)
                    self.assertTrue(r_free["ok"])
                    self.assertFalse(r_free["premium"])
                    self.assertEqual(r_free["best_format_id"], "251")

    def test_download_album_stages_atomically_and_cleans_up_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            drop = tmp / "incoming"
            drop.mkdir()
            cfg = _make_cfg(tmp, drop_dir=drop)
            cand = ytmusic_search.YtAlbumCandidate(
                browse_id="MPREb_1",
                playlist_id="OLAK5uy_abc12345",
                title="SHAKER",
                credits=("LustSickPuppy",),
                year=2025,
                track_count=1,
                kind="single",
                url="https://music.youtube.com/playlist?list=OLAK5uy_abc12345",
                score=98.0,
            )

            def fake_run_ok(_cfg, args, **kwargs):
                out_tmpl = args[args.index("-o") + 1]
                staging = Path(out_tmpl).parent
                self.assertTrue(staging.name.startswith(".music_scout_yt_"))
                track = staging / "01 - SHAKER.m4a"
                track.write_bytes(b"fake-m4a")
                return subprocess.CompletedProcess(
                    ["yt-dlp", *args], 0, stdout=f"141\t256\tm4a\t{track}\n", stderr=""
                )

            with mock.patch("music_scout.clients.ytmusic.ytdlp.ytdlp_available", return_value=True):
                with mock.patch("music_scout.clients.ytmusic.ytdlp.run_ytdlp", side_effect=fake_run_ok):
                    res = ytmusic_download.download_album(cfg, cand)
                    self.assertTrue(res.premium_audio)
                    self.assertEqual(res.track_count, 1)
                    self.assertTrue(Path(res.dir_path).is_dir())
                    self.assertTrue((Path(res.dir_path) / "01 - SHAKER.m4a").is_file())
                    # No leftover hidden staging dirs
                    self.assertEqual(list(drop.glob(".music_scout_yt_*")), [])

                # Failure path cleans up staging directory
                with mock.patch(
                    "music_scout.clients.ytmusic.ytdlp.run_ytdlp",
                    return_value=subprocess.CompletedProcess(["yt-dlp"], 1, stdout="", stderr="ERROR: boom"),
                ):
                    with self.assertRaises(ytmusic_errors.YtMusicError):
                        ytmusic_download.download_album(cfg, cand)
                    self.assertEqual(list(drop.glob(".music_scout_yt_*")), [])

    def test_pipeline_ytmusic_fallback_blocks_upgrades_and_honors_shadow_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            drop = tmp / "incoming"
            drop.mkdir()
            cfg = _make_cfg(tmp, fallback=True, drop_dir=drop)
            with MusicScoutState(cfg.state_db) as st:
                st.wants.upsert_want("upgrade:1", "Artist", "Album", 2020, 10, "upgrade", cfg=cfg)
                st.spotify.upsert_playlist("pl-rr", "Release Radar", 1)
                st.spotify.set_playlist_flag("pl-rr", "hunt", True)
                st.wants.upsert_want(
                    "sp:alb:1", "Eidola", "Damballah", 2025, 2, "playlist:Release Radar", source_ref="pl-rr",
                    cfg=cfg
                )
                upg_want = st.wants.want_by_key("upgrade:1")
                pl_want = st.wants.want_by_key("sp:alb:1")
                assert upg_want is not None and pl_want is not None
                pl_id = pl_want.id

                # 1. Lossless upgrade MUST never use YouTube Music
                self.assertIsNone(hunting._ytmusic_fallback(cfg, st, upg_want, apply=True, tried=set(), deadline=time.time() + 3600))

                cand = ytmusic_search.YtAlbumCandidate(
                    browse_id="MPREb_1",
                    playlist_id="OLAK5uy_eidola01",
                    title="Damballah",
                    credits=("Eidola",),
                    year=2025,
                    track_count=2,
                    kind="single",
                    url="https://music.youtube.com/playlist?list=OLAK5uy_eidola01",
                    score=96.0,
                )
                with mock.patch("music_scout.clients.ytmusic.search.search_albums", return_value=[cand]):
                    # 2. Shadow mode returns would_grab and never calls download_album
                    with mock.patch("music_scout.clients.ytmusic.download.download_album") as dl_mock:
                        out = hunting._ytmusic_fallback(cfg, st, pl_want, apply=False, tried=set(), deadline=time.time() + 3600)
                        self.assertEqual(out, "would_grab")
                        dl_mock.assert_not_called()

                    # 3. Live mode downloads & marks want grabbed under peer="ytmusic"
                    fake_res = ytmusic_download.YtGrabResult(
                        playlist_id=cand.playlist_id,
                        artist="Eidola",
                        album="Damballah",
                        dir_path=str(drop / "Eidola - Damballah (2025) [YTMusic]"),
                        track_count=2,
                        files=("01 - Damballah.m4a", "02 - Intro.m4a"),
                        premium_audio=True,
                        format_note="256k AAC (Premium format 141)",
                    )
                    with mock.patch("music_scout.clients.ytmusic.download.download_album", return_value=fake_res):
                        out2 = hunting._ytmusic_fallback(cfg, st, pl_want, apply=True, tried=set(), deadline=time.time() + 3600)
                        self.assertEqual(out2, "grabbed")
                        refreshed = st.want_queries.want_row(pl_id)
                        assert refreshed is not None
                        self.assertEqual(refreshed["status"], "grabbed")
                        self.assertEqual(refreshed["grabbed_username"], "ytmusic")
                        self.assertEqual(
                            refreshed["grabbed_dir"],
                            f"{cand.playlist_id}/{os.path.basename(fake_res.dir_path)}",
                        )

    def test_ytmusic_non_soulseek_isolation_quarantine_and_autoban_immunity(self) -> None:
        from music_scout.core import domain

        self.assertTrue(domain.is_external_grab("ytmusic"))
        self.assertTrue(domain.is_external_grab("prowlarr:RED"))
        self.assertFalse(domain.is_external_grab("soulseek_peer"))

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            drop = tmp / "incoming"
            drop.mkdir()
            qdir = tmp / "quarantine"
            folder_name = "Eidola - Damballah (2025) [YTMusic]"
            (qdir / "music" / "2026-12-03" / "unverified" / folder_name).mkdir(parents=True)
            with mock.patch.dict(
                os.environ,
                {
                    "MUSIC_SCOUT_STATE_DIR": str(tmp),
                    "MUSIC_SCOUT_QUARANTINE_DIR": str(qdir),
                    "MUSIC_SCOUT_YTMUSIC_DROP_DIR": str(drop),
                    "MUSIC_SCOUT_GRAB_STALE_SECONDS": "3600",
                    "MUSIC_SCOUT_MAX_ATTEMPTS": "3",
                },
                clear=True,
            ):
                cfg = MusicScoutConfig.from_env()

            with MusicScoutState(cfg.state_db) as st:
                # 1. PeersRepo ignores "ytmusic" completely for grabs, outcomes, and autoban
                st.peers.record_peer_grab("ytmusic")
                st.peers.record_peer_outcome("ytmusic", False)
                st.peers.record_peer_outcome("ytmusic", False)
                st.peers.record_peer_outcome("ytmusic", False)
                self.assertEqual(st.peers.peer_stat_rows(), [])
                self.assertEqual(st.peers.peers_to_autoban(1), [])

                # Even if a legacy DB row exists for "ytmusic", peers_to_autoban must NEVER return it
                st._conn.execute(
                    "INSERT INTO peer_stats (username, grabs, completed, failed, last_ts)"
                    " VALUES ('ytmusic', 5, 0, 5, 1000)"
                )
                st._conn.commit()
                self.assertEqual(st.peers.peers_to_autoban(3), [])

                # 2. Stale "ytmusic" grab in reconcile():
                #    - NEVER calls slskd.cancel_dir()
                #    - DOES detect beets quarantine via folder basename
                st.wants.upsert_want("sp:alb:q", "Eidola", "Damballah", 2025, 2, "saved_albums", cfg=cfg)
                w = st.wants.want_by_key("sp:alb:q")
                assert w is not None
                st.grabs.mark_grabbed(w.id, "ytmusic", f"OLAK5uy_eidola01/{folder_name}")
                st._conn.execute("UPDATE wants SET grabbed_ts=1000 WHERE id=?", (w.id,))
                st._conn.commit()

                fake_lib = mock.MagicMock()
                fake_lib.lookup_owned.return_value = mock.MagicMock(owned=False)
                fake_slskd = mock.MagicMock()
                fake_slskd.download_states.return_value = {}

                stats = pipeline.reconcile(cfg, st, fake_lib, fake_slskd, now=10_000.0)
                fake_slskd.cancel_dir.assert_not_called()
                self.assertEqual(stats["quarantined"], 1)
                self.assertEqual(stats["reverted"], 1)
                evts = st.events.want_events("Eidola", "Damballah")
                self.assertTrue(any(e["kind"] == "import_failed" for e in evts))

    def test_hunt_skips_ytmusic_search_when_ytdlp_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            drop = tmp / "incoming"
            drop.mkdir()
            cfg = _make_cfg(tmp, fallback=True, drop_dir=drop)
            with MusicScoutState(cfg.state_db) as st:
                st.wants.upsert_want("sp:alb:2", "Artist", "Album", 2024, 5, "saved_albums", cfg=cfg)
                w = st.wants.want_by_key("sp:alb:2")
                assert w is not None
                # Put want at 4 misses so search_misses + 1 >= ytmusic_after_misses (4)
                st._conn.execute("UPDATE wants SET search_misses=4 WHERE id=?", (w.id,))
                st._conn.commit()

                fake_slskd = mock.MagicMock()
                fake_slskd.search.return_value = []

                with mock.patch("music_scout.clients.ytmusic.ytdlp.ytdlp_available", return_value=False), \
                     mock.patch("music_scout.clients.ytmusic.search.search_albums") as mock_search:
                    stats = pipeline.hunt(
                        cfg, st, fake_slskd, None, apply=True, limit=2, deadline=9e12
                    )
                mock_search.assert_not_called()
                self.assertEqual(stats["ytmusic"], 0)
                self.assertEqual(st.grabs.tried_candidates(w.id), set())

    def test_save_cookies_uses_lock_and_make_client_uses_timeout_session(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "yt_cookies.txt"
            hdr = "Cookie: SAPISID=abc123; LOGIN_INFO=xyz"
            with mock.patch("music_scout.clients.ytmusic.cookies.lock.hold", wraps=ytmusic_cookies.lock.hold) as m_hold:
                st = ytmusic_cookies.save_cookies(p, hdr)
            m_hold.assert_called_once()
            self.assertTrue(st["connected"])
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)

            cfg = _make_cfg(Path(td))
            captured: dict = {}

            class _FakeYTMusicCls:
                def __init__(self, *, requests_session=None):
                    captured["session"] = requests_session

            with mock.patch.dict("sys.modules", {"ytmusicapi": mock.MagicMock(YTMusic=_FakeYTMusicCls)}):
                ytmusic_search._make_ytm_client(cfg)
            sess = captured["session"]
            self.assertIsNotNone(sess)
            self.assertEqual(getattr(sess, "_default_timeout", None), 20.0)


if __name__ == "__main__":
    unittest.main()
