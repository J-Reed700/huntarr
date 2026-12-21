"""``lock_busy_streak`` counts only cycles whose pass-lock holder is unknown
(review R2 MINOR-B, OPS-6, R3 MINOR-1).

The streak is the wedge signal: health turns unhealthy at 4 and an alert
fires. Two kinds of cycle say nothing about a wedge, so they do not count.
One is a cycle started early by a UI request. The other is a cycle while a
live, tracked UI pass job holds the lock, within the time the scheduler
allows a pass of its own: that holder is known, and a pass would only exit
3, so none is spawned. Neither may hide a real wedge: once the lock holder
is unknown, or the UI pass job has outlived that time, cycles count again.
"""
from __future__ import annotations

import io
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest import mock

from music_scout import cli, scheduler
from music_scout.core import lock
from music_scout.infra import proc_registry
from music_scout.services.jobs import manager as jobs
from tests.job_rows import seed_job
from tests.scheduler_harness import FakeClock, make_cfg, run_scheduler

_INTERVAL = 300


class _PassIgnoringSigterm:
    """A scheduler pass child that only SIGKILL ends; notes when that came."""

    pid = 999_999

    def __init__(self, clock: FakeClock) -> None:
        self._clock = clock
        self.killed_at: float | None = None

    def poll(self) -> int | None:
        return None if self.killed_at is None else -9

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        self.killed_at = self._clock.t

    def wait(self, timeout: float | None = None) -> int:
        return -9


