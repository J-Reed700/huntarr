"""The web layer requests passes; only the scheduler spawns them (OPS-6).

A request is a durable, coalesced ``pass_requested`` marker in the state dir.
The scheduler consumes it when it starts a pass, and starts one promptly
when the marker appears while it is idle or mid-pass.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from music_scout.web import common
from tests.http_harness import LiveServer
from tests.scheduler_harness import make_cfg, run_scheduler

_MARKER = "pass_requested"


class WebRequestsPasses(unittest.TestCase):
    def test_pass_route_records_a_request_instead_of_spawning(self) -> None:
        """OPS-6: POST /api/pass never forks a pass from the web server."""
        with LiveServer() as srv, mock.patch("subprocess.Popen") as popen:
            for _ in range(3):
                status, _ = srv.request("POST", "/api/pass", {})
                self.assertEqual(status, 200)
            popen.assert_not_called()
            self.assertTrue((srv.state_dir / _MARKER).is_file(), "OPS-6: pass request not recorded")

    def test_a_request_that_cannot_be_recorded_is_logged(self) -> None:
        """R1 NIT-6: a lost request is reported, not silent."""
        with tempfile.TemporaryDirectory() as d:
            cfg = SimpleNamespace(state_dir=Path(d) / "missing")
            with self.assertLogs("music_scout.pass_trigger", "WARNING"):
                self.assertFalse(common.request_pass(cfg))


class SchedulerConsumesRequests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = make_cfg(Path(self.tmp.name))
        self.cfg.state_dir.mkdir(parents=True)
        self.marker = self.cfg.state_dir / _MARKER

    def _idle_wait_until_stop(self, limit: int = 50):
        """Each idle slice returns at once; give up (stop) after *limit* slices."""
        calls = {"n": 0}

        def wait(_timeout=None) -> bool:
            calls["n"] += 1
            if calls["n"] >= limit:
                from music_scout import scheduler
                scheduler._stop_event.set()
                return True
            return False
        return wait

    def test_request_during_a_pass_starts_the_next_pass_right_after(self) -> None:
        """OPS-6: a request that arrives mid-pass triggers a pass without waiting the interval."""
        def on_pass(n: int) -> int:
            if n == 1:
                self.marker.touch()
            return 0

        spawned = run_scheduler(self.cfg, cycles=2, on_pass=on_pass,
                                idle_wait=self._idle_wait_until_stop())
        self.assertEqual(spawned.call_count, 2, "OPS-6: requested pass never started")
        self.assertFalse(self.marker.exists(), "OPS-6: request not consumed")

    def test_requests_coalesce_into_the_pass_that_starts(self) -> None:
        """OPS-6: a request pending when a pass starts is satisfied by that pass."""
        self.marker.touch()
        spawned = run_scheduler(self.cfg, cycles=2, idle_wait=self._idle_wait_until_stop())
        self.assertEqual(spawned.call_count, 1, "OPS-6: stale request caused an extra pass")
        self.assertFalse(self.marker.exists(), "OPS-6: request not consumed by the pass")


if __name__ == "__main__":
    unittest.main()
