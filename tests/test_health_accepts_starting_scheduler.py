"""`music-scout health` passes while a freshly booted scheduler runs its first pass (CI-5).

There is no fresh heartbeat until the first pass ends. The scheduler records
that it is "starting" with a grace deadline; health waives only the heartbeat
age check until then.
"""
from __future__ import annotations

import io
import json
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from music_scout import cli
from tests.scheduler_harness import make_cfg, run_scheduler


class HealthDuringBoot(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = make_cfg(Path(self.tmp.name))
        self.cfg.state_dir.mkdir(parents=True)
        storage_ok = mock.patch("music_scout.cli.storage.summary", return_value={"ok": True})
        storage_ok.start()
        self.addCleanup(storage_ok.stop)

    def _health(self) -> tuple[int, dict]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.cmd_health(self.cfg)
        return rc, json.loads(buf.getvalue())

    def _write(self, name: str, payload: dict) -> None:
        (self.cfg.state_dir / name).write_text(json.dumps(payload), encoding="utf-8")

    def _health_during_first_pass(self) -> tuple[int, dict]:
        seen: dict = {}

        def on_pass(_n: int) -> int:
            seen["rc"], seen["out"] = self._health()
            return 0

        run_scheduler(self.cfg, on_pass=on_pass)
        return seen["rc"], seen["out"]

    def test_first_boot_is_healthy_before_any_heartbeat(self) -> None:
        """CI-5: no heartbeat yet, first pass in flight -> healthy."""
        rc, out = self._health_during_first_pass()
        self.assertEqual(rc, 0, f"CI-5: booting scheduler reported unhealthy: {out['problems']}")

    def test_restart_with_stale_heartbeat_is_healthy_while_starting(self) -> None:
        """CI-5: a heartbeat left by the previous container life is not a failure during boot."""
        self._write("heartbeat.json", {"ts": int(time.time()) - 10 * 86_400, "status": "ok"})
        rc, out = self._health_during_first_pass()
        self.assertEqual(rc, 0, f"CI-5: restart reported unhealthy: {out['problems']}")

    def test_grace_window_expires(self) -> None:
        """CI-5 control: past the grace deadline a missing heartbeat is a problem again."""
        self._write("supervisor.json", {"status": "starting", "starting_until": int(time.time()) - 1})
        rc, _ = self._health()
        self.assertEqual(rc, 1)

    def test_starting_does_not_mask_other_problems(self) -> None:
        """CI-5 control: only the heartbeat age is waived while starting."""
        self._write("supervisor.json", {"status": "starting", "starting_until": int(time.time()) + 600})
        self._write("heartbeat.json", {"ts": int(time.time()), "status": "crashed", "error": "boom"})
        rc, out = self._health()
        self.assertEqual(rc, 1)
        self.assertEqual(len(out["problems"]), 1)


if __name__ == "__main__":
    unittest.main()
