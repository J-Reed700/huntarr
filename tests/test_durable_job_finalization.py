"""Job finalization is a durable, retried outbox with one registry (DATA-6, OPS-REG).

A settled job's finalizer is retried with backoff until it succeeds or runs
out of attempts; the outcome lives in real columns visible on the job row.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.infra import db
from music_scout.services.jobs import manager as jobs_mod
from music_scout.services.jobs.manager import Jobs
from music_scout.web import common
from tests.support.configs import make_cfg

_DAY = 86_400


def _insert_terminal(cfg, job_id: str, *, kind: str = "library", meta: dict | None = None,
                     started_ts: int = 1) -> None:
    con = db.open_music_scout_db(cfg.state_db)
    try:
        con.execute(
            "INSERT INTO jobs(id, kind, title, argv, mode, runner, log, status, exit_code,"
            " started_ts, finished_ts, meta) VALUES(?, ?, 't', '[]', 'apply', 'beets', 'x.log',"
            " 'ok', 0, ?, ?, ?)",
            (job_id, kind, started_ts, started_ts + 1, json.dumps(meta or {"op": "remove"})),
        )
        con.commit()
    finally:
        con.close()


class DurableFinalization(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.cfg = make_cfg(
            state_dir=d, beets_automation_dir=d / "auto",
            docker_sock=f"{d}/no.sock", beets_exec_user="abc",
        )
        self.now = int(time.time())
        clock = mock.patch("music_scout.services.jobs.manager.time.time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def _refresh(self, fn) -> None:
        Jobs(self.cfg, finalizers={"library": fn}).refresh()

    def test_failed_finalizer_is_retried_after_backoff(self) -> None:
        """DATA-6: a raising finalizer leaves the job pending; a later pass retries it."""
        _insert_terminal(self.cfg, "j1")
        seen: list[str] = []

        def boom(_j, job):
            raise RuntimeError("compensation failed")

        self._refresh(boom)
        self.now += _DAY
        self._refresh(lambda _j, job: seen.append(job["id"]))
        self.assertEqual(seen, ["j1"], "DATA-6: failed finalizer was never retried")
        self.assertEqual(Jobs(self.cfg).get("j1").get("finalize_state"), "done")

    def test_retry_waits_for_backoff(self) -> None:
        """DATA-6: retries are spaced by backoff, not hammered every reconcile tick."""
        _insert_terminal(self.cfg, "j1")
        calls: list[int] = []

        def boom(_j, job):
            calls.append(self.now)
            raise RuntimeError("nope")

        self._refresh(boom)
        self._refresh(boom)
        self.assertEqual(len(calls), 1, "DATA-6: retried without backoff")
        job = Jobs(self.cfg).get("j1")
        self.assertEqual(job.get("finalize_state"), "pending", "DATA-6: failure not kept pending")
        self.assertEqual(job.get("finalize_attempts"), 1)
        self.assertIn("nope", job.get("finalize_error") or "")
        self.assertGreater(job.get("finalize_next_ts") or 0, self.now)

    def test_gives_up_after_max_attempts_and_state_is_visible(self) -> None:
        """DATA-6: repeated failure ends in a visible 'failed' state; no further runs."""
        _insert_terminal(self.cfg, "j1")
        calls: list[int] = []

        def boom(_j, job):
            calls.append(1)
            raise RuntimeError("still broken")

        for _ in range(40):
            self._refresh(boom)
            self.now += _DAY
        attempts = len(calls)
        self.assertGreater(attempts, 1, "DATA-6: finalizer ran only once")
        job = Jobs(self.cfg).get("j1")
        self.assertEqual(job.get("finalize_state"), "failed")
        self.assertEqual(job.get("finalize_attempts"), attempts)
        self.assertIn("still broken", job.get("finalize_error") or "")
        self._refresh(boom)
        self.assertEqual(len(calls), attempts, "DATA-6: failed finalization kept retrying")

    def test_success_is_claimed_exactly_once(self) -> None:
        """DATA-6: a successful finalizer never runs again."""
        _insert_terminal(self.cfg, "j1")
        seen: list[str] = []
        for _ in range(3):
            self._refresh(lambda _j, job: seen.append(job["id"]))
            self.now += _DAY
        self.assertEqual(seen, ["j1"])
        self.assertEqual(Jobs(self.cfg).get("j1").get("finalize_state"), "done")

    def test_kinds_without_a_finalizer_complete_immediately(self) -> None:
        """DATA-6: a job kind with no hook is done once settled, not pending forever."""
        _insert_terminal(self.cfg, "j_h", kind="music_scout", meta={})
        self._refresh(lambda _j, _job: None)
        self.assertEqual(Jobs(self.cfg).get("j_h").get("finalize_state"), "done")

    def test_pending_finalization_survives_history_pruning(self) -> None:
        """DATA-6 (R1 MAJOR-3): starting a job prunes history to the newest
        finished rows, but never a row whose finalizer is still owed."""
        _insert_terminal(self.cfg, "j_old", started_ts=1)
        extra = 5
        con = db.open_music_scout_db(self.cfg.state_db)
        try:
            con.executemany(
                "INSERT INTO jobs(id, kind, title, argv, mode, runner, log, status, started_ts,"
                " finished_ts, meta, finalize_state) VALUES(?, 'beet', 't', '[]', 'run', 'beets',"
                " 'x', 'ok', ?, ?, '{}', 'done')",
                [(f"j{i}", 100 + i, 101 + i) for i in range(jobs_mod._KEEP_ROWS + extra)],
            )
            con.commit()
        finally:
            con.close()
        j = Jobs(self.cfg)
        j.docker = mock.MagicMock(available=True)
        j.docker.exec_run.return_value = {"exec_id": "e_new"}
        self.assertTrue(j.start_beets(kind="beet", title="t", argv=["beet", "ls"])["ok"])

        con = db.open_music_scout_db(self.cfg.state_db)
        try:
            done = con.execute("SELECT COUNT(*) FROM jobs WHERE finalize_state='done'").fetchone()[0]
        finally:
            con.close()
        self.assertEqual(done, jobs_mod._KEEP_ROWS, "DATA-6: job history is not bounded")
        seen: list[str] = []
        self._refresh(lambda _j, job: seen.append(job["id"]))
        self.assertEqual(seen, ["j_old"], "DATA-6: pending finalization was pruned away")

    def test_legacy_finalized_ts_migrates_to_done(self) -> None:
        """DATA-6: rows finalized under the old meta stamp count as done after migration."""
        con = sqlite3.connect(self.cfg.state_db)
        con.executescript(
            "CREATE TABLE jobs (id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL,"
            " argv TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'run', runner TEXT NOT NULL,"
            " exec_id TEXT, pid INTEGER, log TEXT NOT NULL, status TEXT NOT NULL,"
            " exit_code INTEGER, started_ts INTEGER NOT NULL, finished_ts INTEGER,"
            " meta TEXT NOT NULL DEFAULT '{}', origin TEXT NOT NULL DEFAULT 'ui');"
        )
        con.execute(
            "INSERT INTO jobs(id, kind, title, argv, runner, log, status, started_ts, meta)"
            " VALUES('j_done', 'library', 't', '[]', 'beets', 'x', 'ok', 1, ?)",
            (json.dumps({"op": "remove", "finalized_ts": 5}),),
        )
        con.execute(
            "INSERT INTO jobs(id, kind, title, argv, runner, log, status, started_ts, meta)"
            " VALUES('j_todo', 'library', 't', '[]', 'beets', 'x', 'ok', 2, ?)",
            (json.dumps({"op": "remove"}),),
        )
        con.commit()
        con.close()
        db.reset_schema_cache()
        seen: list[str] = []
        self._refresh(lambda _j, job: seen.append(job["id"]))
        self.assertEqual(seen, ["j_todo"])
        self.assertEqual(Jobs(self.cfg).get("j_done").get("finalize_state"), "done")
        self.assertEqual(Jobs(self.cfg).get("j_todo").get("finalize_state"), "done")


class OneRegistryEach(unittest.TestCase):
    def test_one_finalizer_registry(self) -> None:
        """OPS-REG: finalizers come from one registry module, not three ad-hoc maps."""
        self.assertIsNotNone(importlib.util.find_spec("music_scout.services.jobs.finalizers"),
                             "OPS-REG: no single finalizer registry module")
        self.assertFalse(hasattr(jobs_mod, "register_finalizer"), "OPS-REG: jobs-global registry")
        self.assertFalse(hasattr(jobs_mod, "_finalizers"), "OPS-REG: jobs-global registry")
        self.assertFalse(hasattr(common, "_JOB_FINALIZERS"), "OPS-REG: web-local registry")

    def test_one_process_registry(self) -> None:
        """OPS-REG: child processes are tracked by proc_registry alone."""
        self.assertFalse(hasattr(jobs_mod, "_local_procs"), "OPS-REG: second process registry")
        self.assertFalse(hasattr(jobs_mod, "tracked_local_pids"), "OPS-REG: second process registry")
        self.assertFalse(hasattr(common, "_ChildrenSetView"), "OPS-REG: unlocked registry shim")
        self.assertFalse(hasattr(common, "_children"), "OPS-REG: unlocked registry shim")


if __name__ == "__main__":
    unittest.main()
