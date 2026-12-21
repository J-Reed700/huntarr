"""Phase 4 Track A3 unit tests: segregated ports, Navidrome package, seeding DIP, config slices."""
from __future__ import annotations

import ast
import sqlite3
import tempfile
import unittest
from pathlib import Path

from music_scout.clients.slskd_client import SlskdClient
from music_scout.clients.subsonic import SubsonicClient
from music_scout.core import config, readiness
from music_scout.core.ports import (
    DockerPort,
    LibraryBackend,
    LibraryBrowseCatalog,
    LibraryCatalog,
    LibraryHygieneCatalog,
    LibraryOpsCatalog,
    LibraryStatsCatalog,
    MutableLibraryBackend,
    PlayCountReader,
    SubsonicPort,
    TransferClient,
)
from music_scout.data.library.backends import get_backend
from music_scout.data.library.backends.beets import BeetsLibraryBackend
from music_scout.data.library.backends.navidrome import (
    NavidromeLibraryBackend,
    NavidromePlayCountReader,
    album_play_counts,
)
from music_scout.data.library.backends.sql_helpers import (
    ADDED_WINDOWS,
    chunked_in,
    letter_clause,
    like_pattern,
    split_filters,
    year_decade_clauses,
)
from music_scout.data.state import MusicScoutState
from music_scout.infra.dockerctl import DockerClient
from music_scout.services import seeding


def _test_cfg(root: Path, **overrides) -> config.MusicScoutConfig:
    base = dict(
        spotify_client_id="",
        spotify_client_secret="",
        spotify_creds_saved=False,
        token_file=root / "spotify_token.json",
        want_sources=("saved_albums", "playlists"),
        playlist_exclude="",
        slskd_url="http://slskd:5030",
        slskd_api_key="test-key",
        search_timeout=30,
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
        backoff_seconds=(86_400,),
        grab_stale_seconds=172_800,
        prowlarr_url="http://prowlarr:9696",
        prowlarr_api_key="",
        prowlarr_fallback=True,
        prowlarr_after_misses=2,
        sync_playlists=True,
        playlist_match_cap=400,
        playlist_prefix="",
        navidrome_url="http://navidrome:4533",
        navidrome_user="u",
        navidrome_pass="p",
        webhook_url="",
        notify_min_interval=1800,
        artist_check_hours=24,
        ui_port=8080,
        ui_token="",
        apply=False,
        interval=1800,
        beets_db=root / "musiclibrary.db",
        navidrome_db=root / "navidrome.db",
        audiomuse_url="",
        audiomuse_token="",
        quarantine_dir=root / "quarantine",
        state_dir=root,
        state_db=root / "music_scout.db",
        log_dir=root / "logs",
        log_keep_days=30,
        pass_deadline=1200,
        docker_sock=str(root / "docker.sock"),
        beets_container="beets",
        beets_exec_user="",
        beets_automation_dir=root / "beets-auto",
        music_root=root / "music",
    )
    base.update(overrides)
    return config.MusicScoutConfig(**base)


class PortSegregationTests(unittest.TestCase):
    def test_backends_and_clients_satisfy_segregated_ports(self) -> None:
        beets = BeetsLibraryBackend()
        nav = NavidromeLibraryBackend()

        for backend in (beets, nav):
            self.assertIsInstance(backend, LibraryBrowseCatalog)
            self.assertIsInstance(backend, LibraryHygieneCatalog)
            self.assertIsInstance(backend, LibraryStatsCatalog)
            self.assertIsInstance(backend, LibraryOpsCatalog)
            self.assertIsInstance(backend, LibraryCatalog)
            self.assertIsInstance(backend, LibraryBackend)

        self.assertIsInstance(beets, MutableLibraryBackend)
        self.assertNotIsInstance(nav, MutableLibraryBackend)
        self.assertIsInstance(nav, PlayCountReader)
        self.assertIsInstance(NavidromePlayCountReader(), PlayCountReader)
        self.assertIs(type(get_backend("navidrome")), NavidromeLibraryBackend)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = _test_cfg(Path(tmp))
            self.assertIsInstance(SlskdClient("http://slskd:5030", "k", cfg=cfg), TransferClient)
            self.assertIsInstance(SubsonicClient("http://nd:4533", "u", "p", cfg=cfg), SubsonicPort)
            self.assertIsInstance(DockerClient(cfg.docker_sock), DockerPort)


