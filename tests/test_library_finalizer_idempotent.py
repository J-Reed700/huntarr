"""Cross-package contract with WP-C (DATA-6): Jobs may run a finalizer more
than once, so libops.on_library_job must apply a job's effects exactly once."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from huntarr import blocklist, libops
from huntarr.state import HuntarrState
from tests.library_fixture import BeetsLibrary, FakeJobs


class LibraryFinalizerIdempotencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))
        album_id = self.lib.add_album("A", "Alb")
        self.lib.add_item(album_id, "A", "Alb", "01")
        self.cfg = self.lib.cfg()
        self.jobs = SimpleNamespace(cfg=self.cfg)
        with HuntarrState(self.cfg.state_db) as st:
            st.follow_artist("mbid-a", "A")
            st.upsert_want("k1", "A", "Wanted", 2020, 10, "manual")
        blocklist.invalidate()
        self.addCleanup(blocklist.invalidate)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _removal_job(self, status: str, result: dict) -> dict:
        plan = libops.removal_plan(self.cfg, ["A"], [], [])
        fake = FakeJobs(self.cfg)
        libops.start_removal(self.cfg, fake, plan, block=True, reason="", requested_by="t")
        started = fake.started[0]
        return self._job(started["job_id"], status, result, started["meta"])

    def _job(self, job_id: str, status: str, result: dict, meta: dict) -> dict:
        log = self.lib.root / f"{job_id}.log"
        log.write_text(f"# job\nRESULT {json.dumps(result)}\nexit={0 if status == 'ok' else 1}\n")
        return {"id": job_id, "kind": "library", "title": "job", "status": status,
                "exit_code": 0 if status == "ok" else 1, "log": str(log),
                "started_ts": int(time.time()), "meta": meta}

    def _events(self, kind: str) -> list[str]:
        with HuntarrState(self.cfg.state_db) as st:
            return [r["detail"] for r in st.events(50) if r["kind"] == kind]

    def test_confirmed_removal_finalizes_once(self) -> None:
        job = self._removal_job("ok", {"ok": True, "moved": 1, "albums_removed": 1,
                                       "run_dir": "/quarantine/library_prune/x", "errors": 0})
        libops.on_library_job(self.jobs, job)
        with HuntarrState(self.cfg.state_db) as st:
            self.assertEqual(st.followed_artists(), [])
            st.follow_artist("mbid-a", "A")        # the operator follows A again

        libops.on_library_job(self.jobs, job)

        self.assertEqual(len(self._events("removed")), 1, "retried finalizer logged 'removed' twice")
        with HuntarrState(self.cfg.state_db) as st:
            self.assertEqual([r["name"] for r in st.followed_artists()], ["A"],
                             "retried finalizer unfollowed again")
        lines = blocklist.path(self.cfg).read_text().split()
        self.assertEqual(lines.count("A"), 1, "retried finalizer duplicated the blocklist entry")

    def test_refused_removal_compensates_once(self) -> None:
        job = self._removal_job("failed", {"ok": False, "error": "quarantine unreachable"})
        libops.on_library_job(self.jobs, job)
        with HuntarrState(self.cfg.state_db) as st:
            st.park_wants(["A"], [], libops._park_note(job["id"]))     # parked again by hand

        libops.on_library_job(self.jobs, job)

        self.assertEqual(len(self._events("removal_failed")), 1, "retried finalizer compensated twice")
        with HuntarrState(self.cfg.state_db) as st:
            status = st._conn.execute("SELECT status FROM wants WHERE spotify_album_id='k1'").fetchone()[0]
        self.assertEqual(status, "skipped", "retried finalizer restored parked wants again")

    def test_undo_finalizes_once(self) -> None:
        self.lib.run("--artist=A", "--apply")
        run_id = self.lib.manifest().parent.name
        _, res = self.lib.undo()
        job = self._job("library_undo", "ok", res, {"op": "undo", "removal": run_id, "requested_by": "t"})

        libops.on_library_job(self.jobs, job)
        libops.on_library_job(self.jobs, job)

        self.assertEqual(len(self._events("restored")), 1, "retried finalizer logged 'restored' twice")


if __name__ == "__main__":
    unittest.main()
