"""Tests for huntarr.library_backends.navidrome (modern + legacy Navidrome schemas).

Verifies full read-only parity with beets across:
  * Owned-library oracle (MB release-group, multi-disc coverage, ALAC vs AAC codec)
  * Browse & facet queries (albums, artists, tracks, groups, genres, albumtypes, cover art)
  * Hygiene (duplicates, junk) & stats/seeding (overview, pulse, gapfill, lossless upgrades)
  * Operational reads (recovery scan, download selection & single track, removal targets)
  * Legacy Navidrome schema compatibility (without tags/folder/library/missing/codec)
  * End-to-end pipeline reconcile & HTTP Web API routes with ``HUNTARR_LIBRARY_BACKEND=navidrome``
"""
from __future__ import annotations

import http.client
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from huntarr import (
    db,
    downloads,
    library,
    libquery,
    pipeline,
    recovery,
    seeding,
)
from huntarr.auth import Auth
from huntarr.config import HuntarrConfig, clear_config_cache
from huntarr.library_backends import NavidromeLibraryBackend, available_backends, get_backend
from huntarr.ports import LibraryBackend, LibraryCatalog, LibraryOracle
from huntarr.state import HuntarrState
from huntarr.web import server as web_server


def _create_modern_navidrome_db(db_path: Path, music_root: Path) -> None:
    """Create a realistic Navidrome 0.55+ SQLite DB and matching on-disk audio/art files."""
    # Album 1 (Pink Floyd - The Wall): multi-disc, 2 of 2 discs, disc 1 has 2/4, disc 2 has 2/4 -> 4/8 incomplete
    a1_dir = music_root / "Music" / "Pink Floyd" / "The Wall"
    a1_dir.mkdir(parents=True)
    for fn in ("1-01.flac", "1-02.flac", "2-01.m4a", "2-02.m4a"):
        (a1_dir / fn).write_bytes(b"AUDIO")
    (a1_dir / "cover.jpg").write_bytes(b"\xff\xd8\xff\xe0JFIF")

    # Album 2 (Daft Punk - Discovery): 4/4 MP3 lossy (eligible for lossless upgrade)
    a2_dir = music_root / "Music" / "Daft Punk" / "Discovery"
    a2_dir.mkdir(parents=True)
    for i in range(1, 5):
        (a2_dir / f"0{i}.mp3").write_bytes(b"ID3")

    # Album 3 (Radiohead - Kid A): 2/2 FLAC hi-res (24-bit / 96kHz) + 1 missing file on disk for recovery
    a3_dir = music_root / "Music" / "Radiohead" / "Kid A"
    a3_dir.mkdir(parents=True)
    (a3_dir / "01.flac").write_bytes(b"fLaC")
    # 02.flac intentionally absent from disk to verify recovery detection!

    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE library (
            id INTEGER PRIMARY KEY,
            name TEXT,
            path TEXT
        );
        CREATE TABLE folder (
            id TEXT PRIMARY KEY,
            library_id INTEGER,
            path TEXT,
            name TEXT,
            missing INTEGER DEFAULT 0,
            image_files TEXT
        );
        CREATE TABLE album (
            id TEXT PRIMARY KEY,
            name TEXT,
            embed_art_path TEXT,
            album_artist TEXT,
            min_year INTEGER,
            max_year INTEGER,
            min_original_year INTEGER,
            max_original_year INTEGER,
            compilation INTEGER DEFAULT 0,
            song_count INTEGER DEFAULT 0,
            duration REAL DEFAULT 0,
            genre TEXT DEFAULT '',
            created_at TEXT,
            updated_at TEXT,
            size INTEGER DEFAULT 0,
            sort_album_artist_name TEXT DEFAULT '',
            catalog_num TEXT DEFAULT '',
            mbz_album_id TEXT DEFAULT '',
            mbz_album_artist_id TEXT DEFAULT '',
            mbz_album_type TEXT DEFAULT '',
            mbz_album_comment TEXT DEFAULT '',
            mbz_release_group_id TEXT DEFAULT '',
            library_id INTEGER DEFAULT 1,
            missing INTEGER DEFAULT 0,
            tags TEXT DEFAULT '{}',
            folder_ids TEXT DEFAULT '[]'
        );
        CREATE TABLE media_file (
            id TEXT PRIMARY KEY,
            path TEXT,
            title TEXT,
            album TEXT,
            artist TEXT,
            album_artist TEXT,
            album_id TEXT,
            track_number INTEGER DEFAULT 0,
            disc_number INTEGER DEFAULT 1,
            year INTEGER DEFAULT 0,
            size INTEGER DEFAULT 0,
            suffix TEXT DEFAULT '',
            codec TEXT DEFAULT '',
            duration REAL DEFAULT 0,
            bit_rate INTEGER DEFAULT 0,
            bit_depth INTEGER DEFAULT 0,
            sample_rate INTEGER DEFAULT 0,
            channels INTEGER DEFAULT 2,
            bpm INTEGER DEFAULT 0,
            genre TEXT DEFAULT '',
            compilation INTEGER DEFAULT 0,
            created_at TEXT,
            updated_at TEXT,
            comment TEXT DEFAULT '',
            lyrics TEXT DEFAULT '[]',
            mbz_recording_id TEXT DEFAULT '',
            mbz_album_id TEXT DEFAULT '',
            mbz_release_group_id TEXT DEFAULT '',
            library_id INTEGER DEFAULT 1,
            missing INTEGER DEFAULT 0,
            tags TEXT DEFAULT '{}'
        );
    """)

    conn.execute(
        "INSERT INTO library (id, name, path) VALUES (1, 'Music', ?)",
        (str(music_root / "Music"),),
    )
    conn.execute(
        "INSERT INTO folder (id, library_id, path, name, missing, image_files) VALUES (?, 1, ?, ?, 0, ?)",
        ("fld-wall", "Pink Floyd", "The Wall", json.dumps(["notes.jpg", "cover.jpg"])),
    )

    ts = "2026-12-05 12:00:00.000000+00:00"
    # Album 1 (rowid=1): Pink Floyd - The Wall (incomplete 4/8, mixed lossless: 2 FLAC + 1 ALAC + 1 AAC)
    a1_tags = json.dumps({
        "genre": [{"value": "Progressive Rock"}],
        "recordlabel": [{"value": "Harvest"}],
        "releasecountry": [{"value": "GB"}],
        "releasestatus": [{"value": "Official"}],
        "disctotal": [{"value": "2"}],
    })
    conn.execute(
        "INSERT INTO album (id, name, embed_art_path, album_artist, min_year, max_year,"
        " min_original_year, max_original_year, compilation, song_count, duration, genre,"
        " created_at, updated_at, size, sort_album_artist_name, catalog_num,"
        " mbz_album_id, mbz_album_artist_id, mbz_album_type, mbz_release_group_id,"
        " library_id, missing, tags, folder_ids)"
        " VALUES ('alb-wall', 'The Wall', 'Pink Floyd/The Wall/1-01.flac', 'Pink Floyd', 1979, 1979,"
        " 1979, 1979, 0, 4, 800.0, '', ?, ?, 80000000, 'Pink Floyd', 'SHDW 411',"
        " 'mb-alb-wall', 'mb-art-pf', 'album', 'rg-wall', 1, 0, ?, ?)",
        (ts, ts, a1_tags, json.dumps(["fld-wall"])),
    )
    mf_a1_tags = json.dumps({
        "genre": [{"value": "Progressive Rock"}],
        "tracktotal": [{"value": "4"}],
        "disctotal": [{"value": "2"}],
        "key": [{"value": "Dm"}],
    })
    lyrics_json = json.dumps([{"lang": "eng", "line": [{"value": "We don't need no education"}]}])
    for idx, (mid, rel, title, disc, trk, suf, codec, br, rec_id) in enumerate([
        ("mf-1", "Pink Floyd/The Wall/1-01.flac", "In the Flesh?", 1, 1, "flac", "", 950, "mb-rec-1"),
        ("mf-2", "Pink Floyd/The Wall/1-02.flac", "The Thin Ice", 1, 2, "flac", "", 920, "mb-rec-2"),
        ("mf-3", "Pink Floyd/The Wall/2-01.m4a", "Hey You", 2, 1, "m4a", "ALAC", 900, "mb-rec-3"),
        ("mf-4", "Pink Floyd/The Wall/2-02.m4a", "Comfortably Numb", 2, 2, "m4a", "AAC", 256, "mb-rec-4"),
    ], start=1):
        conn.execute(
            "INSERT INTO media_file (id, path, title, album, artist, album_artist, album_id,"
            " track_number, disc_number, year, size, suffix, codec, duration, bit_rate,"
            " bit_depth, sample_rate, channels, bpm, genre, compilation, created_at, updated_at,"
            " lyrics, mbz_recording_id, mbz_album_id, mbz_release_group_id, library_id, missing, tags)"
            " VALUES (?, ?, ?, 'The Wall', 'Pink Floyd', 'Pink Floyd', 'alb-wall',"
            " ?, ?, 1979, 20000000, ?, ?, 200.0, ?, 16, 44100, 2, 110, '', 0, ?, ?,"
            " ?, ?, 'mb-alb-wall', 'rg-wall', 1, 0, ?)",
            (mid, rel, title, trk, disc, suf, codec, br, ts, ts, lyrics_json if idx == 1 else "[]", rec_id, mf_a1_tags),
        )

    # Album 2 (rowid=2): Daft Punk - Discovery (4/4 MP3 lossy, no art, no mbz_album_id)
    a2_tags = json.dumps({
        "genre": [{"value": "Electronic"}],
        "disctotal": [{"value": "1"}],
    })
    conn.execute(
        "INSERT INTO album (id, name, embed_art_path, album_artist, min_year, max_year,"
        " compilation, song_count, duration, genre, created_at, updated_at, size,"
        " mbz_album_id, mbz_album_artist_id, mbz_album_type, mbz_release_group_id,"
        " library_id, missing, tags, folder_ids)"
        " VALUES ('alb-disc', 'Discovery', '', 'Daft Punk', 2001, 2001,"
        " 0, 4, 960.0, '', ?, ?, 38000000, '', '', 'album', 'rg-disc', 1, 0, ?, '[]')",
        (ts, ts, a2_tags),
    )
    mf_a2_tags = json.dumps({"genre": [{"value": "Electronic"}], "tracktotal": [{"value": "4"}], "disctotal": [{"value": "1"}]})
    for t in range(1, 5):
        conn.execute(
            "INSERT INTO media_file (id, path, title, album, artist, album_artist, album_id,"
            " track_number, disc_number, year, size, suffix, codec, duration, bit_rate,"
            " bit_depth, sample_rate, channels, genre, compilation, created_at, updated_at,"
            " mbz_recording_id, library_id, missing, tags)"
            " VALUES (?, ?, ?, 'Discovery', 'Daft Punk', 'Daft Punk', 'alb-disc',"
            " ?, 1, 2001, 9500000, 'mp3', '', 240.0, 320, 0, 44100, 2, '', 0, ?, ?,"
            " ?, 1, 0, ?)",
            (f"mf-dp-{t}", f"Daft Punk/Discovery/0{t}.mp3", f"Track {t}", t, ts, ts, f"mb-dp-{t}", mf_a2_tags),
        )

    # Album 3 (rowid=3): Radiohead - Kid A (2/2 FLAC hi-res 24/96, with 1 duplicate track & 1 missing file on disk)
    a3_tags = json.dumps({"genre": [{"value": "Alternative"}], "disctotal": [{"value": "1"}]})
    conn.execute(
        "INSERT INTO album (id, name, embed_art_path, album_artist, min_year, max_year,"
        " compilation, song_count, duration, genre, created_at, updated_at, size,"
        " mbz_album_id, mbz_album_artist_id, mbz_album_type, mbz_release_group_id,"
        " library_id, missing, tags, folder_ids)"
        " VALUES ('alb-kida', 'Kid A', '', 'Radiohead', 2000, 2000,"
        " 0, 2, 500.0, '', ?, ?, 90000000, 'mb-alb-kida', 'mb-art-rh', 'album', 'rg-kida', 1, 0, ?, '[]')",
        (ts, ts, a3_tags),
    )
    mf_a3_tags = json.dumps({"genre": [{"value": "Alternative"}], "tracktotal": [{"value": "2"}], "disctotal": [{"value": "1"}]})
    conn.execute(
        "INSERT INTO media_file (id, path, title, album, artist, album_artist, album_id,"
        " track_number, disc_number, year, size, suffix, codec, duration, bit_rate,"
        " bit_depth, sample_rate, channels, genre, compilation, created_at, updated_at,"
        " mbz_recording_id, mbz_album_id, mbz_release_group_id, library_id, missing, tags)"
        " VALUES ('mf-rh-1', 'Radiohead/Kid A/01.flac', 'Everything In Its Right Place', 'Kid A',"
        " 'Radiohead', 'Radiohead', 'alb-kida', 1, 1, 2000, 45000000, 'flac', '', 250.0, 2800,"
        " 24, 96000, 2, '', 0, ?, ?, 'mb-dup-shared', 'mb-alb-kida', 'rg-kida', 1, 0, ?)",
        (ts, ts, mf_a3_tags),
    )
    conn.execute(
        "INSERT INTO media_file (id, path, title, album, artist, album_artist, album_id,"
        " track_number, disc_number, year, size, suffix, codec, duration, bit_rate,"
        " bit_depth, sample_rate, channels, genre, compilation, created_at, updated_at,"
        " mbz_recording_id, mbz_album_id, mbz_release_group_id, library_id, missing, tags)"
        " VALUES ('mf-rh-2', 'Radiohead/Kid A/02.flac', 'Kid A', 'Kid A',"
        " 'Radiohead', 'Radiohead', 'alb-kida', 2, 1, 2000, 45000000, 'flac', '', 250.0, 2800,"
        " 24, 96000, 2, '', 0, ?, ?, 'mb-dup-shared', 'mb-alb-kida', 'rg-kida', 1, 0, ?)",
        (ts, ts, mf_a3_tags),
    )

    # Album 4 (missing=1): soft-deleted in Navidrome — MUST be ignored by all queries!
    conn.execute(
        "INSERT INTO album (id, name, embed_art_path, album_artist, min_year, max_year,"
        " created_at, updated_at, library_id, missing, tags, folder_ids)"
        " VALUES ('alb-gone', 'Ghost Album', '', 'Ghost Artist', 2022, 2022, ?, ?, 1, 1, '{}', '[]')",
        (ts, ts),
    )
    conn.execute(
        "INSERT INTO media_file (id, path, title, album, artist, album_artist, album_id,"
        " track_number, disc_number, year, size, suffix, duration, bit_rate,"
        " created_at, updated_at, library_id, missing, tags)"
        " VALUES ('mf-gone', 'Ghost/01.flac', 'Ghost Track', 'Ghost Album', 'Ghost Artist',"
        " 'Ghost Artist', 'alb-gone', 1, 1, 2022, 1000, 'flac', 180.0, 900, ?, ?, 1, 1, '{}')",
        (ts, ts),
    )

    conn.commit()
    conn.close()


def _create_legacy_navidrome_db(db_path: Path, music_root: Path) -> None:
    """Create a minimal pre-0.55 Navidrome schema (no tags/folder/library/missing/codec/bit_depth)."""
    a_dir = music_root / "Legacy Artist" / "Legacy Album"
    a_dir.mkdir(parents=True)
    track_p = a_dir / "01.flac"
    track_p.write_bytes(b"fLaC")
    (a_dir / "folder.jpg").write_bytes(b"\xff\xd8\xff")

    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE album (
            id TEXT PRIMARY KEY,
            name TEXT,
            embed_art_path TEXT,
            album_artist TEXT,
            min_year INTEGER,
            max_year INTEGER,
            compilation INTEGER DEFAULT 0,
            song_count INTEGER DEFAULT 0,
            duration REAL DEFAULT 0,
            genre TEXT DEFAULT '',
            created_at TEXT,
            updated_at TEXT,
            mbz_album_id TEXT DEFAULT '',
            mbz_album_artist_id TEXT DEFAULT '',
            mbz_album_type TEXT DEFAULT ''
        );
        CREATE TABLE media_file (
            id TEXT PRIMARY KEY,
            path TEXT,
            title TEXT,
            album TEXT,
            artist TEXT,
            album_artist TEXT,
            album_id TEXT,
            track_number INTEGER DEFAULT 0,
            disc_number INTEGER DEFAULT 1,
            year INTEGER DEFAULT 0,
            size INTEGER DEFAULT 0,
            suffix TEXT DEFAULT '',
            duration REAL DEFAULT 0,
            bit_rate INTEGER DEFAULT 0,
            genre TEXT DEFAULT '',
            compilation INTEGER DEFAULT 0,
            created_at TEXT,
            updated_at TEXT,
            mbz_recording_id TEXT DEFAULT '',
            mbz_album_id TEXT DEFAULT ''
        );
    """)
    ts = "2026-12-01 00:00:00"
    conn.execute(
        "INSERT INTO album VALUES ('a1', 'Legacy Album', ?, 'Legacy Artist', 1995, 1995,"
        " 0, 1, 210.0, 'Jazz', ?, ?, 'mb-leg-1', 'mb-leg-art', 'album')",
        (str(track_p), ts, ts),
    )
    conn.execute(
        "INSERT INTO media_file VALUES ('m1', ?, 'Legacy Track', 'Legacy Album', 'Legacy Artist',"
        " 'Legacy Artist', 'a1', 1, 1, 1995, 15000000, 'flac', 210.0, 900, 'Jazz', 0, ?, ?,"
        " 'mb-leg-rec', 'mb-leg-1')",
        (str(track_p), ts, ts),
    )
    conn.commit()
    conn.close()


