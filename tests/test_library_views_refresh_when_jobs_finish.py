"""Library caches are dropped when a library-mutating job FINISHES (OPS-4).

Dropping them when the job starts re-caches the pre-change library for the
whole run; the reconciler must drop them once the job settles.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.infra import db
from music_scout.services.beets import watcher as beets_watcher
from tests.http_harness import LiveServer
from tests.scheduler_harness import make_cfg, run_scheduler


def _fake_jobs() -> mock.MagicMock:
    fake = mock.MagicMock()
    fake.start_beets.return_value = {"ok": True, "job": {"id": "j1"}}
    return fake


class NoInvalidationAtStart(unittest.TestCase):
    def test_launch_routes_leave_library_cache_alone(self) -> None:
        """OPS-4: starting a mutating beet job must not invalidate the library cache."""
        with LiveServer() as srv:
            (srv.root / "no-docker.sock").write_text("")
            with mock.patch("music_scout.web.common.jobs", return_value=_fake_jobs()), \
                 mock.patch("music_scout.services.beets.ops.guard_mutation", return_value=None), \
                 mock.patch("music_scout.data.library.library.invalidate_library_cache") as inval:
                for path, body in (
                    ("/api/library/beet", {"action": "write", "item_id": 1}),
                    ("/api/library/modify", {"item_ids": [1], "mods": {"genre": "Rock"}, "apply": True}),
                    ("/api/beets/run", {"command": "modify", "query": "artist:x",
                                        "positional": ["genre=Rock"], "apply": True}),
                ):
                    status, body_out = srv.request("POST", path, body)
                    self.assertEqual(status, 200, f"{path}: {body_out!r}")
                    inval.assert_not_called()


class InvalidationWhenJobSettles(unittest.TestCase):
    def _run_with_finished_job(self, *, kind: str, mode: str, meta: dict | None = None,
                               ) -> tuple[mock.MagicMock, mock.MagicMock]:
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(Path(d))
            con = db.open_music_scout_db(cfg.state_db)
            try:
                con.execute(
                    "INSERT INTO jobs(id, kind, title, argv, mode, runner, log, status, exit_code,"
                    " started_ts, finished_ts, meta) VALUES('j1', ?, 't', '[]', ?, 'beets', 'x.log',"
                    " 'ok', 0, 1, 2, ?)",
                    (kind, mode, json.dumps(meta or {"cmd": "modify"})),
                )
                con.commit()
            finally:
                con.close()
            with mock.patch("music_scout.data.library.library.invalidate_library_cache") as lib_inval, \
                 mock.patch.object(beets_watcher.cache, "clear") as watcher_clear:
                run_scheduler(cfg)
            db.reset_schema_cache()
        return lib_inval, watcher_clear

    def test_finished_apply_job_drops_library_and_watcher_caches(self) -> None:
        """OPS-4: a settled apply-mode beet job invalidates the library + beets_watcher caches."""
        lib_inval, watcher_clear = self._run_with_finished_job(kind="beet", mode="apply")
        lib_inval.assert_called()
        watcher_clear.assert_called()

    def test_a_finished_library_job_drops_the_library_cache_once(self) -> None:
        """NIT-2: the finalizer registry drops the library views for every apply job;
        the library job's own hook does not drop them again."""
        lib_inval, _ = self._run_with_finished_job(
            kind="library", mode="apply", meta={"op": "undo", "removal": "", "requested_by": "t"})
        self.assertEqual(lib_inval.call_count, 1, "NIT-2: one finished job dropped the library cache twice")

    def test_finished_read_only_job_keeps_caches(self) -> None:
        """OPS-4 control: a read-only beet job changes nothing, so caches stay warm."""
        lib_inval, watcher_clear = self._run_with_finished_job(kind="beet", mode="run")
        lib_inval.assert_not_called()
        watcher_clear.assert_not_called()


if __name__ == "__main__":
    unittest.main()
