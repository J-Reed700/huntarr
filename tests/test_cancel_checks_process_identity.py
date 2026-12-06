"""Cancel never signals a process that only shares a job's recorded PID.

With no in-process handle (huntarr restarted since the spawn), ``cancel``
sent the signal to the PID stored on the row. Liveness already compares the
process identity recorded at spawn, because PIDs recycle; cancel did not,
so it could kill an unrelated process group.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from huntarr.jobs import Jobs
from tests.job_rows import seed_job


class CancelIdentityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.cfg = SimpleNamespace(
            state_db=d / "huntarr.db", log_dir=d / "logs", beets_automation_dir=d / "auto",
            docker_sock=f"{d}/no.sock", beets_container="beets", beets_exec_user="abc",
        )
        log = d / "j.log"
        log.write_text("# huntarr job j\n", encoding="utf-8")
        self.other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                      start_new_session=True)
        self.addCleanup(self.other.wait)
        self.addCleanup(self.other.kill)
        seed_job(self.cfg.state_db, id="j", kind="huntarr", title="huntarr pass",
                 argv=[sys.executable, "-m", "huntarr.cli", "pass"], runner="local",
                 pid=self.other.pid, pid_identity="boot-A:100", log=str(log),
                 started_ts=int(time.time()))

    def test_a_recycled_pid_is_not_signalled(self) -> None:
        res = Jobs(self.cfg, pid_identity=lambda _pid: "boot-A:999").cancel("j")
        time.sleep(0.2)
        self.assertIsNone(self.other.poll(), "cancel killed a process that only shares the job's PID")
        self.assertFalse(res["ok"])

    def test_the_recorded_process_is_signalled(self) -> None:
        res = Jobs(self.cfg, pid_identity=lambda _pid: "boot-A:100").cancel("j")
        self.assertTrue(res["ok"], res)
        self.assertIsNotNone(self.other.wait(5))


if __name__ == "__main__":
    unittest.main()
