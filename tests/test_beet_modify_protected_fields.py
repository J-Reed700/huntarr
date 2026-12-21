"""SEC-8: `beet modify` from the UI may never rewrite identity or
file-location fields (with -M beets stores a path as given, and a later move
or removal then acts on whatever file it names)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data.audit import RefusalTally
from music_scout.data.auth import Principal
from music_scout.infra.throttle import Throttle
from music_scout.services.beets import actions as beet_actions
from music_scout.services.beets import cmd as beetcmd
from music_scout.web.context import Ctx, answer
from music_scout.web.routes import beets as beets_routes
from music_scout.web.routes import library as library_routes
from tests.library_fixture import BeetsLibrary, FakeJobs

PROTECTED = ("path=/etc/passwd", "id=7", "album_id=7", "artpath=/tmp/x.jpg",
             "lyricspath=/tmp/x", "path!", "PATH=/tmp/x")


class BeetcmdProtectedFieldTests(unittest.TestCase):
    def test_structured_build_rejects_protected_fields(self) -> None:
        for mod in PROTECTED:
            with self.subTest(mod=mod), self.assertRaises(beetcmd.PolicyError, msg=f"SEC-8: modify {mod} accepted"):
                beetcmd.build("modify", query="id:1", positional=[mod], apply=True)

    def test_structured_build_rejects_protected_fields_hidden_in_the_query(self) -> None:
        with self.assertRaises(beetcmd.PolicyError, msg="SEC-8: modify via query token accepted"):
            beetcmd.build("modify", query="id:1 path=/etc/passwd", positional=["title=x"], apply=True)

    def test_raw_build_rejects_protected_fields(self) -> None:
        for mod in PROTECTED:
            with self.subTest(mod=mod), self.assertRaises(beetcmd.PolicyError, msg=f"SEC-8: raw modify {mod} accepted"):
                beetcmd.build_raw(f"modify -M id:1 {mod}", apply=True)

    def test_ordinary_fields_still_build(self) -> None:
        argv = beetcmd.build("modify", query="id:1", positional=["title=New", "genre!"], apply=True)
        self.assertIn("title=New", argv)
        self.assertIn("year=1999", beetcmd.build_raw("modify id:1 year=1999", apply=True))
        self.assertIn("path:/music/x", beetcmd.build_raw("modify path:/music/x title=y", apply=True))


class ModifyRoutesRejectProtectedFieldsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))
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

    def test_library_modify_route_returns_400(self) -> None:
        for field in ("path", "id", "album_id", "artpath", "lyricspath"):
            with self.subTest(field=field):
                res = answer(library_routes.modify, self._ctx("/api/library/modify", {
                    "item_ids": [1], "mods": {field: "/tmp/evil"}}))
                self.assertEqual(res.code, 400, f"SEC-8: /api/library/modify accepted {field}=")
        self.assertEqual(self.jobs.started, [])

    def test_console_modify_returns_400(self) -> None:
        for body in ({"raw": "modify id:1 path=/tmp/evil"},
                     {"command": "modify", "query": "id:1", "positional": ["artpath=/tmp/x"]}):
            with self.subTest(body=body):
                res = beets_routes.run(self._ctx("/api/beets/run", body))
                self.assertEqual(res.code, 400, f"SEC-8: console modify accepted {body}")
        self.assertEqual(self.jobs.started, [])


if __name__ == "__main__":
    unittest.main()
