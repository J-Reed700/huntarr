"""m4: a removal's effects (blocklist, unfollow, wants kept parked, the
"removed" event) land only when the run changed the library: moved a file
or dropped an album. A run that got as far as its quarantine folder and
then moved nothing is compensated."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from huntarr import blocklist, libops
from huntarr.helpers import library_remove
from huntarr.state import HuntarrState
from library_fixture import BeetsLibrary, FakeJobs


class _RemovalOfA(unittest.TestCase):
    """Artist A, followed and with a want, and two tracks of theirs in beets."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))
        album_id = self.lib.add_album("A", "Alb")
        self.paths = [self.lib.add_item(album_id, "A", "Alb", f"0{i}")[1] for i in (1, 2)]
        self.cfg = self.lib.cfg()
        with HuntarrState(self.cfg.state_db) as st:
            st.follow_artist("mbid-a", "A")
            st.upsert_want("k1", "A", "Wanted", 2020, 10, "manual")
        blocklist.invalidate()
        self.addCleanup(blocklist.invalidate)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _start(self, *, album_ids: list[int] | None = None) -> tuple[dict, dict]:
        plan = libops.removal_plan(self.cfg, [] if album_ids else ["A"], album_ids or [], [])
        fake = FakeJobs(self.cfg)
        libops.start_removal(self.cfg, fake, plan, block=True, reason="", requested_by="t",
                             drop_wants=True, unfollow=True)
        return plan, fake.started[0]

    def _finalize(self, started: dict, status: str, rc: int, res: dict | None) -> None:
        log = self.lib.root / "job.log"
        log.write_text(f"# job\n{'RESULT ' + json.dumps(res) if res else ''}\nexit={rc}\n")
        job = {"id": started["job_id"], "kind": "library", "title": "Remove A", "status": status,
               "exit_code": rc, "log": str(log), "started_ts": int(time.time()), "meta": started["meta"]}
        libops.on_library_job(SimpleNamespace(cfg=self.cfg), job)

    def _assert_compensated(self) -> None:
        with HuntarrState(self.cfg.state_db) as st:
            kinds = {e["kind"]: e["detail"] for e in st.events(20)}
            followed = [r["name"] for r in st.followed_artists()]
            want = st._conn.execute("SELECT status FROM wants WHERE spotify_album_id='k1'").fetchone()[0]
        self.assertNotIn("removed", kinds, f"m4: a removal that moved nothing was logged as removed: {kinds}")
        self.assertIn("removal_failed", kinds, kinds)
        self.assertEqual(followed, ["A"], "m4: a removal that moved nothing unfollowed the artist")
        self.assertEqual(want, "wanted", "m4: a removal that moved nothing kept the wants parked")
        self.assertFalse(blocklist.blocked_set(["A"], self.cfg),
                         "m4: a removal that moved nothing blocklisted the artist")


class ConfirmsOnlyRealChangesTests(_RemovalOfA):
    def setUp(self) -> None:
        super().setUp()
        (self.lib.music / "keep").write_text("k")      # the preflight wants a populated music root
        for p in self.paths:
            p.unlink()                                  # every file gone, e.g. a sub-mount dropped

    def _finish(self, status: str, *, with_result: bool) -> None:
        plan, started = self._start()
        rc, res = self.lib.run("--artist=A", "--apply", "--job-id", started["job_id"],
                               "--expect-fingerprint", plan["fingerprint"])
        self.assertTrue(res.get("run_dir"), res)
        self.assertEqual(res["moved"], 0, res)
        self._finalize(started, status, rc, res if with_result else None)

    def test_a_run_that_found_every_file_missing_is_compensated(self) -> None:
        """m4: the helper ran, made its quarantine folder and moved nothing."""
        self._finish("failed", with_result=True)

        self._assert_compensated()
        with HuntarrState(self.cfg.state_db) as st:
            (detail,) = [e["detail"] for e in st.events(20) if e["kind"] == "removal_failed"]
        self.assertIn("0 tracks → quarantine", detail)
        self.assertIn("2 missing files kept in beets", detail)

    def test_a_killed_run_whose_journal_moved_nothing_is_compensated(self) -> None:
        """m4: no RESULT reached the job log; the run's own record shows
        nothing moved, so finding the run is not enough to confirm it."""
        self._finish("killed", with_result=False)

        self._assert_compensated()


class KilledRunTests(_RemovalOfA):
    def _killed_at_first_move(self, plan: dict, started: dict, *target: str) -> None:
        with mock.patch.object(library_remove, "_move_exact", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.lib.run(*target, "--apply", "--job-id", started["job_id"],
                         "--expect-fingerprint", plan["fingerprint"])

    def test_a_run_killed_before_its_first_track_left_beets_is_compensated(self) -> None:
        """m4 (SR1): a track's journal record goes down before its move, so a
        run killed between the two left a record of a track beets still has;
        only a track whose row the run dropped counts as removed."""
        plan, started = self._start()
        self._killed_at_first_move(plan, started, "--artist=A")
        self.assertEqual(len(self.lib.sql("SELECT id FROM items")), 2, "the run changed beets")

        self._finalize(started, "killed", -9, None)

        self._assert_compensated()

    def test_a_run_killed_before_an_album_left_beets_is_compensated(self) -> None:
        """m4 (SR1): the same for an album, whose record goes down before its
        art moves: a killed run's album counts only once its row is gone."""
        empty = self.lib.add_album("A", "Empty", art=b"jpeg")
        plan, started = self._start(album_ids=[empty])
        self._killed_at_first_move(plan, started, f"--album-id={empty}")
        self.assertEqual(self.lib.sql("SELECT id FROM albums WHERE id=?", (empty,)), [(empty,)])

        self._finalize(started, "killed", -9, None)

        self._assert_compensated()


if __name__ == "__main__":
    unittest.main()
