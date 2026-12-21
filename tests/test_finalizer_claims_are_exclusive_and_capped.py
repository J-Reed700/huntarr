"""A finalization attempt is claimed by one reconciler only, and the attempt
cap holds even when attempts die with the process (review R1 MINOR-4, DATA-6).

The claim is a compare-and-set on (finalize_state, finalize_attempts): a
reconciler working from a stale snapshot must not run the hook again. A hook
that kills its process never records an outcome, so the cap is enforced when
the next attempt would be claimed.
"""
from __future__ import annotations

import contextlib
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.services.jobs import manager as jobs_mod
from music_scout.services.jobs.manager import Jobs
from tests.job_rows import seed_job
from tests.support.configs import make_cfg

_DAY = 86_400


class _ProcessDied(BaseException):
    """Stands in for an OOM kill / SIGKILL in the middle of a hook."""


class FinalizerClaims(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.cfg = make_cfg(
            state_dir=d, beets_automation_dir=d / "auto",
            docker_sock=f"{d}/no.sock", beets_exec_user="abc",
        )
        self.now = int(time.time())
        clock = mock.patch("music_scout.services.jobs.manager.time.time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        seed_job(self.cfg.state_db, id="j1", kind="library", mode="apply", runner="beets",
                 status="ok", exit_code=0, started_ts=1, finished_ts=2, meta={"op": "remove"})

    def test_a_reconciler_on_a_stale_snapshot_does_not_run_the_hook(self) -> None:
        """R1 MINOR-4: B claims from the snapshot A already claimed; B must not run."""
        ran_b: list[str] = []
        b = Jobs(self.cfg, finalizers={"library": lambda _j, job: ran_b.append(job["id"])})

        def hook_a(_jobs, job) -> None:
            b._finalize(job, self.now)        # A's own pre-claim snapshot

        Jobs(self.cfg, finalizers={"library": hook_a}).refresh()
        self.assertEqual(ran_b, [], "R1 MINOR-4: a stale snapshot claimed the attempt again")
        row = Jobs(self.cfg).get("j1")
        self.assertEqual((row["finalize_state"], row["finalize_attempts"]), ("done", 1))

    def test_attempts_lost_with_the_process_stop_at_the_cap(self) -> None:
        """R1 MINOR-4: hooks that kill the process are not retried past the cap."""
        calls: list[int] = []

        def dies(_jobs, _job) -> None:
            calls.append(1)
            raise _ProcessDied

        for _ in range(jobs_mod._FINALIZE_MAX_ATTEMPTS + 3):
            with contextlib.suppress(_ProcessDied):
                Jobs(self.cfg, finalizers={"library": dies}).refresh()
            self.now += _DAY
        self.assertEqual(len(calls), jobs_mod._FINALIZE_MAX_ATTEMPTS,
                         "R1 MINOR-4: retried past the attempt cap")
        row = Jobs(self.cfg).get("j1")
        self.assertEqual(row["finalize_state"], "failed")
        self.assertEqual(row["finalize_attempts"], jobs_mod._FINALIZE_MAX_ATTEMPTS)
        self.assertIn("no outcome", row["finalize_error"])


if __name__ == "__main__":
    unittest.main()
