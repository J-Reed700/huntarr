"""Phase 3 unit tests: JobsRepo, JobLogStore, BeetsExecRunner/LocalProcessRunner,
AuthRepo, AuditRepo, and AppRuntime worker lifecycle.
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.core.config import MusicScoutConfig
from music_scout.data.auth import Auth
from music_scout.data.repos.audit import AuditRepo
from music_scout.data.repos.auth import AuthRepo
from music_scout.data.repos.jobs import JobsRepo
from music_scout.infra import db
from music_scout.services import count_backfill
from music_scout.services.jobs import manager as jobs
from music_scout.services.jobs import queue as job_queue
from music_scout.services.jobs.logs import JobLogStore, parse_progress
from music_scout.services.jobs.runners import BeetsExecRunner, LocalProcessRunner
from tests.support.configs import make_cfg

_RAW_JOB_SQL_RE = re.compile(r"\b(?:FROM|INTO|UPDATE)\s+jobs\b", re.IGNORECASE)
_RAW_AUTH_SQL_RE = re.compile(r"\b(?:FROM|INTO|UPDATE|JOIN)\s+(?:users|sessions)\b", re.IGNORECASE)
_RAW_AUDIT_SQL_RE = re.compile(r"\b(?:FROM|INTO|UPDATE)\s+audit\b", re.IGNORECASE)


def _cfg(root: Path) -> MusicScoutConfig:
    return make_cfg(
        state_dir=root / "state",
        log_dir=root / "logs",
        beets_automation_dir=root / "beets_auto",
        music_root=root / "music",
        quarantine_dir=root / "quarantine",
    )


class Phase3SQLIsolationTests(unittest.TestCase):
    def test_orchestrators_contain_no_raw_sql_for_extracted_tables(self) -> None:
        pkg = Path(__file__).resolve().parents[1] / "music_scout"
        self.assertIsNone(_RAW_JOB_SQL_RE.search((pkg / "services" / "jobs" / "manager.py").read_text("utf-8")))
        self.assertIsNone(_RAW_JOB_SQL_RE.search((pkg / "services" / "jobs" / "queue.py").read_text("utf-8")))
        self.assertIsNone(_RAW_AUTH_SQL_RE.search((pkg / "data" / "auth.py").read_text("utf-8")))
        self.assertIsNone(_RAW_AUDIT_SQL_RE.search((pkg / "data" / "audit.py").read_text("utf-8")))


class Phase3JobsRepoAndRunnersTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = _cfg(self.root)
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        db.open_music_scout_db(self.cfg.state_db).close()
        self.repo = JobsRepo(self.cfg.state_db)

    def test_jobs_repo_reserve_claim_prune_and_finalizer_cas(self) -> None:
        policy = job_queue.ConcurrencyPolicy(max_concurrent={"beets": 1, "local": 2}, max_queued=5)
        now = 1_700_000_000
        rec1 = {
            "id": "j1", "kind": "beet", "title": "one", "argv": ["beet", "ls"],
            "mode": "run", "runner": "beets", "log": "/tmp/j1.log",
            "started_ts": now, "queued_ts": now, "meta": {"exclusive": "lib"}, "origin": "ui",
        }
        ok, queued, err, blockers = self.repo.try_reserve_or_enqueue(
            policy, rec1, "beets", "lib", None, allow_queue=True,
            finished=frozenset(), probed=True, now=now,
        )
        self.assertTrue(ok and not queued and err is None and blockers == [])
        self.repo.activate_reservation("j1", exec_id="exec-1", keep_rows=2)

        rec2 = {
            "id": "j2", "kind": "beet", "title": "two", "argv": ["beet", "ls"],
            "mode": "run", "runner": "beets", "log": "/tmp/j2.log",
            "started_ts": now + 1, "queued_ts": now + 1, "meta": {"exclusive": "other"}, "origin": "ui",
        }
        ok2, queued2, _, _ = self.repo.try_reserve_or_enqueue(
            policy, rec2, "beets", "other", {"FOO": "bar"}, allow_queue=True,
            finished=frozenset(), probed=True, now=now + 1,
        )
        self.assertTrue(ok2 and queued2)
        self.assertEqual(self.repo.count_queued(), 1)

        # Finish j1, then claim j2
        self.repo.settle_running("j1", "ok", 0, now + 5)
        claimed, _ = self.repo.try_claim_next(policy, finished=frozenset(), now=now + 6)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], "j2")

        # Finalizer CAS on j1
        self.assertTrue(self.repo.claim_finalization("j1", 1, now + 35))
        self.assertFalse(self.repo.claim_finalization("j1", 1, now + 35))
        self.repo.finish_finalization("j1", 1, "done")
        row = self.repo.get_finalization_row("j1")
        self.assertEqual(row["finalize_state"], "done")

    def test_job_log_store_progress_and_prune(self) -> None:
        log_dir = self.cfg.log_dir / "jobs"
        log_dir.mkdir(parents=True, exist_ok=True)
        old_log = log_dir / "old.log"
        new_log = log_dir / "new.log"
        old_log.write_text("# header\n[4/10] processing\nexit=0\n", encoding="utf-8")
        new_log.write_text("50.0% complete\n", encoding="utf-8")
        stale_ts = time.time() - 20 * 86_400
        os.utime(old_log, (stale_ts, stale_ts))

        store = JobLogStore(log_dir, keep_days=14)
        self.assertEqual(store.exit_from_log(str(old_log)), 0)
        prog = parse_progress(old_log.read_text("utf-8"))
        self.assertEqual((prog["done"], prog["total"], prog["pct"]), (4, 10, 40.0))
        self.assertEqual(store.prune_logs(), 1)
        self.assertFalse(old_log.exists())
        self.assertTrue(new_log.exists())

    def test_beets_runner_injected_docker_and_local_runner(self) -> None:
        fake_docker = mock.MagicMock()
        fake_docker.available = True
        fake_docker.exec_run.return_value = {"exec_id": "ex-99", "exit_code": 0, "output": "killed 123"}
        fake_docker.exec_inspect.return_value = {"running": False, "exit_code": 0}

        runner = BeetsExecRunner(self.cfg, docker_client=fake_docker)
        self.assertTrue(runner.available)
        activated: list[tuple[str, str | None]] = []
        job = runner.launch(
            job_id="j_beet",
            kind="beet",
            title="test",
            argv=["beet", "ls"],
            mode="run",
            env={"A": "1"},
            activate=lambda jid, **kw: activated.append((jid, kw.get("exec_id"))) or {"id": jid},
        )
        self.assertEqual(job["id"], "j_beet")
        self.assertEqual(activated, [("j_beet", "ex-99")])
        self.assertEqual(runner.probe({"exec_id": "ex-99", "started_ts": 0}, None, now=100.0), (True, 0, "ok"))
        self.assertTrue(runner.cancel("j_beet", "TERM")["ok"])

        # Jobs also accepts injected docker_client cleanly
        jm = jobs.Jobs(self.cfg, docker_client=fake_docker)
        self.assertIs(jm.docker, fake_docker)

        # LocalProcessRunner launches short-lived python command and triggers exit callback
        local_runner = LocalProcessRunner(self.cfg.log_dir / "jobs")
        exits: list[tuple[str, str, int]] = []
        log_path = self.cfg.log_dir / "jobs" / "j_loc.log"
        res = local_runner.launch(
            job_id="j_loc",
            kind="music_scout",
            title="echo",
            argv=[sys.executable, "-c", "print('ok')"],
            mode="run",
            log_path=log_path,
            activate=lambda jid, **kw: {"id": jid, **kw},
            on_exit=lambda jid, st, rc: exits.append((jid, st, rc)),
        )
        self.assertEqual(res["id"], "j_loc")
        deadline = time.monotonic() + 5.0
        while not exits and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(exits, [("j_loc", "ok", 0)])
        self.assertEqual(JobLogStore.exit_from_log(str(log_path)), 0)


class Phase3AuthAuditAndRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = _cfg(self.root)
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        db.open_music_scout_db(self.cfg.state_db).close()

    def test_auth_repo_and_audit_repo_roundtrip(self) -> None:
        repo = AuthRepo(self.cfg.state_db)
        try:
            self.assertEqual(repo.user_count(), 0)
            uid = repo.insert_first_admin(username="alice", display="Alice", pw_hash="h1", now=100)
            self.assertIsNotNone(uid)
            self.assertIsNone(repo.insert_first_admin(username="bob", display="Bob", pw_hash="h2", now=101))
            self.assertIsNone(
                repo.insert_user(
                    username="alice", display="Dup", role="viewer", pw_hash="h",
                    now=102, must_change_pw=False, created_by="alice",
                )
            )
            self.assertTrue(
                repo.complete_login(
                    user_id=uid, expected_pw="h1", upgraded_pw=None,
                    sid="sid12345678", now=200, ttl=600, remember=False, ua="ua", ip="127.0.0.1",
                )
            )
            sess = repo.session_user_for_sid("sid12345678")
            self.assertIsNotNone(sess)
            self.assertEqual(sess["username"], "alice")
            self.assertEqual(repo.revoke_session_prefix("sid12345", user_id=uid), 1)
        finally:
            repo.close()

        conn = db.open_music_scout_db(self.cfg.state_db)
        try:
            audit_repo = AuditRepo(conn)
            self.assertTrue(audit_repo.append(1000, "alice", "admin", "auth.login", "alice", "", "127.0.0.1", True))
            self.assertTrue(audit_repo.append(1001, "anonymous", "", "auth.login", "bob", "bad pw", "127.0.0.1", False))
            res = audit_repo.query_rows(user="alice", action="login")
            self.assertEqual(res["total"], 1)
            self.assertEqual(res["rows"][0]["user"], "alice")
        finally:
            conn.close()

        # Auth still enforces high-level policy through AuthRepo
        with Auth(self.cfg.state_db) as store:
            self.assertFalse(store.setup_required)
            self.assertEqual(store.user_count(), 1)

    def test_app_runtime_starts_housekeeps_and_stops_cleanly(self) -> None:
        from music_scout.services import downloads
        from music_scout.services.runtime import AppRuntime

        dl_worker = downloads.DownloadBundleWorker()
        bf_worker = count_backfill.TrackCountBackfillWorker(max_pending=8)
        rt = AppRuntime(self.cfg, download_worker=dl_worker, count_backfill_worker=bf_worker)

        summary = rt.start()
        self.assertTrue(rt.started)
        self.assertEqual(summary, {"failed": 0, "removed": 0, "queued": 0})
        rt.housekeep()
        rt.stop(timeout=1.0)
        self.assertFalse(rt.started)

        # Backwards-compatible count_backfill & downloads worker start/stop entrypoints
        count_backfill.start()
        count_backfill.stop(timeout=0.5)
        count_backfill.start()
        downloads.stop_worker(timeout=0.5)


if __name__ == "__main__":
    unittest.main()