class StreakCountsOnlyUnknownHolders(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = make_cfg(Path(self.tmp.name), interval=_INTERVAL)
        self.cfg.state_dir.mkdir(parents=True)
        self.pass_lock = self.cfg.state_dir / "music_scout.lock"
        self.holder = ExitStack()
        self.addCleanup(self.holder.close)

    def _hold_the_pass_lock(self) -> None:
        self.holder.enter_context(lock.hold(self.pass_lock))

    def _lock_busy_rc(self, _n: int) -> int:
        return 3 if lock.is_locked(self.pass_lock) else 0

    def _streak(self) -> int:
        return json.loads((self.cfg.state_dir / "supervisor.json").read_text())["lock_busy_streak"]

    def _healthy(self) -> bool:
        (self.cfg.state_dir / "heartbeat.json").write_text(
            json.dumps({"ts": time.time(), "status": "ok"}))
        with mock.patch("music_scout.cli.storage.summary", return_value={"ok": True}), \
             redirect_stdout(io.StringIO()):
            return cli.cmd_health(self.cfg) == 0

    def _seed_pass_job(self, job_id: str, **cols) -> None:
        seed_job(self.cfg.state_db, id=job_id, kind="music_scout",
                 meta={"exclusive": jobs.PASS_EXCLUSIVE}, **cols)

    def _live_pass_job(self, job_id: str, **cols):
        """Start a UI pass job's process, alive and tracked as start_local
        leaves it; the returned callable records its row."""
        child = proc_registry.spawn([sys.executable, "-c", "import time; time.sleep(60)"],
                                    tag=jobs._proc_tag(job_id))
        self.addCleanup(proc_registry.unregister, child)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return lambda: self._seed_pass_job(job_id, pid=child.pid, **cols)

    def _wedge_alerts(self, alerts: mock.MagicMock) -> int:
        return sum("wedged" in c.args[0] for c in alerts.call_args_list)

    def test_a_live_ui_pass_job_holding_the_lock_is_not_a_wedge(self) -> None:
        """R2 OPS-6: an hour-long UI pass job (12 cycles at 300 s) spawns no
        rc-3 passes, keeps the streak at 0 and leaves health OK."""
        self._live_pass_job("j_pass")()
        self._hold_the_pass_lock()
        spawned = run_scheduler(self.cfg, cycles=99, on_pass=self._lock_busy_rc,
                                clock=FakeClock(stop_at=12 * _INTERVAL - 1))
        self.assertEqual(spawned.call_count, 0, "R2 OPS-6: passes spawned only to exit 3")
        self.assertEqual(self._streak(), 0, "R2 OPS-6: a known, live holder counted as a wedge")
        self.assertTrue(self._healthy(), "R2 OPS-6: health unhealthy during a UI pass job")

    def test_a_ui_pass_job_hung_past_the_pass_budget_counts(self) -> None:
        """R3 MINOR-1: a UI pass job alive for a day, far past what the
        scheduler allows a pass of its own, is hung: its cycles spawn their
        passes and count, and the wedge alert fires once, at streak 4."""
        self._live_pass_job("j_hung", started_ts=int(time.time()) - 86_400)()
        self._hold_the_pass_lock()
        alerts = mock.MagicMock()
        spawned = run_scheduler(self.cfg, cycles=99, on_pass=self._lock_busy_rc, alerts=alerts,
                                clock=FakeClock(stop_at=4 * _INTERVAL - 1))
        self.assertEqual(spawned.call_count, 4)
        self.assertEqual(self._streak(), 4, "R3 MINOR-1: a hung UI pass job hid the wedge")
        self.assertEqual(self._wedge_alerts(alerts), 1, "R3 MINOR-1: no wedge alert")
        self.assertFalse(self._healthy())

    def _one_cycle_under_a_pass_job_aged(self, age_s: float) -> tuple[int, int]:
        """(passes spawned, streak) after one cycle while a live UI pass job
        started *age_s* ago holds the lock."""
        self._live_pass_job("j_pass", started_ts=int(time.time() - age_s))()
        self._hold_the_pass_lock()
        spawned = run_scheduler(self.cfg, cycles=99, on_pass=self._lock_busy_rc,
                                clock=FakeClock(stop_at=_INTERVAL - 1))
        return spawned.call_count, self._streak()

    def test_the_pass_budget_is_how_long_a_scheduler_pass_may_live(self) -> None:
        """R3 MINOR-1: the budget is the moment the scheduler SIGKILLs a pass
        of its own that ignores both its deadline and SIGTERM."""
        clock = FakeClock(stop_at=float("inf"))
        child = _PassIgnoringSigterm(clock)
        with mock.patch("music_scout.scheduler.proc_registry.spawn", return_value=child), \
             mock.patch("music_scout.scheduler.proc_registry.unregister"), \
             mock.patch("music_scout.scheduler.time.monotonic", side_effect=clock.monotonic), \
             mock.patch("music_scout.scheduler.time.sleep", side_effect=clock.wait), \
             mock.patch.object(scheduler._stop_event, "wait", side_effect=clock.wait):
            self.assertEqual(scheduler._run_pass_child(self.cfg), -9)
        self.assertAlmostEqual(child.killed_at, scheduler._pass_budget_s(self.cfg), delta=1.0)

    def test_a_ui_pass_job_is_exempt_for_all_of_the_pass_budget(self) -> None:
        """R3 MINOR-1: the exemption covers a scheduler pass's whole life:
        its deadline and both kill graces."""
        age = scheduler._pass_budget_s(self.cfg) - 60
        self.assertEqual(self._one_cycle_under_a_pass_job_aged(age), (0, 0),
                         "R3 MINOR-1: a UI pass job inside the budget counted as hung")

    def test_a_ui_pass_job_just_past_the_pass_budget_counts(self) -> None:
        """R3 MINOR-1: and not a minute more."""
        age = scheduler._pass_budget_s(self.cfg) + 60
        self.assertEqual(self._one_cycle_under_a_pass_job_aged(age), (1, 1),
                         "R3 MINOR-1: a UI pass job past the budget still exempt")

    def test_a_holder_without_a_live_job_still_counts(self) -> None:
        """R2 OPS-6: a pass job row whose process is gone does not explain the
        busy lock, so every cycle spawns its pass and the streak builds."""
        self._seed_pass_job("j_gone", pid=None)
        self._hold_the_pass_lock()
        with mock.patch("music_scout.scheduler._housekeep"):   # leave the stale row 'running'
            spawned = run_scheduler(self.cfg, cycles=99, on_pass=self._lock_busy_rc,
                                    clock=FakeClock(stop_at=5 * _INTERVAL - 1))
        self.assertEqual(spawned.call_count, 5)
        self.assertEqual(self._streak(), 5, "R2 OPS-6: an untracked holder no longer counts")
        self.assertFalse(self._healthy())

    def test_a_failed_check_for_a_ui_pass_job_counts(self) -> None:
        """R3 NIT-1: when the jobs table cannot be read the holder is
        unknown, so every cycle spawns its pass and the streak builds."""
        self._hold_the_pass_lock()
        with mock.patch("music_scout.services.jobs.manager.Jobs.exclusive_running",
                        side_effect=sqlite3.OperationalError("database is locked")):
            spawned = run_scheduler(self.cfg, cycles=99, on_pass=self._lock_busy_rc,
                                    clock=FakeClock(stop_at=5 * _INTERVAL - 1))
        self.assertEqual(spawned.call_count, 5)
        self.assertEqual(self._streak(), 5, "R3 NIT-1: a failed check hid the wedge")

    def test_cycles_that_do_not_count_do_not_repeat_the_wedge_alert(self) -> None:
        """R2 OPS-6: after a wedge alert at streak 4, cycles under a live UI
        pass job leave the streak at 4 and send no further alerts."""
        alerts = mock.MagicMock()
        self._hold_the_pass_lock()
        # the job's row appears after cycle 4
        events = {4 * _INTERVAL - 10: self._live_pass_job("j_pass")}
        run_scheduler(self.cfg, cycles=99, on_pass=self._lock_busy_rc, alerts=alerts,
                      clock=FakeClock(stop_at=10 * _INTERVAL - 1, events=events))
        self.assertEqual(self._streak(), 4)
        self.assertEqual(self._wedge_alerts(alerts), 1,
                         "R2 OPS-6: the wedge alert repeated every cycle")

    def test_a_requested_cycle_exempts_only_itself(self) -> None:
        """R2 MINOR-B: after a requested pass loses the lock to an untracked
        holder, the scheduled cycles that follow count toward the streak."""
        def on_pass(n: int) -> int:
            if n == 2:                       # the requested pass loses the race
                self._hold_the_pass_lock()
            return self._lock_busy_rc(n)

        marker = self.cfg.state_dir / "pass_requested"
        clock = FakeClock(stop_at=6 * _INTERVAL - 1, events={10: marker.touch})
        spawned = run_scheduler(self.cfg, cycles=99, on_pass=on_pass, clock=clock)
        self.assertEqual(spawned.call_count, 7, "1 scheduled, 1 requested, 5 scheduled")
        self.assertEqual(self._streak(), 5,
                         "R2 MINOR-B: a past request kept exempting scheduled cycles")
        self.assertFalse(self._healthy())


if __name__ == "__main__":
    unittest.main()
