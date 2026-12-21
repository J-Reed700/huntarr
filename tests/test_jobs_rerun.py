"""Every job the Jobs drawer offers to run again can be run again.

The drawer rebuilt a re-run in the browser from the job's argv. Smart-merge
and directory imports went to the public scripts route, which refuses
internal scripts, so a smart-merge dry run could never be applied. A
YouTube Music grab went to the Music Scout CLI launcher, which doesn't know it.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data.audit import RefusalTally
from music_scout.data.auth import Principal
from music_scout.infra.throttle import Throttle
from music_scout.services.beets import scripts as beets_scripts
from music_scout.services.jobs.manager import music_scout_argv
from music_scout.web.context import Ctx
from music_scout.web.routes import beets as beets_routes
from music_scout.web.routes import jobs as jobs_routes
from tests.library_fixture import BeetsLibrary, FakeJobs

LOCK = "library:mutate"
SOURCE = ({"mode": "album_per_dir", "name": "downloads", "path": "/downloads"}, "/downloads/Album")


class RecordingJobs(FakeJobs):
    """Keeps each job it starts as Jobs records it, so it can be read back."""

    def __init__(self, cfg) -> None:
        super().__init__(cfg)
        self.rows: dict[str, dict] = {}

    def _record(self, kw: dict) -> dict:
        self.started.append(kw)
        jid = f"j{len(self.started)}"
        meta = dict(kw.get("meta") or {})
        if kw.get("exclusive"):
            meta["exclusive"] = kw["exclusive"]
        self.rows[jid] = {"id": jid, "kind": kw["kind"], "title": kw["title"], "argv": kw["argv"],
                          "mode": kw.get("mode", "run"), "meta": meta, "status": "ok"}
        return {"ok": True, "job": self.rows[jid]}

    def start_beets(self, **kw) -> dict:
        return self._record(kw)

    def start_local(self, **kw) -> dict:
        return self._record(kw)

    def get(self, job_id: str) -> dict | None:
        return self.rows.get(job_id)

    def tail(self, job_id: str, lines: int = 200) -> dict | None:
        row = self.rows.get(job_id)
        return None if row is None else {"job": dict(row), "text": "", "progress": {}}


class RerunTest(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        lib = BeetsLibrary(Path(td.name))
        sock = lib.root / "docker.sock"
        sock.write_bytes(b"")
        self.cfg = lib.cfg(docker_sock=str(sock))
        self.jobs = RecordingJobs(self.cfg)
        for p in (
            mock.patch("music_scout.web.common.jobs", return_value=self.jobs),
            mock.patch.object(beets_scripts, "resolve_source_dir", return_value=SOURCE),
            mock.patch("music_scout.services.beets.ops.DockerClient"),
            mock.patch.object(beets_scripts, "DockerClient"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _post(self, route, path: str, body: dict):
        user = Principal(id=1, username="op", display="op", role="operator")
        res = route(Ctx(handler=None, cfg=self.cfg, method="POST", path=path, query={}, body=body, user=user, throttle=Throttle(), refusals=RefusalTally()))
        self.assertEqual(res.code, 200, res.body)
        return self.jobs.started[-1]

    def _rerun(self, apply: bool) -> dict:
        return self._post(jobs_routes.rerun, "/api/jobs/rerun", {"id": f"j{len(self.jobs.started)}", "apply": apply})

    def test_a_smart_merge_dry_run_runs_for_real(self) -> None:
        dry = self._post(beets_routes.smart_merge, "/api/beets/smart_merge",
                         {"source": "downloads", "dir": "Album", "apply": False})
        self.assertNotIn("--apply", dry["argv"])
        real = self._rerun(apply=True)
        self.assertEqual(real["argv"], [*dry["argv"], "--apply"])
        self.assertEqual((real["mode"], real["exclusive"]), ("apply", LOCK))

    def test_a_directory_import_runs_again(self) -> None:
        first = self._post(beets_routes.import_dir, "/api/beets/import", {"source": "downloads", "dir": "Album"})
        again = self._rerun(apply=True)
        self.assertEqual(again["argv"], first["argv"])
        self.assertEqual((again["mode"], again["exclusive"]), ("apply", LOCK))

    def test_a_listed_script_runs_for_real_with_its_options(self) -> None:
        dry = self._post(beets_routes.scripts_run, "/api/beets/scripts/run",
                         {"id": "consolidate_collab_artists", "apply": False, "limit": 7})
        real = self._rerun(apply=True)
        self.assertEqual(real["argv"], [*dry["argv"], "--apply"])
        self.assertIn("7", real["argv"])

    def test_a_youtube_music_grab_runs_again(self) -> None:
        self.jobs.start_local(kind="music_scout", title="YouTube Music grab · want #5",
                              argv=music_scout_argv("yt-grab", "5", "--playlist-id", "PL1"),
                              mode="run", exclusive="ytmusic-grab")
        again = self._rerun(apply=False)
        self.assertEqual(again["argv"], music_scout_argv("yt-grab", "5", "--playlist-id", "PL1"))
        self.assertEqual(again["exclusive"], "ytmusic-grab")

    def test_a_pass_keeps_its_apply_flag(self) -> None:
        self.jobs.start_local(kind="music_scout", title="music-scout pass --apply --limit 3",
                              argv=music_scout_argv("pass", "--apply", "--limit", "3"),
                              mode="run", exclusive="pass")
        again = self._rerun(apply=False)
        self.assertEqual(again["argv"], music_scout_argv("pass", "--apply", "--limit", "3"))
        self.assertEqual(again["exclusive"], "pass")

    def test_an_unknown_job_is_refused(self) -> None:
        user = Principal(id=1, username="op", display="op", role="operator")
        res = jobs_routes.rerun(Ctx(handler=None, cfg=self.cfg, method="POST", path="/api/jobs/rerun",
                                    query={}, body={"id": "nope"}, user=user, throttle=Throttle(), refusals=RefusalTally()))
        self.assertEqual(res.code, 404)

    def test_the_drawer_is_told_which_jobs_run_again(self) -> None:
        user = Principal(id=1, username="op", display="op", role="operator")
        for kind, again in (("script", True), ("music_scout", True), ("beet", True), ("library", False), ("album", False)):
            self.jobs.start_local(kind=kind, title=kind, argv=[], mode="run")
            jid = f"j{len(self.jobs.started)}"
            res = jobs_routes.tail(Ctx(handler=None, cfg=self.cfg, method="GET", path="/api/jobs/tail",
                                       query={"id": [jid]}, body={}, user=user, throttle=Throttle(), refusals=RefusalTally()))
            self.assertEqual(json.loads(res.body)["job"].get("rerun"), again, kind)


if __name__ == "__main__":
    unittest.main()
