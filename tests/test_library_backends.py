"""Tests for the pluggable library data-layer abstraction and backend registry.

Covers:
  * Protocol compliance of ``BeetsLibraryBackend``, ``BeetsLibrary``,
    ``IndexedLibraryOracle``, and ``BaseLibraryBackend`` subclasses.
  * Backend registry lifecycle (register, lazy factory, duplicate guard,
    overwrite, unregister, unknown backend error, override context manager).
  * ``MUSIC_SCOUT_LIBRARY_BACKEND`` env configuration parsing.
  * Swapping ``beets`` <-> custom backend (e.g. ``songkong``) across
    ``library``, ``libquery``, ``seeding``, ``reconcile``, ``pipeline``,
    ``cli``, and HTTP Web API endpoints without touching a beets DB.
"""
from __future__ import annotations

import http.client
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from music_scout import cli
from music_scout.core.config import MusicScoutConfig, clear_config_cache
from music_scout.core.ports import (
    AlbumSnapshotRecord,
    LibraryBackend,
    LibraryCapabilities,
    LibraryCatalog,
    LibraryOracle,
    UnknownLibraryBackendError,
)
from music_scout.data.auth import Auth
from music_scout.data.library import library
from music_scout.data.library.backends import (
    BeetsLibraryBackend,
    available_backends,
    get_backend,
    override_backend,
    register_backend,
    unregister_backend,
)
from music_scout.data.library.backends.base import (
    BaseLibraryBackend,
    IndexedLibraryOracle,
)
from music_scout.data.library.libquery import facade as libquery
from music_scout.data.state import MusicScoutState
from music_scout.infra import db
from music_scout.services import pipeline, seeding
from music_scout.web import server as web_server
from tests.support.configs import make_cfg
from tests.support.mountinfo import ROOT_ONLY_MOUNTINFO


class _FakeSongKongBackend(BaseLibraryBackend):
    """Minimal in-memory backend demonstrating how a SongKong / external backend plugs in."""

    name = "songkong"
    label = "SongKong"

    def __init__(self, records: list[AlbumSnapshotRecord]) -> None:
        self._records = list(records)
        self.calls: list[str] = []

    def capabilities(self, cfg: Any) -> LibraryCapabilities:
        del cfg
        return LibraryCapabilities(
            name=self.name,
            label=self.label,
            supports_browse=True,
            supports_hygiene=False,
            supports_stats=True,
            supports_recovery=False,
            supports_downloads=False,
            supports_mutations=False,
            supports_rematch=False,
            supports_console=False,
            supports_quarantine=False,
        )

    def cache_key(self, cfg: Any) -> tuple[Any, ...]:
        return (self.name, str(getattr(cfg, "music_root", "")), len(self._records))

    def open_oracle(self, cfg: Any) -> LibraryOracle:
        del cfg
        self.calls.append("open_oracle")
        return IndexedLibraryOracle(self._records)

    def db_size_bytes(self, cfg: Any) -> int | None:
        del cfg
        return 42_000

    def overview(self, cfg: Any) -> dict[str, Any]:
        del cfg
        self.calls.append("overview")
        total_items = sum(r.item_count for r in self._records)
        total_lossless = sum(r.lossless_count for r in self._records)
        return {
            "items": total_items,
            "albums": len(self._records),
            "artists": len({r.artist for r in self._records}),
            "lossless": total_lossless,
            "lossless_pct": round(100.0 * total_lossless / total_items, 1) if total_items else 0,
            "hours": 0.0,
            "est_bytes": 0,
            "formats": [],
            "added": {"24h": 0, "7d": 0, "30d": 0},
            "timeline": [],
            "incomplete_albums": 0,
            "no_art_albums": 0,
            "lossy_albums": 0,
            "no_mbid_albums": 0,
            "genres": [],
            "decades": [],
            "recent": [],
        }

    def pulse_counts(self, cfg: Any) -> dict[str, Any]:
        del cfg
        self.calls.append("pulse_counts")
        total_items = sum(r.item_count for r in self._records)
        return {
            "albums": len(self._records),
            "items": total_items,
            "lossless_pct": 100.0 if total_items else 0.0,
            "added_24h": 0,
            "added_7d": 0,
        }

    def albums(self, cfg: Any, **kw: Any) -> dict[str, Any]:
        del cfg, kw
        self.calls.append("albums")
        rows = [
            {
                "id": r.album_id,
                "artist": r.artist,
                "album": r.album,
                "rgid": r.rgid,
                "tracks": r.item_count,
                "tracktotal": r.tracktotal,
            }
            for r in self._records
        ]
        return {"total": len(rows), "albums": rows, "offset": 0, "limit": 60}

    def album(self, cfg: Any, album_id: int) -> dict[str, Any] | None:
        del cfg
        self.calls.append(f"album:{album_id}")
        for r in self._records:
            if r.album_id == album_id:
                return {
                    "id": r.album_id,
                    "artist": r.artist,
                    "album": r.album,
                    "rgid": r.rgid,
                    "tracks": r.item_count,
                    "tracktotal": r.tracktotal,
                }
        return None

    def gap_rows(self, cfg: Any, **kw: Any) -> list[tuple[int, str, str, int, int, int]]:
        del cfg, kw
        self.calls.append("gap_rows")
        return [
            (r.album_id, r.artist, r.album, 2024, r.item_count, r.tracktotal)
            for r in self._records
            if r.tracktotal > r.item_count
        ]

    def lossy_rows(self, cfg: Any, **kw: Any) -> list[tuple[int, str, str, int, int]]:
        del cfg, kw
        self.calls.append("lossy_rows")
        return [
            (r.album_id, r.artist, r.album, 2024, r.item_count)
            for r in self._records
            if r.item_count > 0 and r.lossless_count == 0
        ]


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


class LibraryBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.music_dir = self.root / "music"
        self.state_dir.mkdir(parents=True)
        self.music_dir.mkdir(parents=True)
        library.invalidate_library_cache()
        clear_config_cache()
        db.reset_schema_cache()
        self.addCleanup(library.invalidate_library_cache)
        self.addCleanup(clear_config_cache)
        self.addCleanup(db.reset_schema_cache)

    def test_protocol_conformance(self) -> None:
        beets = BeetsLibraryBackend()
        self.assertIsInstance(beets, LibraryCatalog)
        self.assertIsInstance(beets, LibraryBackend)

        sk = _FakeSongKongBackend([])
        self.assertIsInstance(sk, LibraryCatalog)
        self.assertIsInstance(sk, LibraryBackend)

        oracle = IndexedLibraryOracle([
            AlbumSnapshotRecord(1, "Radiohead", "OK Computer", "rg-okc", 12, 12, 12)
        ])
        self.assertIsInstance(oracle, LibraryOracle)
        self.assertTrue(oracle.owned("Radiohead", "OK Computer", 12, 0.8).owned)
        self.assertEqual(oracle.lossless_count(1), 12)

    def test_registry_lifecycle_and_validation(self) -> None:
        self.assertIn("beets", available_backends())
        self.assertIsInstance(get_backend(), BeetsLibraryBackend)

        with self.assertRaises(TypeError):
            register_backend("broken", object())  # type: ignore[arg-type]

        created = 0

        def _factory() -> LibraryBackend:
            nonlocal created
            created += 1
            return _FakeSongKongBackend([])

        register_backend("songkong_lazy", _factory)
        self.addCleanup(unregister_backend, "songkong_lazy")
        self.assertIn("songkong_lazy", available_backends())
        self.assertEqual(created, 0)

        with self.assertRaises(ValueError):
            register_backend("songkong_lazy", _factory)

        inst1 = get_backend("songkong_lazy")
        inst2 = get_backend("songkong_lazy")
        self.assertIs(inst1, inst2)
        self.assertEqual(created, 1)

        with self.assertRaises(UnknownLibraryBackendError):
            get_backend("nonexistent_backend")

        self.assertTrue(unregister_backend("songkong_lazy"))
        self.assertFalse(unregister_backend("songkong_lazy"))

    def test_config_reads_library_backend_env(self) -> None:
        env = {
            "MUSIC_SCOUT_STATE_DIR": str(self.state_dir),
            "MUSIC_SCOUT_MUSIC_ROOT": str(self.music_dir),
        }
        with mock.patch.dict(os.environ, env, clear=True):
            clear_config_cache()
            self.assertEqual(MusicScoutConfig.from_env().library_backend, "beets")

        with mock.patch.dict(
            os.environ, {**env, "MUSIC_SCOUT_LIBRARY_BACKEND": "  SongKong "}, clear=True
        ):
            clear_config_cache()
            self.assertEqual(MusicScoutConfig.from_env().library_backend, "songkong")

    def test_swapped_backend_powers_library_libquery_seeding_pipeline_and_cli(self) -> None:
        records = [
            AlbumSnapshotRecord(10, "Boards of Canada", "Geogaddi", "rg-geo", 23, 23, 23),
            AlbumSnapshotRecord(11, "Portishead", "Dummy", "rg-dum", 4, 11, 0),
        ]
        sk = _FakeSongKongBackend(records)
        register_backend("songkong_test", sk, overwrite=True)
        self.addCleanup(unregister_backend, "songkong_test")

        # Notice beets_db points to a file that DOES NOT EXIST: proves zero beets SQLite usage!
        cfg = make_cfg(
            state_dir=self.state_dir,
            music_root=self.music_dir,
            beets_db=self.root / "does_not_exist.db",
            library_backend="songkong_test",
            quarantine_enabled=False,
            ui_port=0,
        )

        # 1. Owned-oracle facade & cache
        lib1 = library.get_cached_library(cfg)
        lib2 = library.get_cached_library(cfg)
        self.assertIsNotNone(lib1)
        self.assertIs(lib1, lib2)
        assert lib1 is not None
        self.assertTrue(lib1.already_have("Boards of Canada", "Geogaddi", expected_tracks=23).owned)
        self.assertIsNone(lib1.already_have("Portishead", "Dummy", expected_tracks=11))

        # 2. Data-layer query facade (libquery)
        ov = libquery.overview(cfg)
        self.assertEqual(ov["albums"], 2)
        self.assertEqual(ov["items"], 27)
        self.assertEqual(libquery.db_size_bytes(cfg), 42_000)
        self.assertEqual(libquery.capabilities(cfg).label, "SongKong")
        self.assertFalse(libquery.capabilities(cfg).supports_mutations)
        self.assertEqual(libquery.album(cfg, 10)["album"], "Geogaddi")

        # 3. Seeding (gapfill + upgrades) through libquery -> custom backend
        with MusicScoutState(cfg.state_db) as st:
            gaps = seeding.seed_gaps(cfg, st, apply=True)
            upgrades = seeding.seed_upgrades(cfg, st, apply=True)
            self.assertEqual(gaps, 1)
            self.assertEqual(upgrades, 1)
            # Reconcile via pipeline.run_pass marks owned album done using open_library(cfg)!
            with st.transaction():
                st.wants.upsert_want(
                    "manual:boc:geo",
                    "Boards of Canada",
                    "Geogaddi",
                    2002,
                    23,
                    "manual",
                    cfg=cfg,
                )

        rc = pipeline.run_pass(
            cfg,
            apply=False,
            skip_spotify=True,
            skip_hunt=True,
            skip_playlists=True,
            skip_artists=True,
        )
        self.assertEqual(rc, 0)
        with MusicScoutState(cfg.state_db) as st:
            w = st.wants.want_by_key("manual:boc:geo")
            self.assertIsNotNone(w)
            assert w is not None
            self.assertEqual(w.status, "done")

        # 4. CLI add owned-gate uses open_library(cfg)
        buf = io.StringIO()
        ns = SimpleNamespace(artist="Boards of Canada", album="Geogaddi", force=False)
        with redirect_stdout(buf):
            add_rc = cli.cmd_add(cfg, ns)
        self.assertEqual(add_rc, 0)
        self.assertIn("already owned", buf.getvalue())
        self.assertIn("songkong_test album 10", buf.getvalue())

    def test_override_backend_isolates_cache_and_web_api_capability_guards(self) -> None:
        records = [
            AlbumSnapshotRecord(99, "Aphex Twin", "Selected Ambient Works 85-92", "rg-saw", 13, 13, 13),
        ]
        sk = _FakeSongKongBackend(records)
        register_backend("songkong_web", sk, overwrite=True)
        self.addCleanup(unregister_backend, "songkong_web")

        token = "t" * 32
        cfg = make_cfg(
            state_dir=self.state_dir,
            music_root=self.music_dir,
            beets_db=self.root / "no_beets.db",
            library_backend="songkong_web",
            quarantine_enabled=False,
            ui_token=token,
            ui_port=0,
        )
        db.open_music_scout_db(cfg.state_db).close()
        with Auth(cfg.state_db) as auth:
            auth.create_user("admin", "test-password-123", role="admin")
        srv = web_server.start_ui(lambda: cfg, host="127.0.0.1", port=0)
        self.assertIsNotNone(srv)
        assert srv is not None
        try:
            port = srv.server_address[1]
            hdrs = {"X-Music-Scout-Token": token}

            st, body = _http_req(port, "GET", "/api/library/backend", headers=hdrs)
            self.assertEqual(st, 200, body)
            data = json.loads(body)
            self.assertEqual(data["active"]["name"], "songkong")
            self.assertFalse(data["active"]["supports_mutations"])
            self.assertIn("beets", data["available"])
            self.assertIn("songkong_web", data["available"])

            st, body = _http_req(port, "GET", "/api/library/overview", headers=hdrs)
            self.assertEqual(st, 200, body)
            self.assertEqual(json.loads(body)["albums"], 1)

            st, body = _http_req(port, "GET", "/api/settings", headers=hdrs)
            self.assertEqual(st, 200, body)
            self.assertEqual(json.loads(body)["library_backend"]["name"], "songkong")

            # Beets-only mutation endpoints fail cleanly with 501 on read-only backends
            st, body = _http_req(
                port,
                "POST",
                "/api/library/beet",
                body={"action": "fetchart", "album_id": 99},
                headers=hdrs,
            )
            self.assertEqual(st, 501, body)

            st, body = _http_req(
                port,
                "POST",
                "/api/library/modify",
                body={"album_id": 99, "mods": {"genre": "Ambient"}},
                headers=hdrs,
            )
            self.assertEqual(st, 501, body)

            st, body = _http_req(
                port,
                "POST",
                "/api/library/remove",
                body={"album_ids": [99]},
                headers=hdrs,
            )
            self.assertEqual(st, 501, body)

            st, body = _http_req(
                port,
                "POST",
                "/api/library/removal/undo",
                body={"id": "r1"},
                headers=hdrs,
            )
            self.assertEqual(st, 501, body)
        finally:
            srv.shutdown()
            srv.server_close()

        # override_backend swaps cleanly even when cfg says beets
        beets_cfg = make_cfg(
            state_dir=self.state_dir,
            beets_db=self.root / "missing.db",
            music_root=self.music_dir,
            library_backend="beets",
            mountinfo=ROOT_ONLY_MOUNTINFO,
        )
        self.assertIsNone(library.get_cached_library(beets_cfg))
        with override_backend(sk):
            lib_over = library.get_cached_library(beets_cfg)
            self.assertIsNotNone(lib_over)
            assert lib_over is not None
            self.assertTrue(
                lib_over.owned("Aphex Twin", "Selected Ambient Works 85-92", 13, 0.8).owned
            )
        # After exiting override_backend, cache key differs so stale override is not returned
        self.assertIsNone(library.get_cached_library(beets_cfg))


if __name__ == "__main__":
    unittest.main()
