"""Request paths read job state; only the scheduler reconciles it (SEC-7, OPS-11).

A row whose process already finished (log footer ``exit=0``) stays ``running``
until the scheduler's reconciler settles it. GET/HEAD handlers and the job
read/launch API must never settle rows or run finalizers as a side effect.
"""
from __future__ import annotations

import json
import logging
import socket
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from music_scout.clients import mb
from music_scout.services.jobs.manager import Jobs
from music_scout.web import router
from tests.http_harness import LiveServer
from tests.job_rows import seed_job
from tests.support.configs import make_cfg


def _insert_finished_running_row(cfg, job_id: str, kind: str = "music_scout", meta: dict | None = None) -> None:
    log = Path(cfg.state_db).parent / f"{job_id}.log"
    log.write_text(f"# music-scout job {job_id}\n# finished\nexit=0\n", encoding="utf-8")
    seed_job(cfg.state_db, id=job_id, kind=kind, argv=["x"], runner="local", log=str(log),
             meta=meta or {})


def _row(cfg, job_id: str) -> dict:
    con = sqlite3.connect(cfg.state_db)
    con.row_factory = sqlite3.Row
    try:
        r = dict(con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
    finally:
        con.close()
    r["meta"] = json.loads(r["meta"] or "{}")
    return r


_LOOPBACK = ("127.0.0.1", "::1", "localhost")


def _get_routes() -> list[str]:
    """Every registered GET route; a prefix route gets a dummy tail."""
    from music_scout.web import routes  # noqa: F401  (importing registers the routes)
    return sorted(path[:-1] + "x" if path.endswith("*") else path
                  for method, path, _role in router.routes() if method == "GET")


@contextmanager
def _offline():
    """Handlers run hermetically: loopback and unix sockets only, no children,
    and MusicBrainz is unavailable at once (its client otherwise retries with
    backoff and pushes back its process-wide rate limiter)."""
    real_connect, real_getaddrinfo = socket.socket.connect, socket.getaddrinfo

    def connect(sock, address):
        if sock.family == socket.AF_UNIX or address[0] in _LOOPBACK:
            return real_connect(sock, address)
        raise OSError(f"network disabled in this test: {address!r}")

    def getaddrinfo(host, *args, **kwargs):
        if host in _LOOPBACK:
            return real_getaddrinfo(host, *args, **kwargs)
        raise socket.gaierror(f"network disabled in this test: {host!r}")

    with mock.patch.object(socket.socket, "connect", connect), \
         mock.patch("socket.getaddrinfo", getaddrinfo), \
         mock.patch("subprocess.Popen", side_effect=OSError("no child processes in this test")), \
         mock.patch("music_scout.clients.mb.mb_get", side_effect=mb.MBUnavailable("offline in this test")):
        yield


class HttpReadsNeverReconcile(unittest.TestCase):
    def test_get_and_head_handlers_leave_job_rows_untouched(self) -> None:
        """SEC-7 (R1 MAJOR-2): no GET or HEAD handler settles a job or touches
        the finalization outbox. Every registered GET route is called, with
        both methods. A 4xx is fine (many routes need parameters), but a 500
        means the handler failed before its body ran (R2 NIT-4), and then the
        sweep proves nothing for that route."""
        self.maxDiff = None
        paths = _get_routes()
        self.assertIn("/api/jobs/tail", paths)
        # Handlers given no parameters log loudly; the job rows are the signal.
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        with LiveServer() as srv, _offline():
            _insert_finished_running_row(srv.cfg, "j_run")
            seed_job(srv.cfg.state_db, id="j_lib", kind="library", title="remove", mode="apply",
                     runner="beets", log="x.log", status="ok", exit_code=0, started_ts=1,
                     finished_ts=2, meta={"op": "remove"})
            calls = [("GET", "/api/jobs/tail?id=j_run")]
            calls += [(m, f"{p}?id=j_lib") for p in paths for m in ("GET", "HEAD")]
            failed = []
            for method, path in calls:
                if srv.request(method, path)[0] == 500:
                    failed.append(f"{method} {path}")
                run, lib = _row(srv.cfg, "j_run"), _row(srv.cfg, "j_lib")
                self.assertEqual(run["status"], "running",
                                 f"SEC-7: {method} {path} settled a job row")
                self.assertEqual(
                    (lib["finalize_state"], lib["finalize_attempts"]), ("pending", 0),
                    f"SEC-7: {method} {path} claimed a job's finalization",
                )
        self.assertEqual(failed, [], "R2 NIT-4: these handlers never reached their bodies")


class JobApiNeverReconciles(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.cfg = make_cfg(
            state_dir=d, beets_automation_dir=d / "auto",
            docker_sock=f"{d}/no.sock", beets_exec_user="abc",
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
        res = j.start_local(kind="music_scout", title="t", argv=[sys.executable, "-c", "pass"])
        self.assertTrue(res["ok"], res)
        self._assert_untouched("start_local()")
        deadline = time.monotonic() + 5
        while _row(self.cfg, res["job"]["id"])["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.02)


if __name__ == "__main__":
    unittest.main()
