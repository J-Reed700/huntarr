"""Routes that can ask for a pass report what they did about it (R3-PQ).

A pass request is a marker file in the state dir (``pass_trigger``), and
writing it can fail (a full or read-only disk). Every route that can ask for
a pass still does its own work, and every response it gives, errors and
early returns included, carries ``pass_request``:

* ``"queued"``: it asked for a pass, and the request is recorded;
* ``"failed"``: it asked, and the request could not be recorded;
* ``"not_needed"``: it did not ask, as nothing changed that a pass acts on;
* ``"started"``: it ran a pass itself, as a job (a tracked ``/api/pass``).

``POST /api/pass``, whose only work is the request, answers 503 when it fails.
"""
from __future__ import annotations

import ast
import json
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import huntarr
from tests.http_harness import LiveServer

_ARTIST_ID = "aaaaaaaa-0000-0000-0000-000000000001"
_DISCOGRAPHY = [{"rgid": "bbbbbbbb-0000-0000-0000-000000000001", "album": "Debut",
                 "year": 2001, "type": "Album", "secondary": []}]

# Every route that can ask for a pass, with a body it must refuse.
_REFUSED = {
    "/api/pass": {"dry_run": True, "apply": True},
    "/api/add": {},
    "/api/retry": {},
    "/api/request": {},
    "/api/request_artist": {},
    "/api/request_bulk": {},
    "/api/resolve_url": {"url": "not a link"},
    "/api/artist_check": {"mbid": "not-followed"},
    "/api/library/want": {},
    "/api/recovery/requeue": {},
    "/api/spotify/request": {},
    "/api/playlist_toggle": {},
    "/api/spotify/spdc": {},
    "/api/spotify/exchange": {},
}


