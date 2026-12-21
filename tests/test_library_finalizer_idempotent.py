"""A library job's effects land once, together with its done mark (one finalization ledger).

The outbox (``jobs.finalize_*``) is the only record that a job was finalized. The hook
writes its effects through ``Jobs.complete(job)``, which commits them with the job's
``done`` mark, under the attempt the hook was claimed for. Jobs may still run a hook more
than once (a crash before its outcome is recorded, a second reconciler): the effects land
once.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data import blocklist
from music_scout.data.removal import plan as removal_plan
from music_scout.data.state import MusicScoutState
from music_scout.infra import db
from music_scout.services.beets import removal_saga
from music_scout.services.jobs import finalizers as job_finalizers
from music_scout.services.jobs.manager import Jobs
from tests.job_rows import seed_job
from tests.library_fixture import BeetsLibrary, FakeJobs

_DAY = 86_400
_LIBRARY_HOOK = job_finalizers.REGISTRY["library"]
_CONFIRMED = {"ok": True, "moved": 1, "albums_removed": 1,
              "run_dir": "/quarantine/library_prune/x", "errors": 0}


class _ProcessDied(BaseException):
    """Stands in for a SIGKILL after the hook returned, before Jobs records its outcome."""


def _dies_after_the_hook(jobs: Jobs, job: dict) -> None:
    _LIBRARY_HOOK(jobs, job)
    raise _ProcessDied


class LibraryFinalizationLedger(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.lib = BeetsLibrary(Path(td.name))
        album_id = self.lib.add_album("A", "Alb")
        self.lib.add_item(album_id, "A", "Alb", "01")
        self.cfg = self.lib.cfg()
        with MusicScoutState(self.cfg.state_db) as st:
            st.artists.follow_artist("mbid-a", "A")
            st.wants.upsert_want("k1", "A", "Wanted", 2020, 10, "manual", cfg=self.cfg)
        blocklist.invalidate()
        self.addCleanup(blocklist.invalidate)
        self.now = int(time.time())
        clock = mock.patch("music_scout.services.jobs.manager.time.time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def _seed(self, job_id: str, status: str, result: dict | None, meta: dict) -> str:
        log = self.lib.root / f"{job_id}.log"
        log.write_text(f"# job\nRESULT {json.dumps(result)}\nexit={0 if status == 'ok' else 1}\n")
        seed_job(self.cfg.state_db, id=job_id, kind="library", mode="apply", runner="beets",
                 status=status, exit_code=0 if status == "ok" else 1, log=str(log),
                 started_ts=self.now, finished_ts=self.now, meta=meta)
        return job_id

    def _removal(self, status: str, result: dict) -> str:
        plan = removal_plan.build(self.cfg, ["A"], [], [])
        fake = FakeJobs(self.cfg)
        removal_saga.start_removal(self.cfg, fake, plan, block=True, reason="", requested_by="t")
        started = fake.started[0]
        return self._seed(started["job_id"], status, result, started["meta"])

    def _undo(self) -> str:
        self.lib.run("--artist=A", "--apply")
        run_id = self.lib.manifest().parent.name
        _, res = self.lib.undo()
        return self._seed("library_undo", "ok", res, {"op": "undo", "removal": run_id, "requested_by": "t"})

    def _reconcile(self, hook=_LIBRARY_HOOK) -> None:
        Jobs(self.cfg, finalizers={"library": hook}).refresh()

    def _crash_after_the_commit(self, job_id: str) -> None:
        with self.assertRaises(_ProcessDied):
            self._reconcile(_dies_after_the_hook)
        self.assertEqual(self._row(job_id)["finalize_state"], "done",
                         "the hook's effects committed without the job's done mark")
        self.assertEqual(self._ledger_rows(), [], "a second ledger recorded the finalization")

    def _row(self, job_id: str) -> dict:
        return Jobs(self.cfg).get(job_id) or {}

    def _ledger_rows(self) -> list[str]:
        with MusicScoutState(self.cfg.state_db) as st:
            return [r[0] for r in st._conn.execute(
                "SELECT key FROM meta WHERE key GLOB 'library_job_finalized:*'")]

    def _events(self, kind: str) -> list[str]:
        with MusicScoutState(self.cfg.state_db) as st:
            return [r["detail"] for r in st.events.events(50) if r["kind"] == kind]

    def _followed(self) -> list[str]:
        with MusicScoutState(self.cfg.state_db) as st:
            return [r["name"] for r in st.artists.followed_artists()]

    def test_a_removal_crashed_after_its_commit_lands_once(self) -> None:
        job_id = self._removal("ok", _CONFIRMED)
        self._crash_after_the_commit(job_id)
        self.assertEqual(self._followed(), [])
        with MusicScoutState(self.cfg.state_db) as st:
            st.artists.follow_artist("mbid-a", "A")        # the operator follows A again

        self.now += _DAY
        self._reconcile()

        self.assertEqual(len(self._events("removed")), 1, "the finalizer logged 'removed' twice")
        self.assertEqual(self._followed(), ["A"], "the finalizer unfollowed again")
        lines = blocklist.path(self.cfg).read_text().split()
        self.assertEqual(lines.count("A"), 1, "the finalizer duplicated the blocklist entry")

    def test_an_undo_crashed_after_its_commit_lands_once(self) -> None:
        job_id = self._undo()
        self._crash_after_the_commit(job_id)
        self.now += _DAY
        self._reconcile()
        self.assertEqual(len(self._events("restored")), 1, "the finalizer logged 'restored' twice")

    def test_a_hook_that_raises_leaves_the_job_pending_with_no_effects(self) -> None:
        job_id = self._removal("ok", _CONFIRMED)
        with mock.patch.object(removal_saga, "_removal_detail", side_effect=RuntimeError("boom")):
            self._reconcile()       # after the unfollow, before the event

        row = self._row(job_id)
        self.assertEqual((row["finalize_state"], row["finalize_attempts"]), ("pending", 1))
        self.assertIn("boom", row["finalize_error"])
        self.assertEqual(self._followed(), ["A"], "a failed hook's unfollow was kept")
        self.assertEqual(self._events("removed"), [])

        self.now += _DAY
        self._reconcile()
        self.assertEqual(self._row(job_id)["finalize_state"], "done")
        self.assertEqual(len(self._events("removed")), 1)

    def test_two_reconcilers_land_the_effects_once(self) -> None:
        """A's hook is overtaken before it writes: its claim looks abandoned, so B claims
        the next attempt and finalizes the job. A's effects then roll back."""
        job_id = self._removal("failed", {"ok": False, "error": "quarantine unreachable"})

        def overtaken(jobs: Jobs, job: dict) -> None:
            self.now += _DAY
            self._reconcile()
            _LIBRARY_HOOK(jobs, job)

        self._reconcile(overtaken)

        self.assertEqual(len(self._events("removal_failed")), 1, "both reconcilers compensated")
        row = self._row(job_id)
        self.assertEqual((row["finalize_state"], row["finalize_attempts"]), ("done", 2))


class LegacyLedgerRows(unittest.TestCase):
    """The removal finalizer's old ledger: a ``library_job_finalized:<job id>`` meta row."""

    def test_the_upgrade_moves_them_onto_their_jobs(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(db.reset_schema_cache)
        path = Path(tmp.name) / "music_scout.db"
        for job_id in ("j_claimed", "j_owed"):
            seed_job(path, id=job_id, kind="library", status="ok", started_ts=1, meta={"op": "remove"})
        con = sqlite3.connect(path)
        con.execute("INSERT INTO meta (key, value) VALUES ('library_job_finalized:j_claimed', '5')")
        con.commit()
        con.close()
        db.reset_schema_cache()

        con = db.open_music_scout_db(path)
        try:
            states = dict(con.execute("SELECT id, finalize_state FROM jobs").fetchall())
            ledger = con.execute("SELECT key FROM meta").fetchall()
        finally:
            con.close()
        self.assertEqual(states, {"j_claimed": "done", "j_owed": "pending"},
                         "a job the old ledger finalized would run its finalizer again")
        self.assertEqual(ledger, [], "the old ledger's rows were kept")


if __name__ == "__main__":
    unittest.main()
