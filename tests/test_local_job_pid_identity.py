"""A local job's liveness is its process identity, not a bare PID (OPS-3).

After a restart the job's PID may belong to an unrelated process. Liveness
must compare the (boot id, start time) recorded at spawn with the live one.
"""
from __future__ import annotations

import importlib
import importlib.util
import inspect
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from huntarr.jobs import Jobs


class PidIdentity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.cfg = SimpleNamespace(
            state_db=d / "huntarr.db", log_dir=d / "logs", beets_automation_dir=d / "auto",
            docker_sock=f"{d}/no.sock", beets_container="beets", beets_exec_user="abc",
        )
        self.log = d / "j.log"
        self.log.write_text("# huntarr job j\n", encoding="utf-8")

    def _insert_orphan_row(self, **extra) -> None:
        Jobs(self.cfg)._insert({
            "id": "j", "kind": "huntarr", "title": "huntarr pass",
            "argv": [sys.executable, "-m", "huntarr.cli", "pass"], "mode": "run",
            "runner": "local", "pid": os.getpid(), "log": str(self.log),
            "started_ts": int(time.time()), "meta": {}, **extra,
        })

    def _require_probe_injection(self) -> None:
        self.assertIn("pid_identity", inspect.signature(Jobs).parameters,
                      "OPS-3: Jobs has no injectable process-identity probe")

    def test_recycled_pid_without_recorded_identity_is_lost(self) -> None:
        """OPS-3: a live but unverifiable PID must not keep an orphaned job running."""
        self._insert_orphan_row()
        Jobs(self.cfg).refresh()
        self.assertEqual(Jobs(self.cfg).get("j")["status"], "lost",
                         "OPS-3: recycled PID kept the job running")

    def test_identity_mismatch_is_lost_and_match_is_running(self) -> None:
        """OPS-3: same boot + start time -> running; anything else -> lost."""
        self._require_probe_injection()
        self._insert_orphan_row(pid_identity="boot-A:100")
        Jobs(self.cfg, pid_identity=lambda _pid: "boot-A:100").refresh()
        self.assertEqual(Jobs(self.cfg).get("j")["status"], "running")
        Jobs(self.cfg, pid_identity=lambda _pid: "boot-A:999").refresh()
        self.assertEqual(Jobs(self.cfg).get("j")["status"], "lost")

    def test_spawn_records_identity(self) -> None:
        """OPS-3: start_local stores the child's identity for later comparison."""
        self._require_probe_injection()
        j = Jobs(self.cfg, pid_identity=lambda pid: f"boot-A:{pid}")
        res = j.start_local(kind="huntarr", title="t", argv=[sys.executable, "-c", "pass"])
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["job"]["pid_identity"], f"boot-A:{res['job']['pid']}")
        deadline = time.monotonic() + 5
        while j.get(res["job"]["id"])["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.02)

    def test_probe_reads_boot_id_and_start_time_from_proc(self) -> None:
        """OPS-3: identity = boot_id + /proc/<pid>/stat field 22 (comm may hold ') ')."""
        self.assertIsNotNone(importlib.util.find_spec("huntarr.proc_identity"),
                             "OPS-3: no process-identity probe module")
        proc_identity = importlib.import_module("huntarr.proc_identity")
        root = Path(self.tmp.name) / "proc"
        (root / "sys" / "kernel" / "random").mkdir(parents=True)
        (root / "sys" / "kernel" / "random" / "boot_id").write_text("b00t-1d\n")
        (root / "42").mkdir()
        fields = ["S", "1"] + [str(n) for n in range(5, 22)] + ["777000"] + ["0"] * 30
        (root / "42" / "stat").write_text("42 (we ird) name) " + " ".join(fields) + "\n")
        self.assertEqual(proc_identity.identity(42, proc_root=root), "b00t-1d:777000")
        self.assertIsNone(proc_identity.identity(43, proc_root=root))
        self.assertIsNone(proc_identity.identity(42, proc_root=root / "missing"))


if __name__ == "__main__":
    unittest.main()