class SqlHelpersTests(unittest.TestCase):
    def test_helpers_build_safe_clauses(self) -> None:
        self.assertEqual(ADDED_WINDOWS["7d"], 7 * 86_400)
        self.assertEqual(split_filters(" lossy , , hires "), ["lossy", "hires"])
        self.assertEqual(like_pattern("50%_off"), "%50\\%\\_off%")

        clause, args = chunked_in("col", ["a", "b"])
        self.assertEqual(clause, "(col IN (?,?))")
        self.assertEqual(args, ["a", "b"])

        lc_hash, la_hash = letter_clause("a.albumartist", "#")
        self.assertIn("BETWEEN 'A' AND 'Z'", lc_hash)
        self.assertEqual(la_hash, [])

        lc_a, la_a = letter_clause("a.albumartist", "a")
        self.assertEqual(lc_a, "UPPER(SUBSTR(a.albumartist,1,1)) = ?")
        self.assertEqual(la_a, ["A"])

        yw, ya = year_decade_clauses("a.year", decade=1990, year_to=1998)
        self.assertEqual(yw, ["a.year >= ? AND a.year < ?", "a.year <= ?"])
        self.assertEqual(ya, [1990, 2000, 1998])


class SeedingDipTests(unittest.TestCase):
    def test_seeding_has_no_raw_sql_or_db_imports(self) -> None:
        src = Path(seeding.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                for a in node.names:
                    imported.add(f"{node.module}.{a.name}")
        self.assertNotIn("sqlite3", imported)
        self.assertNotIn("music_scout.infra.db", imported)
        self.assertNotIn("SELECT", src)

    def test_apply_play_weights_uses_injected_play_count_reader(self) -> None:
        class _StubPlayReader:
            def album_play_counts(self, cfg):
                del cfg
                return {("daft punk", "discovery"): 15}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _test_cfg(root)
            with MusicScoutState(cfg.state_db) as st:
                st.wants.upsert_want("g1", "Daft Punk", "Discovery", 2001, 14, "gapfill", cfg=cfg)
                st.wants.upsert_want("g2", "Other Artist", "Other Album", 2001, 10, "gapfill", cfg=cfg)
                changed = seeding.apply_play_weights(cfg, st, play_reader=_StubPlayReader())
                self.assertEqual(changed, 1)
                row = st.wants.want_by_key("g1")
                self.assertIsNotNone(row)
                assert row is not None
                self.assertEqual(row.priority, -15)

    def test_navidrome_play_count_reader_reads_readonly_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _test_cfg(root)
            conn = sqlite3.connect(cfg.navidrome_db)
            conn.executescript(
                """
                CREATE TABLE album (id TEXT PRIMARY KEY, name TEXT, album_artist TEXT);
                CREATE TABLE annotation (item_id TEXT, item_type TEXT, play_count INT);
                INSERT INTO album VALUES ('a1', 'Discovery', 'Daft Punk');
                INSERT INTO annotation VALUES ('a1', 'album', 12);
                """
            )
            conn.commit()
            conn.close()
            counts = album_play_counts(cfg)
            self.assertEqual(counts, {("daft punk", "discovery"): 12})


class ConfigSlicesAndReadinessTests(unittest.TestCase):
    def test_subconfig_slices_and_readiness_delegation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sock = root / "docker.sock"
            sock.write_text("", encoding="utf-8")
            yt_dir = root / "yt"
            yt_dir.mkdir()
            (root / "spotify_token.json").write_text('{"sp_dc": "cookie"}', encoding="utf-8")
            cfg = _test_cfg(root, ytmusic_drop_dir=yt_dir)

            self.assertEqual(cfg.spotify.want_sources, cfg.want_sources)
            self.assertEqual(cfg.slskd.url, cfg.slskd_url)
            self.assertEqual(cfg.prowlarr.after_misses, cfg.prowlarr_after_misses)
            self.assertEqual(cfg.mirror.navidrome_db, cfg.navidrome_db)
            self.assertEqual(cfg.beets.db, cfg.beets_db)
            self.assertEqual(cfg.web.ui_port, cfg.ui_port)
            self.assertEqual(cfg.downloads.max_files, cfg.dl_max_files)
            self.assertEqual(cfg.ytmusic.drop_dir, yt_dir)
            self.assertEqual(cfg.runtime.library_backend, cfg.library_backend)

            self.assertTrue(readiness.beets_console_available(cfg))
            self.assertTrue(cfg.beets_console_available)
            self.assertTrue(readiness.spotify_configured(cfg))
            self.assertTrue(cfg.spotify_configured)
            self.assertTrue(readiness.spotify_api_ready(cfg))
            self.assertTrue(cfg.spotify_api_ready)
            self.assertEqual(cfg.spotify_readiness, {"sync_ready": True, "api_ready": True})
            self.assertTrue(readiness.ytmusic_configured(cfg))
            self.assertTrue(cfg.ytmusic_configured)


if __name__ == "__main__":
    unittest.main()
