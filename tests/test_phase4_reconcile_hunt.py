"""Phase 4 regression tests for decomposed reconcile and hunting handlers/helpers."""
from __future__ import annotations

import ast
import dataclasses
import inspect
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients.prowlarr import ProwlarrError, Release
from music_scout.clients.slskd_client import Candidate, SlskdClient, SlskdError
from music_scout.core import config
from music_scout.core.ports import OwnedResult
from music_scout.data.state import MusicScoutState
from music_scout.infra.db import reset_schema_cache
from music_scout.services import hunting, reconcile


def _make_cfg(tmp: Path) -> config.MusicScoutConfig:
    with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": str(tmp)}):
        config.clear_config_cache()
        return dataclasses.replace(
            config.MusicScoutConfig.from_env(),
            state_db=tmp / "music_scout.db",
            min_candidate_ratio=0.8,
            max_candidate_ratio=2.5,
            prefer_lossless=True,
            min_bitrate=192,
            prowlarr_after_misses=1,
            ytmusic_fallback=False,
        )


def _cand(user: str = "peer1", dir_: str = "Artist/Album") -> Candidate:
    return Candidate(
        username=user,
        dir=dir_,
        files=({"filename": f"{dir_}/01.flac", "size": 10_000_000},),
        lossless=True,
        audio_count=1,
        has_free_slot=True,
        queue_length=0,
        upload_speed=1_000_000,
        avg_bitrate=900,
    )


class ReconcileDecompositionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = _make_cfg(Path(self._tmp.name))
        self.st = MusicScoutState(self.cfg.state_db)
        self.lib = mock.MagicMock()
        self.lib.lookup_owned.return_value = OwnedResult(
            owned=False, album_id=None, item_count=0, coverage=0.0, expected=0
        )
        self.slskd = mock.MagicMock(spec=SlskdClient)
        self.slskd.download_states.return_value = {}
        self.slskd.cancel_dir.return_value = 0

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        config.clear_config_cache()
        self._tmp.cleanup()

    def _ctx(self, now_ts: float = 1_700_000_000.0) -> reconcile._ReconcileCtx:
        unsent = reconcile.unsent_claim_seconds(self.cfg)
        return reconcile._ReconcileCtx(
            cfg=self.cfg,
            state=self.st,
            lib=self.lib,
            slskd=self.slskd,
            dl_states={},
            now_ts=now_ts,
            unsent_after=unsent,
            stale_after=max(self.cfg.grab_stale_seconds, unsent),
            active_backend=self.cfg.library_backend,
        )

    def test_mark_done_upgrade_gapfill_and_standard_handlers(self) -> None:
        # 1. Upgrade want satisfied -> _mark_done records peer win and increments done
        up_key = f"upgrade:{self.cfg.library_backend}:42"
        self.st.wants.upsert_want(up_key, "A1", "UpAlbum", 2020, 4, "upgrade", cfg=self.cfg)
        w_up = self.st.wants.want_by_key(up_key)
        assert w_up is not None
        self.st.grabs.claim_grab(w_up.id, "peer_up", "dir/up", from_statuses=("wanted",))
        self.st.grabs.record_grab(w_up.id, "peer_up", "dir/up")
        w_up = self.st.wants.get_want(w_up.id)
        assert w_up is not None

        self.lib.album_coverage.return_value = OwnedResult(
            owned=True, album_id=42, item_count=4, coverage=1.0, expected=4
        )
        self.lib.lossless_count.return_value = 4
        ctx = self._ctx()
        reconcile._reconcile_upgrade(ctx, w_up)
        self.assertEqual(ctx.stats["done"], 1)
        self.assertEqual(self.st.wants.get_want(w_up.id).status, "done")
        self.assertIn("peer_up", self.st.peers.peer_reputation())
        self.assertGreater(self.st.peers.peer_reputation()["peer_up"], 0.0)

        # 2. Gapfill want owned vs unowned fall-through
        gap_key = f"gapfill:{self.cfg.library_backend}:99"
        self.st.wants.upsert_want(gap_key, "A2", "GapAlbum", 2021, 5, "gapfill", cfg=self.cfg)
        w_gap = self.st.wants.want_by_key(gap_key)
        assert w_gap is not None
        self.lib.album_coverage.return_value = OwnedResult(
            owned=False, album_id=99, item_count=2, coverage=0.4, expected=5
        )
        self.assertFalse(reconcile._reconcile_gapfill(ctx, w_gap))
        self.lib.album_coverage.return_value = OwnedResult(
            owned=True, album_id=99, item_count=5, coverage=1.0, expected=5
        )
        self.assertTrue(reconcile._reconcile_gapfill(ctx, w_gap))
        self.assertEqual(ctx.stats["done"], 2)

        # 3. Standard want owned -> done via _reconcile_standard
        std_key = "request:std-1"
        self.st.wants.upsert_want(std_key, "A3", "StdAlbum", 2022, 3, "request", cfg=self.cfg)
        w_std = self.st.wants.want_by_key(std_key)
        assert w_std is not None
        self.lib.lookup_owned.return_value = OwnedResult(
            owned=True, album_id=77, item_count=3, coverage=1.0, expected=3
        )
        reconcile._reconcile_standard(ctx, w_std)
        self.assertEqual(ctx.stats["done"], 3)
        self.assertEqual(self.st.wants.get_want(w_std.id).status, "done")

    def test_reconcile_coordinator_stays_concise(self) -> None:
        tree = ast.parse(inspect.getsource(reconcile.reconcile))
        fn = tree.body[0]
        assert isinstance(fn, ast.FunctionDef)
        self.assertLess((fn.end_lineno or 0) - fn.lineno + 1, 60)


class HuntingDecompositionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = _make_cfg(Path(self._tmp.name))
        self.st = MusicScoutState(self.cfg.state_db)
        self.slskd = mock.MagicMock(spec=SlskdClient)

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        config.clear_config_cache()
        self._tmp.cleanup()

    def test_claim_and_grab_shared_between_slskd_and_prowlarr(self) -> None:
        self.st.wants.upsert_want("req:1", "Artist", "Album", 2020, 4, "request", cfg=self.cfg)
        want = self.st.wants.want_by_key("req:1")
        assert want is not None

        # Tier 1: first candidate fails SlskdError -> note_tried + retries second -> succeeds
        tried: set[tuple[str, str]] = set()
        sess = hunting._HuntSession(
            cfg=self.cfg,
            state=self.st,
            slskd=self.slskd,
            prowlarr=None,
            apply=True,
            limit=5,
            deadline=time.time() + 60,
            banned=set(),
            reputation={},
            yt_ready=False,
            stats=hunting.HuntStats(),
        )
        self.slskd.enqueue.side_effect = [SlskdError("busy"), None]
        hunting._enqueue_slskd_candidates(sess, want, [_cand("p1", "d1"), _cand("p2", "d2")], tried)
        self.assertEqual(sess.stats.grabbed, 1)
        self.assertEqual(sess.stats.enqueue_error, 0)
        self.assertIn(("p1", "d1"), tried)
        self.assertEqual(self.st.wants.get_want(want.id).grabbed_username, "p2")

        # Tier 2: dry-run Prowlarr fallback uses _record_would_grab and increments prowlarr_would_grab
        self.st.wants.upsert_want("req:2", "Art2", "Alb2", 2021, 5, "request", cfg=self.cfg)
        want2 = self.st.wants.want_by_key("req:2")
        assert want2 is not None
        prowlarr = mock.MagicMock()
        rel = Release(
            title="Art2 - Alb2 [FLAC]",
            guid="guid-1",
            indexer_id=1,
            indexer="red",
            protocol="torrent",
            size=200 << 20,
            seeders=10,
            lossless=True,
            age_hours=1.0,
        )
        prowlarr.search.return_value = [rel]
        sess_dry = hunting._HuntSession(
            cfg=self.cfg,
            state=self.st,
            slskd=self.slskd,
            prowlarr=prowlarr,
            apply=False,
            limit=5,
            deadline=time.time() + 60,
            banned=set(),
            reputation={},
            yt_ready=False,
            stats=hunting.HuntStats(),
        )
        handled, yt_untried = hunting._run_fallbacks(sess_dry, want2, set())
        self.assertTrue(handled)
        self.assertFalse(yt_untried)
        self.assertEqual(sess_dry.stats.prowlarr_would_grab, 1)

    def test_prowlarr_grab_failure_falls_back_cleanly(self) -> None:
        self.st.wants.upsert_want("req:3", "Art3", "Alb3", 2021, 5, "request", cfg=self.cfg)
        want = self.st.wants.want_by_key("req:3")
        assert want is not None
        prowlarr = mock.MagicMock()
        r1 = Release("Art3 - Alb3 FLAC", "g1", 1, "idx1", "torrent", 100 << 20, 5, True, 1.0)
        r2 = Release("Art3 - Alb3 FLAC 2", "g2", 2, "idx2", "torrent", 100 << 20, 5, True, 2.0)
        prowlarr.search.return_value = [r1, r2]
        prowlarr.grab.side_effect = [ProwlarrError("timeout"), None]
        tried: set[tuple[str, str]] = set()
        got = hunting._prowlarr_fallback(self.cfg, prowlarr, self.st, want, True, tried)
        self.assertEqual(got, "grabbed")
        self.assertIn(r1.key, tried)

    def test_hunt_coordinator_stays_concise(self) -> None:
        tree = ast.parse(inspect.getsource(hunting.hunt))
        fn = tree.body[0]
        assert isinstance(fn, ast.FunctionDef)
        self.assertLess((fn.end_lineno or 0) - fn.lineno + 1, 70)