class RoutesReportTheirPassRequest(unittest.TestCase):
    def setUp(self) -> None:
        self.srv = self.enterContext(LiveServer())
        self.enterContext(mock.patch("huntarr.count_backfill.submit"))
        self.enterContext(mock.patch("huntarr.mb.artist_release_groups",
                                     return_value=_DISCOGRAPHY))
        self.assertEqual(self._post("/api/follow", {"id": _ARTIST_ID, "name": "Artist"})[0], 200)

    def _post(self, path: str, body: dict) -> tuple[int, dict]:
        status, raw = self.srv.request("POST", path, body)
        return status, json.loads(raw or b"{}")

    def _marker(self) -> Path:
        return self.srv.state_dir / "pass_requested"

    def _want_id(self, album: str) -> int:
        con = sqlite3.connect(self.srv.cfg.state_db)
        try:
            return con.execute("SELECT id FROM wants WHERE album=?", (album,)).fetchone()[0]
        finally:
            con.close()

    def _break_the_marker(self) -> None:
        """The marker cannot be written: its path leads into a missing directory."""
        self._marker().symlink_to(self.srv.state_dir / "gone" / "pass_requested")

    def _actions(self):
        """(route, body, (field, value) that shows the route did its own work);
        a callable body is built once the actions before it have run."""
        rg = "cccccccc-0000-0000-0000-00000000000"
        return [
            ("/api/add", {"artist": "Artist", "album": "Added", "force": True}, ("added", True)),
            ("/api/retry", lambda: {"id": self._want_id("Added")}, ("retried", 1)),
            ("/api/request", {"rgid": rg + "1", "artist": "Artist", "album": "Requested",
                              "force": True}, ("added", True)),
            ("/api/request_bulk", {"items": [{"rgid": rg + "2", "artist": "Artist",
                                              "album": "Bulk"}], "force": True}, ("added", 1)),
            ("/api/request_artist", {"id": _ARTIST_ID, "name": "Artist", "force": True},
             ("added", 1)),
            ("/api/spotify/request", {"items": [{"artist": "Artist", "album": "Picked"}],
                                      "force": True}, ("added", 1)),
            ("/api/library/want", {"album_id": 1, "kind": "upgrade"}, ("added", True)),
            ("/api/artist_check", {"mbid": _ARTIST_ID}, ("queued", True)),
        ]

    def _each_action(self, pass_request: str) -> None:
        for route, body, (field, done) in self._actions():
            with self.subTest(route):
                status, out = self._post(route, body() if callable(body) else body)
                self.assertEqual(status, 200, out)
                self.assertEqual(out.get(field), done, f"{route} did not do its own work")
                self.assertEqual(out.get("pass_request"), pass_request,
                                 f"R3-PQ2: {route} misreports its pass request")
                self.assertNotIn("pass_queued", out, "R3-PQ2: the old field is still sent")

    def test_with_the_marker_unwritable_each_route_works_and_says_failed(self) -> None:
        self._break_the_marker()
        self._each_action("failed")

    def test_with_the_marker_written_each_route_says_queued(self) -> None:
        self._each_action("queued")

    def test_a_route_that_changes_nothing_says_not_needed(self) -> None:
        """An album already owned, or a want or artist that does not exist, is
        not requested, so no pass is either."""
        owned = SimpleNamespace(item_count=10, expected=10, album_id=1)
        with mock.patch("huntarr.web.common.already_have", return_value=owned):
            for route, body, status in (
                ("/api/add", {"artist": "Artist", "album": "Owned"}, 200),
                ("/api/request", {"rgid": "dddddddd-0000-0000-0000-000000000001",
                                  "artist": "Artist", "album": "Owned"}, 200),
                ("/api/retry", {"id": 999}, 404),
                ("/api/artist_check", {"mbid": "not-followed"}, 404),
            ):
                with self.subTest(route):
                    got, out = self._post(route, body)
                    self.assertEqual(got, status, out)
                    self.assertEqual(out.get("pass_request"), "not_needed",
                                     f"R3-PQ2: {route} misreports its pass request")
        self.assertFalse(self._marker().exists(), "a pass was asked for with nothing to do")

    def test_every_refusal_says_not_needed(self) -> None:
        """The field is on every response of these routes, errors included."""
        for route, body in _REFUSED.items():
            with self.subTest(route):
                status, out = self._post(route, body)
                self.assertTrue(400 <= status < 500, (status, out))
                self.assertEqual(out.get("pass_request"), "not_needed",
                                 f"R3-PQ2: {route} refused without a pass_request")
        self.assertFalse(self._marker().exists(), "a refused request asked for a pass")

    def test_the_pass_route_fails_without_the_marker(self) -> None:
        detail = "pass requested (runs now or right after the current pass)"
        self.assertEqual(self._post("/api/pass", {}),
                         (200, {"detail": detail, "pass_request": "queued"}))
        self._marker().unlink()
        self._break_the_marker()
        self.assertEqual(self._post("/api/pass", {}), (503, {
            "error": "pass request could not be recorded", "pass_request": "failed"}))

    def test_the_pass_route_says_started_when_it_runs_the_pass_as_a_job(self) -> None:
        """R4-1: a tracked pass runs as a job of the route's own, so it asks
        the scheduler for nothing, and the client must not read "nothing will
        run". A job that cannot start is refused, and nothing runs."""
        with mock.patch("huntarr.jobs.Jobs.start_local",
                        return_value={"ok": True, "job": {"id": "j"}}):
            self.assertEqual(self._post("/api/pass", {"track": True}), (200, {
                "detail": "pass started", "job": {"id": "j"}, "pass_request": "started"}))
        with mock.patch("huntarr.jobs.Jobs.start_local",
                        return_value={"ok": False, "error": "a pass is running"}):
            self.assertEqual(self._post("/api/pass", {"track": True}), (409, {
                "error": "a pass is running", "detail": "a pass is running",
                "pass_request": "not_needed"}))
        self.assertFalse(self._marker().exists(), "R4-1: the route ran a pass and asked for one")


class _Calls(ast.NodeVisitor):
    """(module, enclosing scope) of each call to one of *names*."""

    def __init__(self, module: str, names: set[str]) -> None:
        self.module, self.names, self.scope, self.found = module, names, [], []

    def _enter(self, node: ast.AST) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_ClassDef = visit_FunctionDef = visit_AsyncFunctionDef = _enter

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if name in self.names:
            self.found.append((name, self.module, ".".join(self.scope)))
        self.generic_visit(node)


class OnlyTheAskerRequestsPasses(unittest.TestCase):
    def test_routes_ask_only_through_the_asker_the_field_comes_from(self) -> None:
        """R3-PQ2: a route that called request_pass itself, or built its own
        asker, could ask for a pass without its responses saying so."""
        package = Path(huntarr.__file__).parent
        found = []
        for path in sorted(package.rglob("*.py")):
            calls = _Calls(str(path.relative_to(package)), {"request_pass", "PassAsker"})
            calls.visit(ast.parse(path.read_text(encoding="utf-8")))
            found += calls.found
        self.assertEqual(sorted(found), [
            ("PassAsker", "web/common.py", "reports_pass_request.handler"),
            ("request_pass", "web/common.py", "PassAsker.__call__"),
        ])


if __name__ == "__main__":
    unittest.main()
