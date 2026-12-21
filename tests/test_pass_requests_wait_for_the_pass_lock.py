"""A UI pass request is not lost when its pass cannot run (review R1 MAJOR-1, OPS-6).

While another holder (a UI flagged-pass job) has the pass lock, a pass exits 3
at once. The scheduler leaves the request pending until the lock is free.
When a requested pass still could not run (it lost the race for the lock, or
the spawn failed), the request is put back and retried later. Requested
passes that find the lock busy say nothing about a wedged pass, so they do
not count toward ``lock_busy_streak``.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from music_scout import scheduler
from music_scout.core import lock
from music_scout.infra import proc_registry
from tests.scheduler_harness import FakeClock, make_cfg, run_scheduler

_MARKER = "pass_requested"


class RequestsSurviveABusyPassLock(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = make_cfg(Path(self.tmp.name))
        self.cfg.state_dir.mkdir(parents=True)
        self.marker = self.cfg.state_dir / _MARKER
        self.slice = 0

    def _idle(self, events: dict[int, callable], stop_at: int = 60):
        """Idle slices return at once; run ``events[n]`` on slice *n*, stop at *stop_at*."""
        def wait(_timeout=None) -> bool:
            self.slice += 1
            events.get(self.slice, lambda: None)()
            if self.slice >= stop_at:
                scheduler._stop_event.set()
                return True
            return False
        return wait

    def _supervisor(self) -> dict:
        return json.loads((self.cfg.state_dir / "supervisor.json").read_text())

    def test_a_requested_pass_that_exits_3_keeps_the_request(self) -> None:
        """R1 MAJOR-1: rc 3 neither loses the request nor counts as a wedge."""
        spawned = run_scheduler(self.cfg, cycles=99, on_pass=lambda n: 0 if n == 1 else 3,
                                idle_wait=self._idle({3: self.marker.touch}))
        self.assertTrue(self.marker.exists(), "R1 MAJOR-1: request lost when its pass exited 3")
        self.assertEqual(self._supervisor()["lock_busy_streak"], 0,
                         "R1 MAJOR-1: a requested pass counted toward the wedge streak")
        self.assertEqual(spawned.call_count, 2, "a failed request is retried at once")

    def test_a_kept_request_is_served_by_a_later_pass(self) -> None:
        """R1 MAJOR-1: the request put back after rc 3 starts another pass."""
        rcs = {1: 0, 2: 3, 3: 0}
        with mock.patch.object(scheduler, "REQUEST_RETRY_S", 0.0):
            spawned = run_scheduler(self.cfg, cycles=99, on_pass=rcs.__getitem__,
                                    idle_wait=self._idle({3: self.marker.touch}))
        self.assertEqual(spawned.call_count, 3, "R1 MAJOR-1: the kept request never ran")
        self.assertFalse(self.marker.exists())

    def test_a_request_waits_while_the_pass_lock_is_held(self) -> None:
        """R1 MAJOR-1: no requested pass starts until the lock holder lets go."""
        holder = ExitStack()
        self.addCleanup(holder.close)
        pass_lock = self.cfg.state_dir / "music_scout.lock"
        started_at: dict[int, int] = {}

        def on_pass(n: int) -> int:
            started_at[n] = self.slice
            return 3 if lock.is_locked(pass_lock) else 0

        events = {3: lambda: (holder.enter_context(lock.hold(pass_lock)), self.marker.touch()),
                  10: holder.close}
        spawned = run_scheduler(self.cfg, cycles=99, on_pass=on_pass, idle_wait=self._idle(events))
        self.assertEqual(spawned.call_count, 2)
        self.assertGreaterEqual(started_at[2], 10,
                                "R1 MAJOR-1: a requested pass started while the lock was held")
        self.assertFalse(self.marker.exists(), "the request was not served once the lock freed")

    def test_a_request_whose_pass_fails_to_spawn_is_kept(self) -> None:
        """R1 MAJOR-1: a spawn failure (EAGAIN, ENOMEM) does not drop the request."""
        real_spawn, attempts = proc_registry.spawn, []

        def flaky_spawn(*args, **kwargs):
            attempts.append(1)
            if len(attempts) == 2:
                raise OSError(11, "Resource temporarily unavailable")
            return real_spawn(*args, **kwargs)

        with mock.patch("music_scout.scheduler.proc_registry.spawn", side_effect=flaky_spawn):
            run_scheduler(self.cfg, cycles=99, idle_wait=self._idle({3: self.marker.touch}))
        self.assertEqual(len(attempts), 2, "a failed request is retried at once")
        self.assertTrue(self.marker.exists(), "R1 MAJOR-1: request lost when its pass failed to spawn")

    def test_a_pass_that_runs_ends_the_retry_back_off(self) -> None:
        """R2 MINOR-B: after a requested pass exits 3, a later pass runs (rc 0);
        a fresh request then starts within one poll slice, not after 30 s."""
        started_at: dict[int, float] = {}

        def on_pass(n: int) -> int:
            started_at[n] = clock.t
            return 3 if n == 2 else 0

        clock = FakeClock(stop_at=200, events={10: self.marker.touch, 45: self.marker.touch})
        run_scheduler(self.cfg, cycles=99, on_pass=on_pass, clock=clock)
        self.assertEqual(started_at[2], 10)
        self.assertEqual(started_at[3], 10 + scheduler.REQUEST_RETRY_S, "the kept request")
        self.assertLessEqual(started_at[4] - 45, scheduler.REQUEST_POLL_S,
                             "R2 MINOR-B: a fresh request waited out a stale back-off")


if __name__ == "__main__":
    unittest.main()
