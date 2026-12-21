"""OPS-5: whether a Spotify sync is running is decided by ``sp_sync.lock``
alone. A job row left ``running`` by a restart mid-sync neither blocks the
UI nor shows as live, and a double-click starts one worker, not two."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.core.config import MusicScoutConfig
from music_scout.core.lock import hold
from music_scout.data.audit import RefusalTally
from music_scout.data.state import MusicScoutState
from music_scout.infra.throttle import Throttle
from music_scout.services import spsync
from music_scout.web.context import Ctx
from music_scout.web.routes import spotify as spotify_routes


class SpotifySyncBusyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": self._td.name}, clear=True):
            self.cfg = MusicScoutConfig.from_env()
        Path(self.cfg.token_file).write_text(json.dumps({"sp_dc": "cookie"}), encoding="utf-8")
        self.release = threading.Event()
        self.calls: list[str] = []
        self.addCleanup(self._join_workers)
        self.addCleanup(self.release.set)

        def fake_run(cfg: MusicScoutConfig, scope: str, *_a: object, **_k: object) -> dict:
            self.calls.append(scope)
            self.release.wait(5)
            return {"status": "done"}

        patcher = mock.patch.object(spsync, "run_sync_job", side_effect=fake_run)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _join_workers() -> None:
        for t in threading.enumerate():
            if t.name == "sp-sync":
                t.join(5)

    def _post(self, **body: object) -> tuple[int, dict]:
        resp = spotify_routes.sync(Ctx(None, self.cfg, "POST", "/api/spotify/sync", {}, {"scope": "all", **body}, throttle=Throttle(), refusals=RefusalTally()))
        return resp.code, json.loads(resp.body)

    def _stale_running_row(self) -> None:
        with MusicScoutState(self.cfg.state_db) as st:
            st.events.set_meta(spsync.JOB_META, json.dumps({
                "status": "running", "scope": "all", "plan": ["playlists"], "requests": 3,
                "new_wants": 0, "updated_ts": int(time.time()),
            }))

    def _wait_for_worker(self) -> None:
        end = time.monotonic() + 5
        while not self.calls and time.monotonic() < end:
            time.sleep(0.01)

    def test_stale_running_row_does_not_block_sync(self) -> None:
        """OPS-5: a recent ``running`` row with no lock holder is not busy."""
        self._stale_running_row()
        code, body = self._post()
        self.assertEqual((code, body.get("status")), (200, "started"), f"OPS-5: stale running row blocked sync: {body}")
        self._wait_for_worker()
        self.assertEqual(self.calls, ["all"])

    def test_overview_reconciles_a_stale_running_row(self) -> None:
        """OPS-5: with no lock holder, a ``running`` row is shown as interrupted, not live."""
        self._stale_running_row()
        with MusicScoutState(self.cfg.state_db) as st:
            ov = spsync.overview(st, self.cfg)
            self.assertFalse(ov["busy"])
            self.assertNotEqual(ov["job"]["status"], "running", "OPS-5: a dead sync is shown as running")
            self.assertEqual(spsync.ensure_job(st, "all")["requests"], 3, "the interrupted job must stay resumable")

    def test_running_row_under_the_lock_stays_running(self) -> None:
        """OPS-5: while ``sp_sync.lock`` is held the job is live and the UI is busy."""
        self._stale_running_row()
        with hold(self.cfg.state_dir / "sp_sync.lock"), MusicScoutState(self.cfg.state_db) as st:
            ov = spsync.overview(st, self.cfg)
            self.assertTrue(ov["busy"])
            self.assertEqual(ov["job"]["status"], "running")
            self.assertEqual(self._post(), (200, {"status": "running", "busy": True}))
            self.assertEqual(self._post(reset=True)[0], 409)
        self.assertEqual(self.calls, [])

    def test_double_click_starts_one_worker(self) -> None:
        """OPS-5: a second POST while the first worker runs reports running."""
        first = self._post()
        self._wait_for_worker()
        second = self._post()
        self.release.set()
        self.assertEqual(first[1]["status"], "started")
        self.assertEqual(second, (200, {"status": "running", "busy": True}), "OPS-5: a double-click started a second sync")
        self.assertEqual(self.calls, ["all"])

    def test_post_sync_forwards_reset_to_clear_stale_partial_job(self) -> None:
        """POST /api/spotify/sync with reset=true clears stale partial job before starting."""
        with MusicScoutState(self.cfg.state_db) as st:
            st.events.set_meta(spsync.JOB_META, json.dumps({
                "status": "partial", "scope": "all",
                "plan": ["playlist_tracks"], "requests": 10, "updated_ts": int(time.time()),
            }))
        code, body = self._post(reset=True)
        self._wait_for_worker()
        self.release.set()
        self._join_workers()
        self.assertEqual((code, body), (200, {"status": "started", "scope": "all"}))
        with MusicScoutState(self.cfg.state_db) as st:
            self.assertIsNone(spsync.get_job(st))

    def test_playlist_toggle_pending_triggers_crawl_and_ignores_busy(self) -> None:
        """Turning Hunt/Mirror ON for a pending playlist triggers single-playlist sync non-blockingly."""
        with MusicScoutState(self.cfg.state_db) as st, st.transaction():
            st.spotify.upsert_playlist("pl_pend", "Best of 2026", 0)
            st.spotify.upsert_playlist("pl_ok", "Already Cached", 12)
            st.db.execute(
                "UPDATE playlists SET tracks_state='ok', tracks_synced_ts=1000 WHERE spotify_id='pl_ok'"
            )

        def _toggle(pid: str, field: str, value: bool) -> tuple[int, dict]:
            resp = spotify_routes.playlist_toggle(
                Ctx(
                    None,
                    self.cfg,
                    "POST",
                    "/api/playlist_toggle",
                    {},
                    {"id": pid, "field": field, "value": value},
                    throttle=Throttle(),
                    refusals=RefusalTally(),
                )
            )
            return resp.code, json.loads(resp.body)

        # Already cached playlist -> no sync spawned
        code_ok, body_ok = _toggle("pl_ok", "hunt", True)
        self.assertEqual(code_ok, 200)
        self.assertIsNone(body_ok["sync"])
        self.assertFalse(body_ok["sync_started"])

        # Pending playlist -> spawns playlist sync
        code_p, body_p = _toggle("pl_pend", "hunt", True)
        self._wait_for_worker()
        self.assertEqual(code_p, 200)
        self.assertEqual(body_p["sync"], "started")
        self.assertTrue(body_p["sync_started"])

        # Second toggle while worker is busy -> still 200, reports running without 409
        code_busy, body_busy = _toggle("pl_pend", "mirror", True)
        self.release.set()
        self._join_workers()
        self.assertEqual(code_busy, 200)
        self.assertEqual(body_busy["sync"], "running")
        self.assertFalse(body_busy["sync_started"])
        self.assertEqual(self.calls, ["playlist"])


if __name__ == "__main__":
    unittest.main()
