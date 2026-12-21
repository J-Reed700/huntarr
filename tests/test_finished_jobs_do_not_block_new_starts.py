"""A job whose process has finished does not block a new start, even before
the reconciler has settled its row (review R1 MINOR-3, OPS-11).

Reads never reconcile, so a finished job stays ``running`` in the table until
the scheduler's next tick. The start guards ask the same read-only probe the
reconciler uses, and leave the row for the reconciler to settle.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.services.jobs import manager as jobs_mod
from music_scout.services.jobs.manager import Jobs
from tests.support.configs import make_cfg

_EXITED = {"running": False, "exit_code": 0}
_LIVE = {"running": True}


class FinishedHoldersDoNotBlock(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        (d / "docker.sock").write_text("")
        cfg = make_cfg(
            state_dir=d, beets_automation_dir=d / "auto",
            docker_sock=str(d / "docker.sock"), beets_exec_user="abc",
        )
        self.jobs = Jobs(cfg)
        self.jobs.docker = mock.MagicMock(available=True)
        self.execs = iter(f"e{n}" for n in range(1, 100))
        self.jobs.docker.exec_run.side_effect = lambda *a, **k: {"exec_id": next(self.execs)}
        self.state: dict[str, dict] = {}
        self.jobs.docker.exec_inspect.side_effect = lambda exec_id: self.state[exec_id]

    def _start(self, title: str, exclusive: str | None = None, *, allow_queue: bool = True) -> dict:
        return self.jobs.start_beets(kind="beet", title=title, argv=["beet", "modify"],
                                     exclusive=exclusive, allow_queue=allow_queue)

    def test_an_exited_exclusive_holder_does_not_block(self) -> None:
        """R1 MINOR-3: the exclusive key frees as soon as the holder has exited."""
        first = self._start("modify", exclusive="library:mutate")
        self.state["e1"] = _EXITED
        second = self._start("modify2", exclusive="library:mutate")
        self.assertTrue(second["ok"], f"R1 MINOR-3: blocked by a finished job: {second}")
        self.assertEqual(self.jobs.get(first["job"]["id"])["status"], "running",
                         "R1 MINOR-3: the request path settled a job row")

    def test_exited_jobs_do_not_count_toward_the_concurrency_limit(self) -> None:
        """R1 MINOR-3: finished-but-unsettled jobs do not fill the runner's slots."""
        cap = jobs_mod._MAX_CONCURRENT["beets"]
        for n in range(1, cap + 1):
            self.assertTrue(self._start(f"job{n}")["ok"])
            self.state[f"e{n}"] = _EXITED
        extra = self._start("one more")
        self.assertTrue(extra["ok"], f"R1 MINOR-3: blocked by finished jobs: {extra}")

    def test_a_live_holder_queues_or_blocks_when_queue_disabled(self) -> None:
        """The probe frees only finished holders; live ones queue FIFO or fail when allow_queue=False."""
        self._start("modify", exclusive="library:mutate")
        self.state["e1"] = _LIVE
        rejected = self._start("modify2", exclusive="library:mutate", allow_queue=False)
        self.assertFalse(rejected["ok"])
        self.assertIn("already running", rejected["error"])
        queued = self._start("modify2", exclusive="library:mutate")
        self.assertTrue(queued["ok"], queued)
        self.assertTrue(queued["queued"])
        self.assertEqual(queued["job"]["status"], "queued")
        self.assertEqual(queued["job"]["queue_position"], 1)


if __name__ == "__main__":
    unittest.main()
