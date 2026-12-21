"""m4: a removal's effects (blocklist, unfollow, wants kept parked, the
"removed" event) land only when the run changed the library: moved a file
or dropped an album. A run that got as far as its quarantine folder and
then moved nothing is compensated."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data import blocklist
from music_scout.data.removal import library_remove
from music_scout.data.removal import plan as removal_plan
from music_scout.data.removal import runs as removal_runs
from music_scout.data.state import MusicScoutState
from music_scout.services.beets import removal_saga
from tests.library_fixture import BeetsLibrary, FakeJobs


class _RemovalOfA(unittest.TestCase):
    """Artist A, followed and with a want, and two tracks of theirs in beets."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))
        album_id = self.lib.add_album("A", "Alb")
        self.paths = [self.lib.add_item(album_id, "A", "Alb", f"0{i}")[1] for i in (1, 2)]
        self.cfg = self.lib.cfg()
        with MusicScoutState(self.cfg.state_db) as st:
            st.artists.follow_artist("mbid-a", "A")
            st.wants.upsert_want("k1", "A", "Wanted", 2020, 10, "manual", cfg=self.cfg)
        blocklist.invalidate()
        self.addCleanup(blocklist.invalidate)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _start(self, *, album_ids: list[int] | None = None) -> tuple[dict, dict]:
        plan = removal_plan.build(self.cfg, [] if album_ids else ["A"], album_ids or [], [])
        fake = FakeJobs(self.cfg)
        removal_saga.start_removal(self.cfg, fake, plan, block=True, reason="", requested_by="t",
                             drop_wants=True, unfollow=True)
        return plan, fake.started[0]

    def _finalize(self, started: dict, status: str, rc: int, res: dict | None) -> None:
        log = self.lib.root / "job.log"
        log.write_text(f"# job\n{'RESULT ' + json.dumps(res) if res else ''}\nexit={rc}\n")
        job = {"id": started["job_id"], "kind": "library", "title": "Remove A", "status": status,
               "exit_code": rc, "log": str(log), "started_ts": int(time.time()), "meta": started["meta"]}
        removal_saga.on_library_job(FakeJobs(self.cfg), job)

    def _assert_compensated(self) -> None:
        with MusicScoutState(self.cfg.state_db) as st:
            kinds = {e["kind"]: e["detail"] for e in st.events.events(20)}
            followed = [r["name"] for r in st.artists.followed_artists()]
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
        with MusicScoutState(self.cfg.state_db) as st:
            (detail,) = [e["detail"] for e in st.events.events(20) if e["kind"] == "removal_failed"]
        self.assertIn("0 tracks → quarantine", detail)
        self.assertIn("2 missing files kept in beets", detail)

    def test_a_killed_run_whose_journal_moved_nothing_is_compensated(self) -> None:
        """m4: no RESULT reached the job log; the run's own record shows
        nothing moved, so finding the run is not enough to confirm it."""
        self._finish("killed", with_result=False)

        self._assert_compensated()


class KilledRunTests(_RemovalOfA):
    def _killed_at_move(self, n: int, plan: dict, started: dict, *target: str) -> None:
        """Run the removal of *target*, killed as its *n*-th move starts."""
        real_move, moves = library_remove._move_exact, []

        def move(src: Path, dst: Path) -> None:
            moves.append(src)
            if len(moves) == n:
                raise KeyboardInterrupt
            real_move(src, dst)

        with mock.patch.object(library_remove, "_move_exact", move), self.assertRaises(KeyboardInterrupt):
            self.lib.run(*target, "--apply", "--job-id", started["job_id"],
                         "--expect-fingerprint", plan["fingerprint"])

    def test_a_run_killed_before_its_first_track_left_beets_is_compensated(self) -> None:
        """m4 (SR1): a track's journal record goes down before its move, so a
        run killed between the two left a record of a track beets still has;
        only a track whose row the run dropped counts as removed."""
        plan, started = self._start()
        self._killed_at_move(1, plan, started, "--artist=A")
        self.assertEqual(len(self.lib.sql("SELECT id FROM items")), 2, "the run changed beets")

        self._finalize(started, "killed", -9, None)

        self._assert_compensated()

    def test_a_run_killed_before_an_album_left_beets_is_compensated(self) -> None:
        """m4 (SR1): the same for an album, whose record goes down before its
        art moves: a killed run's album counts only once its row is gone."""
        empty = self.lib.add_album("A", "Empty", art=b"jpeg")
        plan, started = self._start(album_ids=[empty])
        self._killed_at_move(1, plan, started, f"--album-id={empty}")
        self.assertEqual(self.lib.sql("SELECT id FROM albums WHERE id=?", (empty,)), [(empty,)])

        self._finalize(started, "killed", -9, None)

        self._assert_compensated()

    def test_a_run_killed_after_a_track_left_beets_is_confirmed_incomplete(self) -> None:
        """m4 (SR1): the other side: a run killed after it dropped a track's
        row did remove it, RESULT or not; its effects land, marked incomplete."""
        plan, started = self._start()
        self._killed_at_move(2, plan, started, "--artist=A")
        self.assertEqual(len(self.lib.sql("SELECT id FROM items")), 1, "the first track did not leave beets")

        self._finalize(started, "killed", -9, None)

        with MusicScoutState(self.cfg.state_db) as st:
            kinds = {e["kind"] for e in st.events.events(20)}
            followed = [r["name"] for r in st.artists.followed_artists()]
            want = st._conn.execute("SELECT status FROM wants WHERE spotify_album_id='k1'").fetchone()[0]
        self.assertLessEqual({"removed", "removal_incomplete"}, kinds,
                             f"SR1: a killed run that removed a track was not confirmed: {kinds}")
        self.assertNotIn("removal_failed", kinds)
        self.assertEqual(followed, [], "SR1: a killed run that removed a track left the artist followed")
        self.assertNotEqual(want, "wanted", "SR1: a killed run that removed a track put its wants back")
        self.assertTrue(blocklist.blocked_set(["A"], self.cfg), "SR1: a killed run that removed a track"
                        " left the artist off the blocklist")


