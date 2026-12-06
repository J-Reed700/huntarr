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
from tests.library_fixture import BeetsLibrary


def _error_from_sqlite(db: Path, *, read_only: bool) -> sqlite3.OperationalError:
    """An error as SQLite itself raises it, with its error code: a write to a
    database another connection holds locked, or to one opened read-only."""
    sqlite3.connect(db).close()
    holder = sqlite3.connect(db, isolation_level=None)
    writer = sqlite3.connect(f"file:{db}?mode=ro", uri=True) if read_only else sqlite3.connect(db, timeout=0)
    try:
        if not read_only:
            holder.execute("BEGIN EXCLUSIVE")
        writer.execute("CREATE TABLE t (x)")
    except sqlite3.OperationalError as exc:
        return exc
    finally:
        writer.close()
        holder.close()
    raise AssertionError("SQLite raised nothing")


class RequeueBusyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.cfg = BeetsLibrary(Path(self._td.name)).cfg()
        for p in (
            mock.patch.object(recovery_routes.storage, "summary", return_value={"ok": True}),
            mock.patch.object(recovery_routes.recovery, "scan", return_value={"trusted": True}),
            mock.patch.object(recovery_routes.recovery, "verify", return_value=[{"id": 1}]),
        ):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _requeue_failing_with(self, exc: sqlite3.OperationalError):
        user = Principal(id=1, username="op", display="op", role="operator")
        ctx = Ctx(handler=None, cfg=self.cfg, method="POST", path="/api/recovery/requeue",
                  query={}, body={"item_ids": [1]}, user=user)
        with mock.patch.object(recovery_routes.recovery, "requeue_albums", side_effect=exc):
            return recovery_routes.requeue(ctx)

    def test_a_locked_state_db_answers_busy(self) -> None:
        """n4: requeue_albums is all-or-nothing, so a locked DB queued nothing."""
        busy = _error_from_sqlite(Path(self._td.name) / "locked.db", read_only=False)

        try:
            res = self._requeue_failing_with(busy)
        except sqlite3.OperationalError as exc:
            self.fail(f"n4: a locked state DB escaped the route as a server error: {exc}")

        self.assertEqual(res.code, 503)
        self.assertEqual(json.loads(res.body)["error"], "state DB busy — nothing was queued; retry")

    def test_a_state_db_that_cannot_be_written_is_no_busy_db(self) -> None:
        """SR5: a read-only or broken state DB stays a server error, logged as
        one; a retry would not clear it."""
        read_only = _error_from_sqlite(Path(self._td.name) / "ro.db", read_only=True)

        with self.assertRaises(sqlite3.OperationalError,
                               msg="SR5: a state DB that cannot be written was answered as busy"):
            self._requeue_failing_with(read_only)


if __name__ == "__main__":
    unittest.main()
