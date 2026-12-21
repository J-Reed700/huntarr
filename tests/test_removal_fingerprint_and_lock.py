"""DATA-5: a removal job acts only on what its preview showed, and every job
that writes the beets library shares one exclusivity key."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data.audit import RefusalTally
from music_scout.data.auth import Principal
from music_scout.data.removal import plan as removal_plan
from music_scout.infra.throttle import Throttle
from music_scout.services.beets import (
    actions as beet_actions,
)
from music_scout.services.beets import (
    removal_saga,
)
from music_scout.services.beets import (
    scripts as beets_scripts,
)
from music_scout.web.context import Ctx
from music_scout.web.routes import beets as beets_routes
from music_scout.web.routes import library as library_routes
from tests.library_fixture import BeetsLibrary, FakeJobs

LOCK = "library:mutate"


class RemovalFingerprintTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))
        self.album_id = self.lib.add_album("A", "Alb")
        for t in ("01", "02"):
            self.lib.add_item(self.album_id, "A", "Alb", t)
        self.cfg = self.lib.cfg(beets_python=sys.executable)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_job_refuses_when_the_library_changed_since_the_preview(self) -> None:
        """DATA-5: a track that appears after the preview is never removed."""
        plan = removal_plan.build(self.cfg, ["A"], [], [])
        late_id, late_path = self.lib.add_item(self.album_id, "A", "Alb", "03-late")
        jobs = FakeJobs(self.cfg)
        removal_saga.start_removal(self.cfg, jobs, plan, block=False, reason="", requested_by="t",
                             drop_wants=False, unfollow=False)
        argv = jobs.started[0]["argv"]
        self.assertEqual(argv[1], "-c")

        _, res = self.lib.run(*argv[3:])

        self.assertTrue(late_path.is_file(), "DATA-5: removal moved a track the preview never showed")
        self.assertEqual(self.lib.sql("SELECT id FROM items WHERE id=?", (late_id,)), [(late_id,)],
                         "DATA-5: removal deleted a row the preview never showed")
        self.assertFalse(res["ok"], res)

    def _start(self, artists: list[str], album_ids: list[int]) -> list[str]:
        plan = removal_plan.build(self.cfg, artists, album_ids, [])
        jobs = FakeJobs(self.cfg)
        removal_saga.start_removal(self.cfg, jobs, plan, block=False, reason="", requested_by="t",
                             drop_wants=False, unfollow=False)
        return jobs.started[0]["argv"][3:]

    def test_job_refuses_a_track_that_took_a_previewed_tracks_id(self) -> None:
        """n3: the previewed track went and a new one reused its id."""
        argv = self._start(["A"], [])
        (gone_id,) = self.lib.sql("SELECT MAX(id) FROM items")[0]
        self.lib.sql("DELETE FROM items WHERE id=?", (gone_id,))
        new_id, new_path = self.lib.add_item(self.album_id, "A", "Alb", "02-new")
        self.assertEqual(new_id, gone_id, "the fixture must reuse the id")

        _, res = self.lib.run(*argv)

        self.assertTrue(new_path.is_file(), "n3: removal moved a track that took a previewed track's id")
        self.assertFalse(res["ok"], res)

    def test_job_refuses_an_album_that_took_a_previewed_albums_id(self) -> None:
        """n3: the previewed album went and a new one reused its id."""
        empty = self.lib.add_album("B", "Empty")
        argv = self._start([], [empty])
        self.lib.sql("DELETE FROM albums WHERE id=?", (empty,))
        self.assertEqual(self.lib.add_album("C", "Stranger"), empty, "the fixture must reuse the id")

        _, res = self.lib.run(*argv)

        self.assertEqual(self.lib.sql("SELECT album FROM albums WHERE id=?", (empty,)), [("Stranger",)],
                         "n3: removal dropped an album that took a previewed album's id")
        self.assertFalse(res["ok"], res)

    def test_unchanged_library_matches_the_preview(self) -> None:
        """DATA-5: the helper resolves exactly what the plan fingerprinted."""
        plan = removal_plan.build(self.cfg, ["A"], [], [])
        jobs = FakeJobs(self.cfg)
        removal_saga.start_removal(self.cfg, jobs, plan, block=False, reason="", requested_by="t",
                             drop_wants=False, unfollow=False)

        _, res = self.lib.run(*jobs.started[0]["argv"][3:])

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["moved"], 2)


class LibraryMutateLockTests(unittest.TestCase):
    """DATA-5: removal, undo, apply-mode beet commands and imports all take
    the single "library:mutate" key, so Jobs runs them one at a time."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))
        album_id = self.lib.add_album("A", "Alb")
        self.item_id, _ = self.lib.add_item(album_id, "A", "Alb", "01")
        sock = self.lib.root / "docker.sock"
        sock.write_bytes(b"")
        self.cfg = self.lib.cfg(docker_sock=str(sock))
        self.jobs = FakeJobs(self.cfg)
        for p in (
            mock.patch("music_scout.web.common.jobs", return_value=self.jobs),
            mock.patch("music_scout.services.beets.ops.guard_mutation", return_value=None),
            mock.patch.object(beet_actions, "DockerClient"),
            mock.patch("music_scout.services.beets.ops.DockerClient"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _ctx(self, path: str, body: dict) -> Ctx:
        user = Principal(id=1, username="op", display="op", role="admin")
        return Ctx(handler=None, cfg=self.cfg, method="POST", path=path, query={}, body=body, user=user, throttle=Throttle(), refusals=RefusalTally())

    def _lock(self) -> str | None:
        self.assertEqual(len(self.jobs.started), 1)
        return self.jobs.started[0].get("exclusive")

    def test_removal_takes_library_mutate(self) -> None:
        plan = removal_plan.build(self.cfg, ["A"], [], [])
        removal_saga.start_removal(self.cfg, self.jobs, plan, block=False, reason="", requested_by="t",
                             drop_wants=False, unfollow=False)
        self.assertEqual(self._lock(), LOCK, "DATA-5: removal not serialized with other library writes")

    def test_undo_takes_library_mutate(self) -> None:
        self.lib.run("--artist=A", "--apply")
        removal_saga.start_undo(self.cfg, self.jobs, self.lib.manifest().parent.name, "t")
        self.assertEqual(self._lock(), LOCK, "DATA-5: undo not serialized with other library writes")

    def test_library_beet_action_takes_library_mutate(self) -> None:
        res = library_routes.beet_action(self._ctx("/api/library/beet", {"action": "move", "item_id": self.item_id}))
        self.assertEqual(res.code, 200, res.body)
        self.assertEqual(self._lock(), LOCK, "DATA-5: library beet action not serialized")

    def test_library_modify_apply_takes_library_mutate(self) -> None:
        res = library_routes.modify(self._ctx("/api/library/modify", {
            "item_ids": [self.item_id], "mods": {"title": "X"}, "apply": True}))
        self.assertEqual(res.code, 200, res.body)
        self.assertEqual(self._lock(), LOCK, "DATA-5: library modify not serialized")

    def test_console_mutate_apply_takes_library_mutate(self) -> None:
        res = beets_routes.run(self._ctx("/api/beets/run", {
            "command": "move", "query": f"id:{self.item_id}", "apply": True}))
        self.assertEqual(res.code, 200, res.body)
        self.assertEqual(self._lock(), LOCK, "DATA-5: console beet command not serialized")

    def test_import_takes_library_mutate(self) -> None:
        src = ({"mode": "album", "name": "downloads"}, "/downloads/Album")
        with mock.patch.object(beets_scripts, "resolve_source_dir", return_value=src):
            beets_scripts.import_dir(self.cfg, mock.Mock(), self.jobs, "downloads", "Album")
        self.assertEqual(self._lock(), LOCK, "DATA-5: import not serialized with other library writes")

    def _smart_merge(self, apply: bool) -> None:
        src = ({"mode": "album_per_dir", "name": "downloads"}, "/downloads/Album")
        with mock.patch.object(beets_scripts, "resolve_source_dir", return_value=src):
            beets_scripts.smart_merge(self.cfg, mock.Mock(), self.jobs, "downloads", "Album", apply)

    def test_smart_merge_apply_takes_library_mutate(self) -> None:
        self._smart_merge(apply=True)
        self.assertEqual(self._lock(), LOCK, "DATA-5: smart-merge not serialized with other library writes")

    def test_apply_mode_library_script_takes_library_mutate(self) -> None:
        beets_scripts.start_script(self.jobs, "prune_orphan_rows", apply=True, cfg=self.cfg)
        self.assertEqual(self._lock(), LOCK, "DATA-5: apply-mode library script not serialized")

    def test_library_scripts_without_a_dry_run_take_library_mutate(self) -> None:
        """DATA-5: maintenance (orphan prune, move, write), quarantine_retry
        (re-imports) and rg_backfill (writes ReplayGain) always write the library."""
        for script_id in ("maintenance", "quarantine_retry", "rg_backfill"):
            beets_scripts.start_script(self.jobs, script_id, cfg=self.cfg)
        self.assertEqual([s.get("exclusive") for s in self.jobs.started], [LOCK] * 3,
                         "DATA-5: a library script without a dry run is not serialized")

    def test_read_only_script_does_not_take_library_mutate(self) -> None:
        beets_scripts.start_script(self.jobs, "daily_summary", cfg=self.cfg)
        self.assertNotEqual(self._lock(), LOCK)

    def test_dry_runs_do_not_take_library_mutate(self) -> None:
        beets_scripts.start_script(self.jobs, "prune_orphan_rows", apply=False, cfg=self.cfg)
        self._smart_merge(apply=False)
        self.assertNotIn(LOCK, [s.get("exclusive") for s in self.jobs.started])


if __name__ == "__main__":
    unittest.main()