class _CommitFails:
    """A connection whose every commit fails, as on a full or failing disk."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.__dict__["_conn"] = conn

    def __getattr__(self, name: str):
        return getattr(self._conn, name)

    def __setattr__(self, name: str, value) -> None:
        setattr(self._conn, name, value)

    def commit(self) -> None:
        raise sqlite3.OperationalError("disk I/O error")


class DoneMarksTests(unittest.TestCase):
    """SR1 counts what a killed run removed by its done marks, so a mark may
    only go down once beets' row is gone for good."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))
        album_id = self.lib.add_album("A", "Alb")
        for i in (1, 2):
            self.lib.add_item(album_id, "A", "Alb", f"0{i}")

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_a_row_is_marked_done_only_once_its_delete_is_committed(self) -> None:
        """R3-m1: another connection, as Music Scout's finalizer reads beets,
        already misses the row when its done mark is written."""
        real_done, seen = library_remove._Journal.done, {}

        def done(journal, ref: str) -> None:
            kind, row_id = ref.split(":")
            seen[ref] = self.lib.sql(f"SELECT id FROM {kind}s WHERE id=?", (int(row_id),))
            real_done(journal, ref)

        with mock.patch.object(library_remove._Journal, "done", done):
            _, res = self.lib.run("--artist=A", "--apply")

        self.assertTrue(res["ok"], res)
        self.assertEqual(len(seen), 3, seen)
        self.assertEqual({ref: rows for ref, rows in seen.items() if rows}, {},
                         "R3-m1: a row was marked done before its delete was committed")

    def test_a_delete_that_fails_to_commit_is_not_marked_done(self) -> None:
        """R3-m1: the commit fails and the run is killed right after; the
        journal holds no done mark, and the run counts no track removed."""
        real_connect, real_error = sqlite3.connect, library_remove._Journal.error

        def killed_after(journal, ref: str, message: str) -> None:
            real_error(journal, ref, message)
            raise KeyboardInterrupt("simulated SIGKILL")

        with mock.patch("sqlite3.connect", lambda *a, **kw: _CommitFails(real_connect(*a, **kw))), \
                mock.patch.object(library_remove._Journal, "error", killed_after), \
                self.assertRaises(KeyboardInterrupt):
            self.lib.run("--artist=A", "--apply")

        manifest = self.lib.manifest()
        journal = (manifest.parent / library_remove.JOURNAL_NAME).read_text().splitlines()
        marks = [json.loads(line) for line in journal]
        self.assertEqual([m for m in marks if m["op"] == "done"], [],
                         "R3-m1: a delete that never committed was marked done")
        self.assertEqual(removal_runs._summary(library_remove.load_run(manifest))["moved_count"], 0)
        self.assertEqual(len(self.lib.sql("SELECT id FROM items")), 2)

    def test_a_killed_run_counts_as_its_tracks_those_whose_rows_it_removed(self) -> None:
        """R3-n3: the Removed list shows a run's tracks, and its undo says it
        restores that many; a run killed between its two tracks removed one,
        though it journaled both."""
        real_move, moved = library_remove._move_exact, []

        def killed_on_the_second(src: Path, dst: Path) -> None:
            moved.append(src)
            if len(moved) == 2:
                raise KeyboardInterrupt("simulated SIGKILL")
            real_move(src, dst)

        with mock.patch.object(library_remove, "_move_exact", killed_on_the_second), \
                self.assertRaises(KeyboardInterrupt):
            self.lib.run("--artist=A", "--apply")

        summary = removal_runs._summary(library_remove.load_run(self.lib.manifest()))
        self.assertEqual((summary["complete"], summary["moved_count"]), (False, 1), summary)
        self.assertEqual(summary["tracks"], 1, "R3-n3: a killed run counts the tracks it only journaled")


if __name__ == "__main__":
    unittest.main()
