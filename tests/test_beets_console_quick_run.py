"""OPS-1: the beets console's inline ("quick") run answers 200."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data.audit import RefusalTally
from music_scout.data.auth import Principal
from music_scout.infra.throttle import Throttle
from music_scout.web.context import Ctx
from music_scout.web.routes import beets as beets_routes
from tests.library_fixture import BeetsLibrary


class ConsoleQuickRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        lib = BeetsLibrary(Path(self._td.name))
        sock = lib.root / "docker.sock"
        sock.write_bytes(b"")
        self.cfg = lib.cfg(docker_sock=str(sock))

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_quick_list_returns_200_with_the_command_output(self) -> None:
        """OPS-1: _quick read ctx.cfg.beets_exec_user_str (no such attribute) → always 500."""
        docker = mock.Mock()
        docker.exec_run.return_value = {"exit_code": 0, "output": "Band - Rec - One\n"}
        user = Principal(id=1, username="op", display="op", role="admin")
        ctx = Ctx(handler=None, cfg=self.cfg, method="POST", path="/api/beets/run", query={},
                  body={"command": "list", "query": "artist:Band", "quick": True}, user=user, throttle=Throttle(), refusals=RefusalTally())

        with mock.patch("music_scout.services.beets.ops.DockerClient", return_value=docker):
            try:
                res = beets_routes.run(ctx)
            except AttributeError as exc:
                self.fail(f"OPS-1: inline run crashed (the server answers 500): {exc}")

        self.assertEqual(res.code, 200)
        body = json.loads(res.body)
        self.assertTrue(body["quick"])
        self.assertEqual(body["output"], "Band - Rec - One\n")
        self.assertEqual(docker.exec_run.call_args.kwargs["user"], self.cfg.beets_exec_user)


if __name__ == "__main__":
    unittest.main()
