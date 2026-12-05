"""Shutdown finishes well inside Docker's stop timeout (review R2 NIT-2).

``docker stop`` sends SIGTERM, then SIGKILL after 10 s (the default; the
compose file sets no ``stop_grace_period``). The supervisor's worst case,
from its own constants: it notices SIGTERM within one pass-poll slice,
gives the pass child ``STOP_GRACE`` plus one terminate-poll slice before
SIGKILL, waits ``HOUSEKEEPING_STOP_GRACE`` for a housekeeping run, then
stops the UI server, whose loop notices within its poll interval.
"""
from __future__ import annotations

import inspect
import socketserver
import unittest

from huntarr import scheduler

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


if __name__ == "__main__":
    unittest.main()
