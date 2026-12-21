"""A removal killed after moving a track into quarantine but before dropping
its beets row is compensated (its wants come back), and so is put back: an undo
of the run is started, which returns exactly the files it moved. Before, the
file stayed in quarantine while beets still listed it, and the wants were
released as if nothing had happened."""
from __future__ import annotations

import json
import time
import unittest
from unittest import mock

from music_scout.data.removal import library_remove
from music_scout.services.beets import removal_saga
from tests.library_fixture import FakeJobs
from tests.test_removal_confirms_only_real_changes import _RemovalOfA


class KilledBetweenMoveAndDropTest(_RemovalOfA):
    def _finalize_killed(self, started: dict, jobs: FakeJobs) -> None:
        log = self.lib.root / "job.log"
        log.write_text("# job\nexit=-9\n")
        job = {"id": started["job_id"], "kind": "library", "title": "Remove A", "status": "killed",
               "exit_code": -9, "log": str(log), "started_ts": int(time.time()), "meta": started["meta"]}
        removal_saga.on_library_job(jobs, job)

    def test_a_run_killed_before_its_row_drop_is_undone(self) -> None:
        plan, started = self._start()

        def killed(*_a, **_kw):
            raise KeyboardInterrupt

        with mock.patch.object(library_remove._Removal, "_drop", killed), self.assertRaises(KeyboardInterrupt):
            self.lib.run("--artist=A", "--apply", "--job-id", started["job_id"],
                         "--expect-fingerprint", plan["fingerprint"])
        self.assertEqual(len(self.lib.sql("SELECT id FROM items")), 2, "beets still lists both tracks")
        self.assertFalse(self.paths[0].exists(), "the first track is in quarantine")

        jobs = FakeJobs(self.cfg)
        self._finalize_killed(started, jobs)

        self._assert_compensated()
        undo = [s for s in jobs.started if (s.get("meta") or {}).get("op") == "undo"]
        self.assertEqual(len(undo), 1, f"no undo started for the killed run: {jobs.started}")
        self.assertIn("--undo", undo[0]["argv"])

    def test_a_run_that_moved_nothing_starts_no_undo(self) -> None:
        plan, started = self._start()
        (self.lib.music / "keep").write_text("k")
        for p in self.paths:
            p.unlink()
        rc, res = self.lib.run("--artist=A", "--apply", "--job-id", started["job_id"],
                               "--expect-fingerprint", plan["fingerprint"])
        self.assertEqual(res["moved"], 0, res)
        jobs = FakeJobs(self.cfg)
        log = self.lib.root / "job.log"
        log.write_text(f"# job\nRESULT {json.dumps(res)}\nexit={rc}\n")
        job = {"id": started["job_id"], "kind": "library", "title": "Remove A", "status": "ok",
               "exit_code": rc, "log": str(log), "started_ts": int(time.time()), "meta": started["meta"]}
        removal_saga.on_library_job(jobs, job)
        self.assertEqual([s for s in jobs.started if (s.get("meta") or {}).get("op") == "undo"], [])


if __name__ == "__main__":
    unittest.main()
