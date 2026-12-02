"""Unit tests for YouTube Music Tier-3 fallback (cookies, scoring, probe, download, pipeline guardrails)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from huntarr import pipeline, ytmusic
from huntarr.config import HuntarrConfig
from huntarr.state import HuntarrState, Want


def _make_cfg(tmp: Path, *, fallback: bool = True, drop_dir: Path | None = None) -> HuntarrConfig:
    with mock.patch.dict(
        os.environ,
        {
            "HUNTARR_STATE_DIR": str(tmp),
            "HUNTARR_YTMUSIC_FALLBACK": "1" if fallback else "0",
            "HUNTARR_YTMUSIC_AFTER_MISSES": "4",
            "HUNTARR_YTMUSIC_MAX_PER_PASS": "2",
            "HUNTARR_YTMUSIC_DROP_DIR": str(drop_dir) if drop_dir else "",
            "HUNTARR_YTMUSIC_SLEEP_SECONDS": "0",
        },
        clear=True,
    ):
        return HuntarrConfig.from_env()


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
            st = ytmusic.save_cookies(p, netscape)
            self.assertTrue(st["connected"])
            self.assertEqual(st["cookie_count"], 1)
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
            self.assertNotIn("example.com", p.read_text(encoding="utf-8"))
            # Status never leaks raw values
            self.assertNotIn("secret_sapisid_value", json.dumps(st))

            # 2. Raw DevTools Cookie: header format
            hdr = "Cookie: VISITOR_INFO1_LIVE=abc; __Secure-3PAPISID=xyz987; LOGIN_INFO=tok123"
            st2 = ytmusic.save_cookies(p, hdr)
            self.assertTrue(st2["connected"])
            self.assertEqual(st2["cookie_count"], 3)
            self.assertIn(".youtube.com\tTRUE\t/\tTRUE\t", p.read_text(encoding="utf-8"))

            # 3. Missing auth cookies rejected
            with self.assertRaises(ValueError):
                ytmusic.parse_cookies_input("VISITOR_INFO1_LIVE=abc; PREF=f4=4000000")

            ytmusic.delete_cookies(p)
            self.assertFalse(ytmusic.cookies_status(p)["connected"])

    def test_score_album_match_and_junk_rejection(self) -> None:
        exact = ytmusic.score_album_match(
            "LustSickPuppy",
            "SHAKER",
            "LustSickPuppy",
            "SHAKER",
            want_year=2025,
            cand_year=2025,
            expected_tracks=1,
            cand_tracks=1,
        )
        self.assertGreaterEqual(exact, 95.0)

        # Rejects karaoke / slowed+reverb / wrong artist / bad track ratio
        self.assertEqual(
            ytmusic.score_album_match("Ashnikko", "DEMIDEVIL", "Ashnikko", "DEMIDEVIL (Slowed + Reverb)"),
            0.0,
        )
        self.assertEqual(
            ytmusic.score_album_match("Ashnikko", "DEMIDEVIL", "Karaoke Stars", "DEMIDEVIL"),
            0.0,
        )
        self.assertEqual(
            ytmusic.score_album_match("Eidola", "Eviscerate", "Eidola", "Eviscerate", expected_tracks=13, cand_tracks=1),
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
            cands = ytmusic.search_albums(cfg, "Eidola", "Damballah", year=2025, expected_tracks=2, ytm_client=fake)
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0].playlist_id, "OLAK5uy_test123456")
            self.assertEqual(cands[0].track_count, 2)
            self.assertEqual(cands[0].tracks, ("Damballah", "Intro"))

            # Songs fallback resolves official single browseId cleanly
            cands2 = ytmusic.search_albums(cfg, "LustSickPuppy", "SHAKER", ytm_client=fake)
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
            with mock.patch("huntarr.ytmusic.ytdlp_available", return_value=True):
                with mock.patch(
                    "subprocess.run",
                    return_value=subprocess.CompletedProcess(["yt-dlp"], 0, stdout=prem_payload, stderr=""),
                ):
                    r_prem = ytmusic.probe_account(cfg)
                    self.assertTrue(r_prem["ok"])
                    self.assertTrue(r_prem["premium"])
                    self.assertEqual(r_prem["best_format_id"], "141")

                with mock.patch(
                    "subprocess.run",
                    return_value=subprocess.CompletedProcess(["yt-dlp"], 0, stdout=free_payload, stderr=""),
                ):
                    r_free = ytmusic.probe_account(cfg)
                    self.assertTrue(r_free["ok"])
                    self.assertFalse(r_free["premium"])
                    self.assertEqual(r_free["best_format_id"], "251")

    def test_download_album_stages_atomically_and_cleans_up_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            drop = tmp / "incoming"
            drop.mkdir()
            cfg = _make_cfg(tmp, drop_dir=drop)
            cand = ytmusic.YtAlbumCandidate(
                browse_id="MPREb_1",
                playlist_id="OLAK5uy_abc12345",
                title="SHAKER",
                artist="LustSickPuppy",
                year=2025,
                track_count=1,
                kind="single",
                url="https://music.youtube.com/playlist?list=OLAK5uy_abc12345",
                score=98.0,
            )

            def fake_run_ok(cmd, **kwargs):
                out_tmpl = cmd[cmd.index("-o") + 1]
                staging = Path(out_tmpl).parent
                self.assertTrue(staging.name.startswith(".huntarr_yt_"))
                track = staging / "01 - SHAKER.m4a"
                track.write_bytes(b"fake-m4a")
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=f"141\t256\tm4a\t{track}\n", stderr=""
                )

            with mock.patch("huntarr.ytmusic.ytdlp_available", return_value=True):
                with mock.patch("subprocess.run", side_effect=fake_run_ok):
                    res = ytmusic.download_album(cfg, cand)
                    self.assertTrue(res.premium_audio)
                    self.assertEqual(res.track_count, 1)
                    self.assertTrue(Path(res.dir_path).is_dir())
                    self.assertTrue((Path(res.dir_path) / "01 - SHAKER.m4a").is_file())
                    # No leftover hidden staging dirs
                    self.assertEqual(list(drop.glob(".huntarr_yt_*")), [])

                # Failure path cleans up staging directory
                with mock.patch(
                    "subprocess.run",
                    return_value=subprocess.CompletedProcess(["yt-dlp"], 1, stdout="", stderr="ERROR: boom"),
                ):
                    with self.assertRaises(ytmusic.YtMusicError):
                        ytmusic.download_album(cfg, cand)
                    self.assertEqual(list(drop.glob(".huntarr_yt_*")), [])

    def test_pipeline_ytmusic_fallback_blocks_upgrades_and_honors_shadow_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            drop = tmp / "incoming"
            drop.mkdir()
            cfg = _make_cfg(tmp, fallback=True, drop_dir=drop)
            with HuntarrState(cfg.state_db) as st:
                st.upsert_want("upgrade:1", "Artist", "Album", 2020, 10, "upgrade")
                st.upsert_want("sp:alb:1", "Eidola", "Damballah", 2025, 2, "playlist:Release Radar")
                upg_want = st.want_by_key("upgrade:1")
                pl_want = st.want_by_key("sp:alb:1")
                assert upg_want is not None and pl_want is not None
                pl_id = pl_want.id

                # 1. Lossless upgrade MUST never use YouTube Music
                self.assertIsNone(pipeline._ytmusic_fallback(cfg, st, upg_want, apply=True, tried=set()))

                cand = ytmusic.YtAlbumCandidate(
                    browse_id="MPREb_1",
                    playlist_id="OLAK5uy_eidola01",
                    title="Damballah",
                    artist="Eidola",
                    year=2025,
                    track_count=2,
                    kind="single",
                    url="https://music.youtube.com/playlist?list=OLAK5uy_eidola01",
                    score=96.0,
                )
                with mock.patch("huntarr.ytmusic.search_albums", return_value=[cand]):
                    # 2. Shadow mode returns would_grab and never calls download_album
                    with mock.patch("huntarr.ytmusic.download_album") as dl_mock:
                        out = pipeline._ytmusic_fallback(cfg, st, pl_want, apply=False, tried=set())
                        self.assertEqual(out, "would_grab")
                        dl_mock.assert_not_called()

                    # 3. Live mode downloads & marks want grabbed under peer="ytmusic"
                    fake_res = ytmusic.YtGrabResult(
                        playlist_id=cand.playlist_id,
                        artist="Eidola",
                        album="Damballah",
                        dir_path=str(drop / "Eidola - Damballah (2025) [YTMusic]"),
                        track_count=2,
                        files=("01 - Damballah.m4a", "02 - Intro.m4a"),
                        premium_audio=True,
                        format_note="256k AAC (Premium format 141)",
                    )
                    with mock.patch("huntarr.ytmusic.download_album", return_value=fake_res):
                        out2 = pipeline._ytmusic_fallback(cfg, st, pl_want, apply=True, tried=set())
                        self.assertEqual(out2, "grabbed")
                        refreshed = st.want_row(pl_id)
                        assert refreshed is not None
                        self.assertEqual(refreshed["status"], "grabbed")
                        self.assertEqual(refreshed["grabbed_username"], "ytmusic")
                        self.assertEqual(refreshed["grabbed_dir"], cand.playlist_id)


if __name__ == "__main__":
    unittest.main()
