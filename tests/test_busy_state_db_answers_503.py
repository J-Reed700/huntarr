"""A route that hits a busy SQLite database (another connection holds the write
lock) answers 503 with ``Retry-After``, for every route, from the router; any
other database error stays a logged 500."""
from __future__ import annotations

import http.client
import json
import sqlite3
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

from music_scout.web import router
from music_scout.web.router import Perm
from music_scout.web.routes import recovery as recovery_routes
from tests.http_harness import TOKEN, LiveServer


def sqlite_error(db: Path, *, read_only: bool) -> sqlite3.OperationalError:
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


def _locked_table_error() -> sqlite3.OperationalError:
    exc = sqlite3.OperationalError("database table is locked")
    exc.sqlite_errorcode = sqlite3.SQLITE_LOCKED  # type: ignore[attr-defined]
    return exc


class BusyDatabaseAnswers503Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.live = LiveServer().__enter__()
        self.addCleanup(self.live.__exit__)

    def _call(self, method: str, path: str, body: dict | None = None) -> http.client.HTTPResponse:
        headers = {"X-Music-Scout-Token": TOKEN, "Origin": f"http://127.0.0.1:{self.live.port}"}
        raw = None
        if body is not None:
            raw = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.live.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        resp.read()
        return resp

    def _route_raising(self, exc: BaseException) -> http.client.HTTPResponse:
        def handler(_ctx: object) -> None:
            raise exc

        route: dict[str, tuple[Callable, Perm]] = {"/api/_test/db": (handler, Perm("viewer", False))}
        with mock.patch.dict(router._EXACT["GET"], route):
            return self._call("GET", "/api/_test/db")

    def test_a_busy_database_answers_503_with_retry_after(self) -> None:
        busy = sqlite_error(self.live.root / "busy.db", read_only=False)
        resp = self._route_raising(busy)
        self.assertEqual(resp.status, 503, "a busy state DB escaped the router as a server error")
        self.assertTrue(resp.getheader("Retry-After", "").isdigit(), resp.getheaders())

    def test_a_locked_table_stays_a_server_error(self) -> None:
        """SQLITE_LOCKED is a conflict on one connection (Music Scout shares no cache):
        a bug a retry repeats, so it is logged as one, not answered as busy."""
        resp = self._route_raising(_locked_table_error())
        self.assertEqual(resp.status, 500, "a code bug was answered as a busy DB to retry")
        self.assertIsNone(resp.getheader("Retry-After"))

    def test_a_database_that_cannot_be_written_stays_a_server_error(self) -> None:
        """A read-only or broken DB is no busy DB: a retry would not clear it."""
        read_only = sqlite_error(self.live.root / "ro.db", read_only=True)
        resp = self._route_raising(read_only)
        self.assertEqual(resp.status, 500)
        self.assertIsNone(resp.getheader("Retry-After"))

    def test_recovery_requeue_on_a_locked_state_db_answers_503(self) -> None:
        """n4: requeue_albums is all-or-nothing, so a locked DB queued nothing
        and the client may retry. The router answers it, not the route."""
        busy = sqlite_error(self.live.root / "busy.db", read_only=False)
        with mock.patch.object(recovery_routes.storage, "summary", return_value={"ok": True}), \
             mock.patch.object(recovery_routes.recovery, "scan", return_value={"trusted": True}), \
             mock.patch.object(recovery_routes.recovery, "verify", return_value=[{"id": 1}]), \
             mock.patch.object(recovery_routes.recovery, "requeue_albums", side_effect=busy):
            resp = self._call("POST", "/api/recovery/requeue", {"item_ids": [1]})
        self.assertEqual(resp.status, 503)
        self.assertTrue(resp.getheader("Retry-After", "").isdigit(), resp.getheaders())


if __name__ == "__main__":
    unittest.main()
