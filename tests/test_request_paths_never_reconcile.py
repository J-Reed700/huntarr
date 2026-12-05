"""Request paths read job state; only the scheduler reconciles it (SEC-7, OPS-11).

A row whose process already finished (log footer ``exit=0``) stays ``running``
until the scheduler's reconciler settles it. GET/HEAD handlers and the job
read/launch API must never settle rows or run finalizers as a side effect.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from huntarr.jobs import Jobs
from tests.http_harness import LiveServer


def _insert_finished_running_row(cfg, job_id: str, kind: str = "huntarr", meta: dict | None = None) -> None:
    log = Path(cfg.state_db).parent / f"{job_id}.log"
    log.write_text(f"# huntarr job {job_id}\n# finished\nexit=0\n", encoding="utf-8")
    Jobs(cfg)._insert({
        "id": job_id, "kind": kind, "title": "t", "argv": ["x"], "mode": "run",
        "runner": "local", "pid": None, "log": str(log), "started_ts": int(time.time()),
        "meta": meta or {}, "origin": "ui",
    })


def _row(cfg, job_id: str) -> dict:
    con = sqlite3.connect(cfg.state_db)
    con.row_factory = sqlite3.Row
    try:
        r = dict(con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
    finally:
        con.close()
    r["meta"] = json.loads(r["meta"] or "{}")
    return r


class HttpReadsNeverReconcile(unittest.TestCase):
    def test_get_and_head_handlers_leave_job_rows_untouched(self) -> None:
        """SEC-7: GET/HEAD must not settle jobs or claim finalization."""
        with LiveServer() as srv:
            _insert_finished_running_row(srv.cfg, "j_run")
            con = sqlite3.connect(srv.cfg.state_db)
            con.execute(
                "INSERT INTO jobs(id, kind, title, argv, mode, runner, log, status, exit_code,"
                " started_ts, finished_ts, meta) VALUES('j_lib', 'library', 'remove', '[]', 'apply',"
                " 'beets', 'x.log', 'ok', 0, 1, 2, '{\"op\": \"remove\"}')")
            con.commit()
            con.close()
            for method, path in (
                ("GET", "/api/status"),
                ("HEAD", "/api/status"),
                ("GET", "/api/pulse"),
                ("GET", "/api/jobs"),
                ("HEAD", "/api/jobs"),
                ("GET", "/api/jobs/tail?id=j_run"),
                ("GET", "/api/jobs/tail?id=j_lib"),
            ):
                status, _ = srv.request(method, path)
                self.assertEqual(status, 200, f"{method} {path}")
                self.assertEqual(
                    _row(srv.cfg, "j_run")["status"], "running",
                    f"SEC-7: {method} {path} settled a job row",
                )
                self.assertNotIn(
                    "finalized_ts", _row(srv.cfg, "j_lib")["meta"],
                    f"SEC-7: {method} {path} ran a job finalizer",
                )


class JobApiNeverReconciles(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.cfg = SimpleNamespace(
            state_db=d / "huntarr.db", log_dir=d / "logs", beets_automation_dir=d / "auto",
            docker_sock=f"{d}/no.sock", beets_container="beets", beets_exec_user="abc",
        )
        _insert_finished_running_row(self.cfg, "j_other")

    def _assert_untouched(self, what: str) -> None:
        self.assertEqual(
            _row(self.cfg, "j_other")["status"], "running",
            f"OPS-11: {what} reconciled another job",
        )

    def test_read_methods_are_pure_reads(self) -> None:
        """OPS-11: get/list/running/running_count/tail never settle rows."""
        j = Jobs(self.cfg)
        self.assertEqual(j.get("j_other")["status"], "running")
        self._assert_untouched("get()")
        j.list()
        self._assert_untouched("list()")
        self.assertEqual([r["id"] for r in j.running()], ["j_other"])
        self._assert_untouched("running()")
        self.assertEqual(j.running_count(), 1)
        self._assert_untouched("running_count()")
        j.tail("j_other")
        self._assert_untouched("tail()")

    def test_start_beets_does_not_reconcile(self) -> None:
        """OPS-11: launching a beets job must not refresh other rows."""
        j = Jobs(self.cfg)
        j.docker = mock.MagicMock(available=True)
        j.docker.exec_run.return_value = {"exec_id": "e1"}
        res = j.start_beets(kind="beet", title="t", argv=["beet", "stats"])
        self.assertTrue(res["ok"], res)
        self._assert_untouched("start_beets()")

    def test_start_local_does_not_reconcile(self) -> None:
        """OPS-11: launching a local job must not refresh other rows."""
        j = Jobs(self.cfg)
        res = j.start_local(kind="huntarr", title="t", argv=[sys.executable, "-c", "pass"])
        self.assertTrue(res["ok"], res)
        self._assert_untouched("start_local()")
        deadline = time.monotonic() + 5
        while _row(self.cfg, res["job"]["id"])["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.02)


if __name__ == "__main__":
    unittest.main()
