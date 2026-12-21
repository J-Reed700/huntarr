"""``music-scout health`` notices stuck housekeeping (review R2 NIT-3, R3 NIT-1).

Housekeeping reaps zombies, settles jobs and drains their finalizers on its
own thread, so a hung run no longer delays the supervisor, and so nothing
else shows it. Each finished run stamps ``housekeeping_ts`` in
supervisor.json, which has a stamp from its first write at boot on. Health
is unhealthy once that stamp is older than ``cli.HOUSEKEEPING_STALE_S``.
"""
from __future__ import annotations

import io
import json
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from music_scout import cli, scheduler
from music_scout.core import domain
from tests.scheduler_harness import make_cfg, run_scheduler


class _StateDir(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = make_cfg(Path(self.tmp.name))
        self.cfg.state_dir.mkdir(parents=True)

    def _supervisor(self) -> dict:
        try:
            return json.loads((self.cfg.state_dir / "supervisor.json").read_text())
        except (OSError, ValueError):
            return {}


class HousekeepingStamp(_StateDir):
    def test_each_run_stamps_its_end_and_keeps_the_cycle_state(self) -> None:
        """R2 NIT-3: the housekeeping thread stamps supervisor.json; neither
        writer drops the other's fields."""
        wall = {"t": 1_000.0}
        seen: dict = {}

        def on_pass(_n: int) -> int:
            wall["t"] = 2_000.0
            deadline = time.monotonic() + 5
            while self._supervisor().get("housekeeping_ts") != 2_000 \
                    and time.monotonic() < deadline:
                time.sleep(0.01)
            seen["mid_pass"] = self._supervisor()
            return 0

        with mock.patch("music_scout.scheduler.time.time", side_effect=lambda: wall["t"]), \
             mock.patch.object(scheduler, "JOB_REFRESH_EVERY", 0.01):
            run_scheduler(self.cfg, on_pass=on_pass)
        mid = seen["mid_pass"]
        self.assertEqual(mid.get("housekeeping_ts"), 2_000,
                         "R2 NIT-3: a housekeeping run did not stamp its end")
        self.assertEqual(mid.get("status"), "starting", "the stamp dropped the boot state")
        end = self._supervisor()
        self.assertEqual(end.get("rc"), 0)
        self.assertEqual(end.get("housekeeping_ts"), 2_000, "the cycle write dropped the stamp")

    def test_runs_reach_the_file_at_most_once_a_minute(self) -> None:
        """R3 NIT-2: a stamp write is durable (fsynced) and runs finish every
        5 s, so a run's stamp is stored only once the stored one is a minute
        old. Cycle writes are not held back, and carry the newest stamp."""
        wall = {"t": 0.0}
        with mock.patch("music_scout.scheduler.time.time", side_effect=lambda: wall["t"]), \
             mock.patch("music_scout.scheduler.domain.atomic_write_json",
                        wraps=domain.atomic_write_json) as write:
            supervisor = scheduler._SupervisorFile(self.cfg)
            supervisor.set_cycle({"status": "starting"})
            lag = 0.0
            for run in range(1, 721):                  # an hour of runs, 5 s apart
                wall["t"] = run * 5.0
                supervisor.housekeeping_done()
                lag = max(lag, wall["t"] - self._supervisor()["housekeeping_ts"])
            stamp_writes = write.call_count - 1
            wall["t"] += 1
            supervisor.set_cycle({"status": "running"})
        self.assertLessEqual(stamp_writes, 60, "R3 NIT-2: the stamp is stored after every run")
        self.assertLess(lag, 60, "the stored stamp fell a minute behind the last run")
        self.assertEqual(self._supervisor(), {"status": "running", "housekeeping_ts": 3600},
                         "the cycle write did not carry the newest stamp")

    def test_a_failed_write_does_not_count_as_stored(self) -> None:
        """R4-5: a stamp write that fails leaves the stored stamp as it was,
        so the next run writes its stamp rather than waiting out the throttle."""
        wall = {"t": 0.0}
        real_write = domain.atomic_write_json
        failures = [OSError("disk full")]

        def write(*args: object, **kwargs: object) -> None:
            if failures:
                raise failures.pop()
            real_write(*args, **kwargs)

        with mock.patch("music_scout.scheduler.time.time", side_effect=lambda: wall["t"]):
            supervisor = scheduler._SupervisorFile(self.cfg)
            supervisor.set_cycle({"status": "running"})
            with mock.patch("music_scout.scheduler.domain.atomic_write_json", side_effect=write), \
                 self.assertLogs("music_scout.scheduler", "WARNING"):
                wall["t"] = float(scheduler.HOUSEKEEPING_STAMP_EVERY_S)
                supervisor.housekeeping_done()          # due; its write fails
                wall["t"] += 5
                supervisor.housekeeping_done()          # the next run
        self.assertEqual(failures, [], "the first stamp write was never attempted")
        self.assertEqual(self._supervisor().get("housekeeping_ts"), int(wall["t"]),
                         "R4-5: a failed stamp write counted as stored")

    def test_the_boot_write_already_has_a_stamp(self) -> None:
        """R3 NIT-1: a first housekeeping run that never ends still shows,
        since the stamp starts at boot. Health reads a missing stamp as
        healthy (a file from before stamps existed); this is what makes that
        safe."""
        release = threading.Event()
        self.addCleanup(release.set)
        seen: dict = {}

        def on_pass(_n: int) -> int:
            seen["mid_pass"] = self._supervisor()
            return 0

        with mock.patch("music_scout.scheduler._housekeep", side_effect=lambda _cfg: release.wait(30)):
            run_scheduler(self.cfg, on_pass=on_pass)
        release.set()
        for thread in threading.enumerate():
            if thread.name == "housekeeping":   # the released run may stamp supervisor.json
                thread.join(5)
        mid = seen["mid_pass"]
        self.assertEqual(mid.get("status"), "starting")
        self.assertIsInstance(mid.get("housekeeping_ts"), int,
                              "R3 NIT-1: the boot write has no housekeeping stamp")
        self.assertEqual(mid["starting_until"] - mid["ts"],
                         int(scheduler._pass_budget_s(self.cfg)),
                         "R4-5: a boot is not given the whole pass budget to start")


class HealthFlagsStaleHousekeeping(_StateDir):
    def _health(self, housekeeping_age_s: float) -> tuple[int, dict]:
        now = time.time()
        (self.cfg.state_dir / "heartbeat.json").write_text(
            json.dumps({"ts": now, "status": "ok"}))
        (self.cfg.state_dir / "supervisor.json").write_text(json.dumps(
            {"status": "running", "ts": int(now),
             "housekeeping_ts": int(now - housekeeping_age_s)}))
        buf = io.StringIO()
        with mock.patch("music_scout.cli.storage.summary", return_value={"ok": True}), \
             redirect_stdout(buf):
            rc = cli.cmd_health(self.cfg)
        return rc, json.loads(buf.getvalue())

    def test_stale_housekeeping_is_unhealthy(self) -> None:
        """R2 NIT-3: housekeeping that stopped finishing runs turns health red."""
        rc, out = self._health(cli.HOUSEKEEPING_STALE_S + 60)
        self.assertEqual(rc, 1, "R2 NIT-3: stuck housekeeping reported healthy")
        self.assertEqual(len(out["problems"]), 1)
        self.assertIn("housekeeping", out["problems"][0])

    def test_a_long_running_finalize_is_still_healthy(self) -> None:
        """A run that has taken ten minutes (a slow finalizer, docker calls at
        their timeout) is slow, not stuck, even read through a stored stamp
        that lags the run before it by all the write throttle allows (R3 NIT-2)."""
        rc, out = self._health(600 + scheduler.HOUSEKEEPING_STAMP_EVERY_S)
        self.assertEqual(rc, 0, out["problems"])


if __name__ == "__main__":
    unittest.main()
