"""n4: re-requesting missing tracks while the state DB is locked answers
"busy, nothing queued, retry" instead of a bare server error."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from huntarr.auth import Principal
from huntarr.web.context import Ctx
from huntarr.web.routes import recovery as recovery_routes
from library_fixture import BeetsLibrary


class RequeueBusyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.cfg = BeetsLibrary(Path(self._td.name)).cfg()
        for p in (
            mock.patch.object(recovery_routes.storage, "summary", return_value={"ok": True}),
            mock.patch.object(recovery_routes.recovery, "scan", return_value={"trusted": True}),
            mock.patch.object(recovery_routes.recovery, "verify", return_value=[{"id": 1}]),
            mock.patch.object(recovery_routes.recovery, "requeue_albums",
                              side_effect=sqlite3.OperationalError("database is locked")),
        ):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_a_locked_state_db_answers_busy(self) -> None:
        """n4: requeue_albums is all-or-nothing, so a locked DB queued nothing."""
        user = Principal(id=1, username="op", display="op", role="operator")
        ctx = Ctx(handler=None, cfg=self.cfg, method="POST", path="/api/recovery/requeue",
                  query={}, body={"item_ids": [1]}, user=user)

        try:
            res = recovery_routes.requeue(ctx)
        except sqlite3.OperationalError as exc:
            self.fail(f"n4: a locked state DB escaped the route as a server error: {exc}")

        self.assertEqual(res.code, 503)
        self.assertEqual(json.loads(res.body)["error"], "state DB busy — nothing was queued; retry")


if __name__ == "__main__":
    unittest.main()
