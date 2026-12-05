"""Routes that ask for a pass say whether one was queued (R3-PQ).

A pass request is a marker file in the state dir (``pass_trigger``), and
writing it can fail (a full or read-only disk). Every route that asks for a
pass still does its own work, and reports ``pass_queued``: true only when
the request was recorded, so the UI never claims a pass that will not run.
``POST /api/pass``, whose only work is the request, answers 503 instead.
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


class RoutesSayWhetherAPassWasQueued(unittest.TestCase):
    def setUp(self) -> None:
        self.srv = self.enterContext(LiveServer())
        self.enterContext(mock.patch("huntarr.count_backfill.submit"))
        self.enterContext(mock.patch("huntarr.mb.artist_release_groups",
                                     return_value=_DISCOGRAPHY))
        self.assertEqual(self._post("/api/follow", {"id": _ARTIST_ID, "name": "Artist"})[0], 200)

    def _post(self, path: str, body: dict) -> tuple[int, dict]:
        status, raw = self.srv.request("POST", path, body)
        return status, json.loads(raw or b"{}")

    def _want_id(self, album: str) -> int:
        con = sqlite3.connect(self.srv.cfg.state_db)
        try:
            return con.execute("SELECT id FROM wants WHERE album=?", (album,)).fetchone()[0]
        finally:
            con.close()

    def _break_the_marker(self) -> None:
        """The marker cannot be written: its path leads into a missing directory."""
        marker = self.srv.state_dir / "pass_requested"
        marker.symlink_to(self.srv.state_dir / "gone" / "pass_requested")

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

    def _each_action(self, pass_queued: bool) -> None:
        for route, body, (field, done) in self._actions():
            with self.subTest(route):
                status, out = self._post(route, body() if callable(body) else body)
                self.assertEqual(status, 200, out)
                self.assertEqual(out.get(field), done, f"{route} did not do its own work")
                self.assertIs(out.get("pass_queued"), pass_queued,
                              f"R3-PQ: {route} misreports whether a pass was queued")

    def test_with_the_marker_unwritable_each_route_works_and_says_no_pass(self) -> None:
        self._break_the_marker()
        self._each_action(pass_queued=False)

    def test_with_the_marker_written_each_route_says_a_pass_is_queued(self) -> None:
        self._each_action(pass_queued=True)

    def test_a_route_that_changes_nothing_says_no_pass(self) -> None:
        """An album already owned is not requested, so no pass is either, and
        the response still carries the field."""
        owned = SimpleNamespace(item_count=10, expected=10, album_id=1)
        with mock.patch("huntarr.web.common.already_have", return_value=owned):
            for route, body in (
                ("/api/add", {"artist": "Artist", "album": "Owned"}),
                ("/api/request", {"rgid": "dddddddd-0000-0000-0000-000000000001",
                                  "artist": "Artist", "album": "Owned"}),
            ):
                with self.subTest(route):
                    self.assertEqual(self._post(route, body), (200, {
                        "added": False, "pass_queued": False, "owned": True,
                        "have": 10, "expected": 10, "album_id": 1}))
        self.assertFalse((self.srv.state_dir / "pass_requested").exists())

    def test_the_pass_route_fails_without_the_marker(self) -> None:
        self.assertEqual(self._post("/api/pass", {}), (200, {
            "detail": "pass requested (runs now or right after the current pass)",
            "pass_queued": True}))
        (self.srv.state_dir / "pass_requested").unlink()
        self._break_the_marker()
        self.assertEqual(self._post("/api/pass", {})[0], 503)


class NoCallerIgnoresAPassRequest(unittest.TestCase):
    def test_every_request_pass_result_is_used(self) -> None:
        """R3-PQ: a caller that drops request_pass's result cannot tell the
        UI that no pass was queued."""
        package = Path(huntarr.__file__).parent
        dropped = []
        for path in sorted(package.rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                        and getattr(node.value.func, "attr", None) == "request_pass"):
                    dropped.append(f"{path.relative_to(package)}:{node.lineno}")
        self.assertEqual(dropped, [], "R3-PQ: request_pass called for its side effect only")


if __name__ == "__main__":
    unittest.main()
