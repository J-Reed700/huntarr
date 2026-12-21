"""Tests for Wave A Track A1 refactors: TTLCache, PassBudget, locks, recovery async."""
from __future__ import annotations

import ast
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.core.lock import hold
from music_scout.core.pass_budget import SYNC_MAX_BUDGET_S, PassBudget, plan_pass_budget
from music_scout.data.state import MusicScoutState
from music_scout.infra.ttl_cache import TTLCache
from music_scout.services import pipeline, playlist_sync, recovery, spsync
from tests.support.configs import make_cfg


class TTLCacheExtendedTests(unittest.TestCase):
    def test_stale_while_revalidate_force_and_ttl_for_value(self) -> None:
        cache = TTLCache(max_keys=4)
        calls = 0
        gate = threading.Event()

        def produce() -> dict:
            nonlocal calls
            calls += 1
            if calls == 2:
                gate.wait(timeout=2.0)
            return {"ok": True, "n": calls, "partial": calls == 1}

        first = cache.get(
            "k",
            ttl=10.0,
            producer=produce,
            stale_ttl=100.0,
            ttl_for_value=lambda v: 0.05 if v.get("partial") else 10.0,
        )
        self.assertEqual(first["n"], 1)
        self.assertEqual(cache._d["k"][1], 0.05)

        time.sleep(0.08)
        # Stale hit returns stale value immediately and triggers one bg refresh
        stale1 = cache.get("k", ttl=10.0, producer=produce, stale_ttl=100.0)
        stale2 = cache.get("k", ttl=10.0, producer=produce, stale_ttl=100.0)
        self.assertEqual(stale1["n"], 1)
        self.assertEqual(stale2["n"], 1)
        gate.set()

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            cur = cache.get("k", ttl=10.0, producer=produce, stale_ttl=100.0)
            if cur["n"] == 2:
                break
            time.sleep(0.01)
        self.assertEqual(cur["n"], 2)
        self.assertEqual(calls, 2)

        # force=True bypasses fresh cache
        forced = cache.get("k", ttl=10.0, producer=produce, force=True)
        self.assertEqual(forced["n"], 3)

    def test_get_or_start_async_coalesces_and_evicts(self) -> None:
        cache = TTLCache(max_keys=3)
        started = threading.Event()
        release = threading.Event()
        calls = 0

        def slow() -> dict:
            nonlocal calls
            calls += 1
            started.set()
            release.wait(timeout=2.0)
            return {"ok": True, "v": 42}

        ready, val = cache.get_or_start_async("slow", 60.0, slow, wait_s=0.05)
        self.assertFalse(ready)
        self.assertIsNone(val)
        self.assertTrue(started.wait(timeout=1.0))

        # Second async caller attaches to same in-flight run
        ready2, val2 = cache.get_or_start_async("slow", 60.0, slow, wait_s=0.02)
        self.assertFalse(ready2)
        self.assertIsNone(val2)

        release.set()
        res = cache.get("slow", 60.0, slow)
        self.assertEqual(res["v"], 42)
        self.assertEqual(calls, 1)

        # Unbounded growth stays impossible with set() + max_keys
        for i in range(10):
            cache.set(f"extra:{i}", {"ok": True, "i": i}, 60.0)
        self.assertLessEqual(len(cache._d), 3)

    def test_get_or_start_async_force_evicts_prior_cache_for_subsequent_polls(self) -> None:
        cache = TTLCache(max_keys=4)
        cache.set("k", {"ok": True, "v": "stale"}, 60.0)
        started = threading.Event()
        release = threading.Event()

        def refresh_slow() -> dict:
            started.set()
            release.wait(timeout=2.0)
            return {"ok": True, "v": "fresh"}

        ready, val = cache.get_or_start_async("k", 60.0, refresh_slow, wait_s=0.04, force=True)
        self.assertFalse(ready)
        self.assertIsNone(val)
        self.assertTrue(started.wait(timeout=1.0))

        # Subsequent non-forced poll while forced scan is in flight must stay pending, not serve old value
        ready_poll, val_poll = cache.get_or_start_async("k", 60.0, refresh_slow, wait_s=0.04, force=False)
        self.assertFalse(ready_poll)
        self.assertIsNone(val_poll)

        release.set()
        res = cache.get("k", 60.0, refresh_slow)
        self.assertEqual(res["v"], "fresh")

    def test_untrusted_not_cached_but_inflight_coalesced(self) -> None:
        cache = TTLCache(max_keys=4)
        calls = 0

        def untrusted() -> dict:
            nonlocal calls
            calls += 1
            time.sleep(0.05)
            return {"trusted": False, "reason": "down"}

        out: list[dict] = []
        threads = [
            threading.Thread(target=lambda: out.append(cache.get("u", 60.0, untrusted)))
            for _ in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(calls, 1)
        self.assertEqual(len(out), 4)
        self.assertNotIn("u", cache._d)


class PassBudgetTests(unittest.TestCase):
    def test_no_tail_work_reserves_nothing(self) -> None:
        b = plan_pass_budget(
            started_ts=1000.0,
            pass_deadline_s=600.0,
            need_sync=False,
            need_artists=False,
            need_mirror=False,
        )
        self.assertIsInstance(b, PassBudget)
        self.assertEqual(b.mirror_reserve_s, 0.0)
        self.assertEqual(b.tail_reserve_s, 0.0)
        self.assertEqual(b.hunt_deadline, 1600.0)

    def test_sync_and_mirror_reserve_and_budgets(self) -> None:
        b = plan_pass_budget(
            started_ts=1000.0,
            pass_deadline_s=900.0,
            need_sync=True,
            need_artists=True,
            need_mirror=True,
        )
        self.assertEqual(b.mirror_reserve_s, 60.0)
        self.assertEqual(b.tail_reserve_s, 180.0)
        self.assertEqual(b.hunt_deadline, 1720.0)
        self.assertLessEqual(b.sync_budget_s(1720.0), SYNC_MAX_BUDGET_S)
        self.assertEqual(b.artists_deadline(1800.0), 1840.0)


class DecouplingAndLockTests(unittest.TestCase):
    def test_spsync_has_zero_ast_import_of_playlist_sync(self) -> None:
        src_path = Path(spsync.__file__).resolve()
        tree = ast.parse(src_path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn("playlist_sync", alias.name)
            elif isinstance(node, ast.ImportFrom):
                self.assertNotIn("playlist_sync", node.module or "")
                for alias in node.names:
                    self.assertNotEqual(alias.name, "playlist_sync")

    def test_cached_spotify_is_pure_and_unmirrored_sorting_lives_in_playlist_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(state_dir=root, state_db=root / "music_scout.db")
            with MusicScoutState(cfg.state_db) as st, st.transaction():
                st.spotify.upsert_playlist("p1", "Already", 1)
                st.spotify.sp_upsert_track("t1", "Song One", "Art One", "Alb", "al1", 2020, 180)
                st.spotify.sp_link_track("p1", "t1", 0, 1)
                st.spotify.sp_playlist_done("p1", gen=1, track_count=1)

                st.spotify.upsert_playlist("p2", "Z New", 1)
                st.spotify.sp_upsert_track("t2", "Song Two", "Art Two", "Alb", "al2", 2020, 180)
                st.spotify.sp_link_track("p2", "t2", 0, 1)
                st.spotify.sp_playlist_done("p2", gen=1, track_count=1)

                st.events.set_meta("nd_playlists", '{"Already": "nd-1"}')

            with MusicScoutState(cfg.state_db) as st:
                cached = spsync.CachedSpotify(st)
                names = [p.name for p in cached.playlists()]
                # CachedSpotify preserves DB order without consulting nd_playlists
                self.assertEqual(names, ["Already", "Z New"])

    def test_mirror_playlists_acquires_mirror_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(
                state_dir=root,
                state_db=root / "music_scout.db",
                navidrome_url="http://nd:4533",
                navidrome_user="admin",
                navidrome_pass="pw",
                sync_playlists=True,
            )
            lock_path = root / "mirror.lock"
            with (
                MusicScoutState(cfg.state_db) as st,
                mock.patch("music_scout.services.playlist_sync.hold", wraps=hold) as wrap_hold,
            ):
                sub = mock.MagicMock()
                sub.playlists_multi.return_value = {}
                playlist_sync.mirror_playlists(
                    spsync.CachedSpotify(st),
                    sub,
                    st,
                    exclude_re="",
                    prefix="",
                    lookup_cap=10,
                    apply=True,
                    deadline=time.time() + 10,
                    lock_path=lock_path,
                )
                wrap_hold.assert_called_once_with(lock_path, blocking=True)

    def test_start_ui_sync_does_not_wipe_job_when_flock_held(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(
                state_dir=root,
                state_db=root / "music_scout.db",
                spotify_client_id="cid",
                spotify_client_secret="csec",
            )
            with MusicScoutState(cfg.state_db) as st, st.transaction():
                st.events.set_meta(spsync.JOB_META, '{"status":"partial","gen":5}')

            with hold(root / "sp_sync.lock", blocking=False):
                res, cool = spsync.start_ui_sync(cfg, "all", None, reset=True)
                self.assertEqual(res, spsync.SyncStart.RESET_REFUSED)
                self.assertEqual(cool, 0)

            with MusicScoutState(cfg.state_db) as st:
                job = spsync.get_job(st)
                self.assertIsNotNone(job)
                self.assertEqual(job["gen"], 5)

    def test_cold_recovery_query_non_blocking_returns_scanning_then_results(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            music_root = root / "music"
            music_root.mkdir()
            beets_db = root / "beets.db"
            con = sqlite3.connect(beets_db)
            con.executescript(
                "CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, album_id INTEGER, "
                "artist TEXT, albumartist TEXT, album TEXT, title TEXT, track INTEGER, disc INTEGER, "
                "year INTEGER, format TEXT, bitrate INTEGER, length REAL, added REAL, mb_albumid TEXT, mb_trackid TEXT);"
            )
            con.commit()
            con.close()

            cfg = make_cfg(music_root=music_root, beets_db=beets_db, beets_music_root="/merged")
            recovery._SCAN_CACHE.clear()
            release = threading.Event()
            calls = 0

            def slow_scan(_cfg):
                nonlocal calls
                calls += 1
                release.wait(timeout=2.0)
                return {
                    "scanned_ts": time.time(),
                    "items": 10,
                    "unmapped": 0,
                    "missing": 1,
                    "bytes": 1000,
                    "tracks": [
                        {
                            "id": 9,
                            "album_id": 1,
                            "albumartist": "A",
                            "artist": "A",
                            "album": "Alb",
                            "title": "T",
                            "year": 2024,
                            "track": 1,
                            "disc": 1,
                            "format": "FLAC",
                            "length": 100,
                            "bytes": 1000,
                            "added": 1.0,
                            "album_track_total": 1,
                        }
                    ],
                    "trusted": True,
                    "untrusted_reason": "",
                    "music_root": str(music_root),
                }

            with mock.patch("music_scout.services.recovery._run_scan", side_effect=slow_scan):
                t0 = time.monotonic()
                cold = recovery.query(cfg, wait_s=0.04)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 0.5)
                self.assertTrue(cold["scanning"])
                self.assertEqual(cold["tracks"], [])

                release.set()
                deadline = time.monotonic() + 2.0
                done = cold
                while time.monotonic() < deadline:
                    done = recovery.query(cfg, wait_s=0.05)
                    if not done["scanning"]:
                        break
                    time.sleep(0.01)
                self.assertFalse(done["scanning"])
                self.assertEqual(done["total"], 1)
                self.assertEqual(calls, 1)

    def test_pipeline_run_pass_accepts_injected_factories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            music = root / "music"
            music.mkdir()
            cfg = make_cfg(
                state_dir=root,
                state_db=root / "music_scout.db",
                music_root=music,
                slskd_url="http://slskd:5030",
                slskd_api_key="key",
                apply=False,
            )
            fake_lib = mock.MagicMock()
            fake_slskd = mock.MagicMock()
            fake_slskd.__enter__.return_value = fake_slskd
            with (
                mock.patch("music_scout.services.pipeline.storage.summary", return_value={"ok": True}),
                mock.patch("music_scout.services.pipeline.reconcile", return_value={"done": 0}),
                mock.patch("music_scout.services.pipeline.apply_play_weights"),
                mock.patch("music_scout.services.pipeline.hunt", return_value={"searched": 0}),
                mock.patch("music_scout.services.pipeline.watch_artists", return_value={"checked": 0}),
                mock.patch("music_scout.services.pipeline.auto_reseed", return_value={}),
            ):
                rc = pipeline.run_pass(
                    cfg,
                    library_opener=lambda _c: fake_lib,
                    slskd_factory=lambda *a, **kw: fake_slskd,
                )
            self.assertEqual(rc, 0)

    def test_quarantine_swr_refresh_uses_full_unlimited_scan(self) -> None:
        from music_scout.services.beets import quarantine as beets_quarantine

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            qroot = root / "quarantine"
            for day in ("2026-12-01", "2026-12-02"):
                (qroot / "music" / day / "unverified").mkdir(parents=True)
                (qroot / "music" / day / "unverified" / "track.flac").write_bytes(b"a")

            cfg = make_cfg(
                state_dir=root,
                state_db=root / "music_scout.db",
                quarantine_dir=qroot,
            )
            beets_quarantine.cache.clear()
            initial = beets_quarantine.quarantine_tree(cfg, ttl=120)
            self.assertFalse(initial["partial"])
            self.assertEqual(initial["total"], 2)

            ck = beets_quarantine._tree_cache_key(cfg)
            with beets_quarantine.cache._lock:
                ts, ttl_val, val = beets_quarantine.cache._d[ck]
                beets_quarantine.cache._d[ck] = (ts - 130.0, ttl_val, val)

            seen_deadlines: list[float | None] = []
            real_scan_bucket = beets_quarantine._scan_bucket
            real_build = beets_quarantine._build_quarantine_tree

            def slow_bucket(top):
                time.sleep(0.03)
                return real_scan_bucket(top)

            def spy_build(c, *, deadline):
                seen_deadlines.append(deadline)
                return real_build(c, deadline=deadline)

            with (
                mock.patch.object(beets_quarantine, "_SYNC_SCAN_BUDGET_S", 0.005),
                mock.patch.object(beets_quarantine, "_scan_bucket", side_effect=slow_bucket),
                mock.patch.object(
                    beets_quarantine, "_build_quarantine_tree", side_effect=spy_build
                ),
            ):
                stale = beets_quarantine.quarantine_tree(cfg, ttl=120)
                self.assertEqual(stale["total"], 2)
                wait_until = time.monotonic() + 2.0
                while time.monotonic() < wait_until:
                    if seen_deadlines and not beets_quarantine.cache._refreshing:
                        break
                    time.sleep(0.01)

            self.assertEqual(seen_deadlines, [None])
            refreshed = beets_quarantine.quarantine_tree(cfg, ttl=120)
            self.assertFalse(refreshed["partial"])
            self.assertEqual(refreshed["total"], 2)


if __name__ == "__main__":
    unittest.main()
