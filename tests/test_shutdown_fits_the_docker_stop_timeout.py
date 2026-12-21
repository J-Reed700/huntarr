"""Shutdown finishes well inside Docker's stop timeout (review R2 NIT-2, R3 NIT-3).

``docker stop`` sends SIGTERM, then SIGKILL after 10 s (the default; the
compose file sets no ``stop_grace_period``). The supervisor's worst case,
from its own constants: it notices SIGTERM within one pass-poll slice,
gives the pass child ``STOP_GRACE`` plus one terminate-poll slice before
SIGKILL, waits ``HOUSEKEEPING_STOP_GRACE`` for a housekeeping run, then
stops the UI server, whose loop notices within its poll interval. Nothing
else on that path waits: in particular it does not reap exited children,
which could take ``TRACKED_REAP_TIMEOUT`` more. The process exits right
after, and the container (or init) takes any zombies.
"""
from __future__ import annotations

import inspect
import socketserver
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout import scheduler
from tests.scheduler_harness import make_cfg, run_scheduler

DOCKER_STOP_TIMEOUT_S = 10.0
MARGIN_S = 0.5


class ShutdownBudget(unittest.TestCase):
    def test_worst_case_shutdown_leaves_a_margin_before_sigkill(self) -> None:
        ui_poll = inspect.signature(socketserver.BaseServer.serve_forever) \
            .parameters["poll_interval"].default
        worst = (scheduler.PASS_POLL_S + scheduler.STOP_GRACE + scheduler.TERMINATE_POLL_S
                 + scheduler.HOUSEKEEPING_STOP_GRACE + ui_poll)
        self.assertLessEqual(
            worst, DOCKER_STOP_TIMEOUT_S - MARGIN_S,
            f"R2 NIT-2: worst-case shutdown {worst:.1f} s leaves under {MARGIN_S} s "
            f"before Docker's SIGKILL at {DOCKER_STOP_TIMEOUT_S:.0f} s")

    def test_shutdown_during_a_timed_out_pass_keeps_the_stop_grace(self) -> None:
        """A pass past its deadline has ``TIMEOUT_GRACE`` (10 s) to exit after
        SIGTERM. A shutdown in that window must still SIGKILL it within
        ``STOP_GRACE``: waiting out the rest is 0.5 + 10 + 0.2 + 1 + 0.5 = 12.2 s."""
        proc = mock.MagicMock()
        proc.poll.return_value = None                # it ignores SIGTERM
        proc.wait.return_value = -9
        stop = threading.Timer(0.1, scheduler._stop_event.set)
        self.addCleanup(scheduler._stop_event.clear)
        self.addCleanup(stop.cancel)
        with mock.patch.object(scheduler, "STOP_GRACE", 0.3), \
                mock.patch.object(scheduler, "TIMEOUT_GRACE", 5.0):
            stop.start()
            t0 = time.monotonic()
            scheduler._wait_for_pass(proc, 0.0)
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.1 + 0.3 + 3 * scheduler.TERMINATE_POLL_S,
                        "a shutdown waited out the timed-out pass's whole grace")
        proc.kill.assert_called_once()

    def test_shutdown_after_an_interrupted_pass_does_not_reap(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        reaper = {}

        def interrupted(_n: int) -> int:
            reaper["mock"] = scheduler._reap_zombies    # the harness's stand-in
            return -15

        with mock.patch("music_scout.scheduler._housekeep"):   # it reaps on its own thread
            run_scheduler(make_cfg(Path(tmp.name)), cycles=1, on_pass=interrupted)
        self.assertEqual(reaper["mock"].call_count, 0,
                         "R3 NIT-3: shutdown reaped, outside the budget above")


if __name__ == "__main__":
    unittest.main()