def _http_req(
    port: int,
    method: str,
    path: str,
    *,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8", "replace")
    finally:
        conn.close()


class NavidromeBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.music_dir = self.root / "merged"
        self.state_dir.mkdir(parents=True)
        self.music_dir.mkdir(parents=True)
        self.nav_db = self.root / "navidrome.db"
        _create_modern_navidrome_db(self.nav_db, self.music_dir)
        library.invalidate_library_cache()
        clear_config_cache()
        db.reset_schema_cache()
        recovery._CACHE.clear()
        self.addCleanup(library.invalidate_library_cache)
        self.addCleanup(clear_config_cache)
        self.addCleanup(db.reset_schema_cache)
        self.addCleanup(recovery._CACHE.clear)

    def _cfg(self) -> HuntarrConfig:
        env = {
            "HUNTARR_STATE_DIR": str(self.state_dir),
            "HUNTARR_MUSIC_ROOT": str(self.music_dir),
            "HUNTARR_LIBRARY_BACKEND": "navidrome",
            "HUNTARR_NAVIDROME_DB": str(self.nav_db),
            "HUNTARR_BEETS_DB": str(self.root / "missing_beets.db"),
            "HUNTARR_UI_PORT": "0",
            "HUNTARR_UI_TOKEN": "nav-test-token",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            clear_config_cache()
            return HuntarrConfig.from_env()

    def test_registered_and_satisfies_protocols(self) -> None:
        self.assertIn("navidrome", available_backends())
        be = get_backend("navidrome")
        self.assertIsInstance(be, NavidromeLibraryBackend)
        self.assertIsInstance(be, LibraryCatalog)
        self.assertIsInstance(be, LibraryBackend)

        cfg = self._cfg()
        caps = libquery.capabilities(cfg)
        self.assertEqual(caps.name, "navidrome")
        self.assertTrue(caps.supports_browse)
        self.assertTrue(caps.supports_hygiene)
        self.assertTrue(caps.supports_recovery)
        self.assertTrue(caps.supports_downloads)
        self.assertFalse(caps.supports_mutations)
        self.assertFalse(caps.supports_rematch)
        self.assertGreater(libquery.db_size_bytes(cfg) or 0, 0)

    def test_oracle_matching_lossless_alac_vs_aac_and_missing_filter(self) -> None:
        cfg = self._cfg()
        oracle = library.open_library(cfg)
        self.assertIsInstance(oracle, LibraryOracle)

        # Pink Floyd - The Wall: 4/8 tracks (0.5 < 0.8), 3 lossless (2 FLAC + 1 M4A/ALAC; M4A/AAC excluded)
        wall = oracle.rg_owned("rg-wall", None, 0.8)
        self.assertIsNotNone(wall)
        assert wall is not None
        self.assertFalse(wall.owned)
        self.assertEqual(wall.item_count, 4)
        self.assertEqual(wall.expected, 8)
        self.assertEqual(oracle.lossless_count(wall.album_id or 0), 3)

        # Daft Punk - Discovery: 4/4 owned, 0 lossless
        disc = oracle.already_have("Daft Punk", "Discovery", rgid="rg-disc", expected_tracks=4)
        self.assertIsNotNone(disc)
        assert disc is not None
        self.assertTrue(disc.owned)
        self.assertEqual(oracle.lossless_count(disc.album_id or 0), 0)

        # Soft-deleted album (missing=1) must NOT appear owned
        self.assertFalse(oracle.owned("Ghost Artist", "Ghost Album", None, 0.8).owned)

    def test_browse_hygiene_stats_and_seeding(self) -> None:
        cfg = self._cfg()

        # Overview & pulse exclude missing=1 rows
        ov = libquery.overview(cfg)
        self.assertEqual(ov["albums"], 3)
        self.assertEqual(ov["items"], 10)
        self.assertEqual(ov["artists"], 3)
        self.assertEqual(ov["lossless"], 5)  # 2 FLAC + 1 ALAC + 2 FLAC
        self.assertEqual(ov["incomplete_albums"], 1)  # The Wall
        self.assertEqual(ov["lossy_albums"], 1)       # Discovery
        self.assertEqual(ov["no_mbid_albums"], 1)     # Discovery
        self.assertEqual(ov["no_art_albums"], 2)      # Discovery + Kid A

        pulse = libquery.pulse_counts(cfg)
        self.assertEqual(pulse["albums"], 3)
        self.assertEqual(pulse["items"], 10)

        # Browse albums with filters
        hires = libquery.albums(cfg, filt="hires")
        self.assertEqual(hires["total"], 1)
        self.assertEqual(hires["albums"][0]["album"], "Kid A")

        inc = libquery.albums(cfg, filt="incomplete")
        self.assertEqual(inc["total"], 1)
        self.assertEqual(inc["albums"][0]["album"], "The Wall")

        alac = libquery.albums(cfg, fmt="alac")
        self.assertEqual(alac["total"], 1)
        self.assertEqual(alac["albums"][0]["album"], "The Wall")

        # Album detail, art resolution, and missing tracks
        wall_id = inc["albums"][0]["id"]
        detail = libquery.album(cfg, wall_id)
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertTrue(detail["art_exists"])
        self.assertEqual(detail["label"], "Harvest")
        self.assertEqual(detail["country"], "GB")
        self.assertEqual(detail["missing_tracks"], ["1.3", "1.4", "2.3", "2.4"])
        self.assertEqual(detail["missing_files"], 0)
        art_p = libquery.album_art_path(cfg, wall_id)
        self.assertIsNotNone(art_p)
        assert art_p is not None
        self.assertEqual(art_p.name, "cover.jpg")

        # Artists, groups, genres, albumtypes
        arts = libquery.artists(cfg, filt="noartistid")
        self.assertEqual(arts["total"], 1)
        self.assertEqual(arts["artists"][0]["name"], "Daft Punk")
        self.assertEqual(libquery.artist(cfg, "Pink Floyd")["tracks"], 4)
        self.assertEqual(libquery.artist_names(cfg)["total"], 3)
        self.assertGreaterEqual(len(libquery.album_groups(cfg, by="genre")["groups"]), 3)
        self.assertGreaterEqual(len(libquery.artist_groups(cfg, by="quality")["groups"]), 2)
        self.assertEqual(libquery.genres(cfg)[0]["genre"], "Progressive Rock")
        self.assertEqual(libquery.albumtypes(cfg)[0]["type"], "album")

        # Tracks & single track detail (lyrics JSON decoded)
        tr = libquery.tracks(cfg, filt="lyrics")
        self.assertEqual(tr["total"], 1)
        t1 = libquery.track(cfg, tr["tracks"][0]["id"])
        self.assertIsNotNone(t1)
        assert t1 is not None
        self.assertIn("We don't need no education", t1["lyrics"])
        self.assertTrue(t1["exists"])
        self.assertEqual(libquery.track_ids(cfg, fmt="MP3")["total"], 4)
        self.assertGreaterEqual(len(libquery.track_groups(cfg, by="format")["groups"]), 3)

        # Hygiene: duplicates & junk
        dups = libquery.duplicates(cfg)
        self.assertEqual(dups["total"], 1)
        self.assertEqual(dups["extra_tracks"], 1)
        self.assertEqual(dups["groups"][0]["by"], "mbid")
        jk = libquery.junk(cfg)
        self.assertEqual(jk["albums"]["incomplete"], 1)
        self.assertEqual(jk["duplicates"]["groups"], 1)

        # Gapfill & upgrade seeding
        with HuntarrState(cfg.state_db) as st:
            self.assertEqual(seeding.seed_gaps(cfg, st, apply=True), 1)
            self.assertEqual(seeding.seed_upgrades(cfg, st, apply=True), 1)

    def test_operational_reads_recovery_downloads_and_pipeline(self) -> None:
        cfg = self._cfg()

        # Recovery scan detects Radiohead/Kid A/02.flac missing on disk!
        scan = recovery.scan(cfg, refresh=True)
        self.assertTrue(scan["trusted"], scan)
        self.assertEqual(scan["items"], 10)
        self.assertEqual(scan["missing"], 1)
        self.assertEqual(scan["tracks"][0]["title"], "Kid A")

        # Downloads: single track + selection rows
        tracks_res = libquery.tracks(cfg, artist="Pink Floyd")
        tid = tracks_res["tracks"][0]["id"]
        path_and_name = downloads.track_file(cfg, tid)
        self.assertIsNotNone(path_and_name)
        assert path_and_name is not None
        self.assertTrue(path_and_name[0].is_file())

        rows = libquery.download_selection_rows(cfg, artists_list=["Daft Punk"])
        self.assertEqual(len(rows), 4)

        # Pipeline reconcile marks owned Daft Punk album done via Navidrome oracle
        # AND does NOT falsely retire cross-backend upgrade:beets:* / gapfill:beets:*
        # wants when another album happens to share the same integer rowid in Navidrome!
        with HuntarrState(cfg.state_db) as st:
            with st.transaction():
                st.upsert_want("manual:dp:disc", "Daft Punk", "Discovery", 2001, 4, "manual", cfg=cfg)
                # rowid=3 in navidrome.db is lossless Radiohead - Kid A, NOT Daft Punk - Discovery (lossy)
                st.upsert_want("upgrade:beets:3", "Daft Punk", "Discovery", 2001, 4, "upgrade", cfg=cfg)
                # rowid=9999 does not exist in navidrome.db; Pink Floyd - The Wall is still incomplete (4/8)
                st.upsert_want("gapfill:beets:9999", "Pink Floyd", "The Wall", 1979, 8, "gapfill", cfg=cfg)
        rc = pipeline.run_pass(
            cfg,
            apply=False,
            skip_spotify=True,
            skip_hunt=True,
            skip_playlists=True,
            skip_artists=True,
        )
        self.assertEqual(rc, 0)
        with HuntarrState(cfg.state_db) as st:
            w = st.want_by_key("manual:dp:disc")
            self.assertIsNotNone(w)
            assert w is not None
            self.assertEqual(w.status, "done")
            w_up = st.want_by_key("upgrade:beets:3")
            self.assertIsNotNone(w_up)
            assert w_up is not None
            self.assertEqual(w_up.status, "wanted")
            w_gap = st.want_by_key("gapfill:beets:9999")
            self.assertIsNotNone(w_gap)
            assert w_gap is not None
            self.assertEqual(w_gap.status, "wanted")

    def test_legacy_navidrome_schema_compatibility(self) -> None:
        leg_music = self.root / "legacy_music"
        leg_db = self.root / "legacy_nav.db"
        _create_legacy_navidrome_db(leg_db, leg_music)
        cfg = SimpleNamespace(
            library_backend="navidrome",
            navidrome_db=leg_db,
            music_root=leg_music,
            owned_coverage=0.8,
        )
        ov = libquery.overview(cfg)
        self.assertEqual(ov["albums"], 1)
        self.assertEqual(ov["items"], 1)
        self.assertEqual(ov["lossless"], 1)
        self.assertEqual(libquery.genres(cfg)[0]["genre"], "Jazz")

        alb = libquery.albums(cfg)["albums"][0]
        art = libquery.album_art_path(cfg, alb["id"])
        self.assertIsNotNone(art)
        assert art is not None
        self.assertEqual(art.name, "folder.jpg")

        oracle = library.open_library(cfg)
        self.assertTrue(oracle.owned("Legacy Artist", "Legacy Album", 1, 0.8).owned)

    def test_web_api_serves_navidrome_backend_and_guards_mutations(self) -> None:
        env = {
            "HUNTARR_STATE_DIR": str(self.state_dir),
            "HUNTARR_MUSIC_ROOT": str(self.music_dir),
            "HUNTARR_LIBRARY_BACKEND": "navidrome",
            "HUNTARR_NAVIDROME_DB": str(self.nav_db),
            "HUNTARR_BEETS_DB": str(self.root / "no_beets.db"),
            "HUNTARR_UI_PORT": "0",
            "HUNTARR_UI_TOKEN": "nav-admin-token",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            clear_config_cache()
            cfg = HuntarrConfig.from_env()
            db.open_huntarr_db(cfg.state_db).close()
            with Auth(cfg.state_db) as auth:
                auth.create_user("admin", "secret-pass-123", role="admin")
            srv = web_server.start_ui(cfg, host="127.0.0.1", port=0)
            self.assertIsNotNone(srv)
            assert srv is not None
            try:
                port = srv.server_address[1]
                hdrs = {"X-Huntarr-Token": "nav-admin-token"}

                st, body = _http_req(port, "GET", "/api/library/backend", headers=hdrs)
                self.assertEqual(st, 200, body)
                info = json.loads(body)
                self.assertEqual(info["active"]["name"], "navidrome")
                self.assertIn("navidrome", info["available"])

                st, body = _http_req(port, "GET", "/api/library/overview", headers=hdrs)
                self.assertEqual(st, 200, body)
                self.assertEqual(json.loads(body)["albums"], 3)

                st, body = _http_req(port, "GET", "/api/library/albums", headers=hdrs)
                self.assertEqual(st, 200, body)
                albums = json.loads(body)["albums"]
                self.assertEqual(len(albums), 3)

                wall = next(a for a in albums if a["album"] == "The Wall")
                st, _ = _http_req(port, "GET", f"/api/library/album_art?id={wall['id']}", headers=hdrs)
                self.assertEqual(st, 200)

                st, body = _http_req(
                    port,
                    "POST",
                    "/api/library/rematch",
                    body={"kind": "album", "album_id": wall["id"], "mbid": "11111111-1111-1111-1111-111111111111"},
                    headers=hdrs,
                )
                self.assertEqual(st, 501, body)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
