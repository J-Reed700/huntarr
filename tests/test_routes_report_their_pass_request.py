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
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import music_scout
from music_scout.core import spotify_creds
from music_scout.data import state
from music_scout.web import common
from music_scout.web.context import Ctx, Response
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


def _spotify_client(**answers: object) -> mock.MagicMock:
    """A stand-in for the SpotifyClient class: its clients, used as context
    managers, answer each method named in *answers* with its value."""
    client = mock.MagicMock()
    for method, value in answers.items():
        getattr(client, method).return_value = value
    cls = mock.MagicMock()
    cls.return_value.__enter__.return_value = client
    cls.return_value.__exit__.return_value = False
    return cls


class RoutesReportTheirPassRequest(unittest.TestCase):
    def setUp(self) -> None:
        self.srv = self.enterContext(LiveServer())
        self.enterContext(mock.patch("music_scout.services.count_backfill.submit"))
        self.enterContext(mock.patch("music_scout.clients.mb.artist_release_groups",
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
        with mock.patch("music_scout.services.album_requests.already_have", return_value=owned):
            for route, body, status in (
                ("/api/add", {"artist": "Artist", "album": "Owned"}, 200),
                ("/api/request", {"rgid": "dddddddd-0000-0000-0000-000000000001",
                                  "artist": "Artist", "album": "Owned"}, 200),
                ("/api/retry", {"id": 999}, 404),
                ("/api/artist_check", {"mbid": "not-followed"}, 404),
                ("/api/spotify/request", {"items": [{"artist": "Artist", "album": "Owned"}]}, 200),
                ("/api/request_bulk", {"items": [{"rgid": "dddddddd-0000-0000-0000-000000000002",
                                                  "artist": "Artist", "album": "Owned"}]}, 200),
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

    def test_connecting_spotify_by_cookie_asks_for_a_pass(self) -> None:
        """R4-2: a new Spotify login asks for a pass, so the sync runs now."""
        client = _spotify_client(get_access_token="token", me={"display_name": "Listener"})
        with mock.patch("music_scout.clients.spotify.SpotifyClient", client):
            self.assertEqual(self._post("/api/spotify/spdc", {"sp_dc": "cookie"}), (200, {
                "sync_ready": True, "api_ready": True, "user": "Listener", "pass_request": "queued"}))
            self._marker().unlink()
            self._break_the_marker()
            self.assertEqual(self._post("/api/spotify/spdc", {"sp_dc": "cookie"}), (200, {
                "sync_ready": True, "api_ready": True, "user": "Listener", "pass_request": "failed"}))

    def test_connecting_spotify_by_oauth_asks_for_a_pass(self) -> None:
        self.assertEqual(self._post("/api/spotify/creds",
                                    {"client_id": "i", "client_secret": "s"})[0], 200)
        with mock.patch("music_scout.clients.spotify.oauth_exchange_code",
                        return_value={"refresh_token": "r"}):
            self.assertEqual(
                self._post("/api/spotify/exchange", {"url": "http://127.0.0.1/cb?code=abc"}),
                (200, {"sync_ready": False, "api_ready": True, "pass_request": "queued"}))

    def test_a_playlist_asks_for_a_pass_only_when_its_hunt_is_turned_on(self) -> None:
        st = state.MusicScoutState(self.srv.cfg.state_db)
        try:
            st.spotify.upsert_playlist("pl1", "Mix", 1)
        finally:
            st.close()
        for hunt, pass_request in ((False, "not_needed"), (True, "queued")):
            with self.subTest(hunt=hunt):
                status, out = self._post("/api/playlist_toggle",
                                         {"id": "pl1", "field": "hunt", "value": hunt})
                self.assertEqual((status, out.get("name")), (200, "Mix"), out)
                self.assertEqual(out.get("pass_request"), pass_request,
                                 "R4-2: /api/playlist_toggle misreports its pass request")
                self.assertEqual(self._marker().exists(), hunt)

    def test_a_spotify_album_queued_as_a_free_text_want_asks_for_a_pass(self) -> None:
        """No MusicBrainz match, and not owned: the album is wanted as free
        text, and a pass looks for it."""
        spotify_creds.save_spotify_token(self.srv.cfg, {"sp_dc": "cookie"})
        album = SimpleNamespace(artist="Nobody", name="Unmatched", year=2020, total_tracks=10)
        with mock.patch("music_scout.clients.spotify.SpotifyClient", _spotify_client(album=album)), \
             mock.patch("music_scout.clients.mb.search", return_value=[]):
            status, out = self._post("/api/resolve_url",
                                     {"url": "https://open.spotify.com/album/abc123"})
        self.assertEqual(status, 200, out)
        self.assertEqual((out.get("kind"), out.get("pass_request")), ("queued", "queued"))
        self.assertTrue(self._want_id("Unmatched"))

    def test_the_pass_route_says_started_when_it_runs_the_pass_as_a_job(self) -> None:
        """R4-1: a tracked pass runs as a job of the route's own, so it asks
        the scheduler for nothing, and the client must not read "nothing will
        run". A job that cannot start is refused, and nothing runs."""
        with mock.patch("music_scout.services.jobs.manager.Jobs.start_local",
                        return_value={"ok": True, "job": {"id": "j"}}):
            self.assertEqual(self._post("/api/pass", {"track": True}), (200, {
                "detail": "pass started", "job": {"id": "j"}, "pass_request": "started"}))
        with mock.patch("music_scout.services.jobs.manager.Jobs.start_local",
                        return_value={"ok": False, "error": "a pass is running"}):
            self.assertEqual(self._post("/api/pass", {"track": True}), (409, {
                "error": "a pass is running", "detail": "a pass is running",
                "pass_request": "not_needed"}))
        self.assertFalse(self._marker().exists(), "R4-1: the route ran a pass and asked for one")


class TheFieldNeedsAJsonObjectResponse(unittest.TestCase):
    """R4-3: the decorator adds ``pass_request`` to the JSON object a route
    returns, and refuses anything else by name, not with whatever the
    attempt to add it would raise."""

    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.ctx = SimpleNamespace(cfg=SimpleNamespace(state_dir=Path(tmp)))

    def _handle(self, result: object) -> Response:
        def route(ctx: object, ask_for_pass: object) -> object:
            return result
        return common.reports_pass_request(route)(self.ctx)

    def test_a_json_object_gets_the_field_and_keeps_its_code_and_headers(self) -> None:
        resp = self._handle(Ctx.json(201, {"a": 1}, {"X-Kept": "yes"}))
        self.assertEqual((resp.code, resp.headers, json.loads(resp.body)),
                         (201, {"X-Kept": "yes"}, {"a": 1, "pass_request": "not_needed"}))

    def test_anything_else_is_refused(self) -> None:
        """Each case fails one check only: the text and the stream would
        otherwise parse as JSON objects."""
        for label, result in {
            "a dict, not a Response": {"ok": True},
            "None": None,
            "a JSON list": Ctx.json(200, [1, 2]),
            "JSON sent as text": Ctx.send(200, b'{"done": true}', "text/plain"),
            "a stream": Response(200, b"{}", "application/json",
                                 stream=io.BytesIO(b"{}"), length=2),
            "a JSON response that is not JSON": Ctx.send(200, b"done", "application/json"),
        }.items():
            with self.subTest(label), self.assertRaisesRegex(
                    TypeError, r"route: reports_pass_request needs a JSON object response$"):
                self._handle(result)


class _Scoped(ast.NodeVisitor):
    """Walks one module, noting finds with the dotted name of their scope."""

    def __init__(self, module: str) -> None:
        self.module, self.scope, self.found = module, [], []

    def _enter(self, node: ast.AST) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_ClassDef = visit_FunctionDef = visit_AsyncFunctionDef = _enter

    def _note(self, what: str) -> None:
        self.found.append((what, self.module, ".".join(self.scope)))


class _Calls(_Scoped):
    """Calls to one of *names*, as a bare name or an attribute."""

    def __init__(self, module: str, names: set[str]) -> None:
        super().__init__(module)
        self.names = names

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if name in self.names:
            self._note(name)
        self.generic_visit(node)


class _MarkerWrites(_Scoped):
    """Calls to ``pass_trigger.request``, however the module or the function
    was imported."""

    def __init__(self, module: str) -> None:
        super().__init__(module)
        self.spellings = {"music_scout.core.pass_trigger.request"}

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name == "music_scout.core.pass_trigger" and alias.asname:
                self.spellings.add(f"{alias.asname}.request")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name == "pass_trigger":
                self.spellings.add(f"{alias.asname or alias.name}.request")
            elif (node.module or "").endswith("pass_trigger") and alias.name == "request":
                self.spellings.add(alias.asname or alias.name)

    def visit_Call(self, node: ast.Call) -> None:
        if ast.unparse(node.func) in self.spellings:
            self._note("pass_trigger.request")
        self.generic_visit(node)


def _find(visitor: type[_Scoped], *args: object) -> list[tuple[str, str, str]]:
    """What *visitor* finds across the Music Scout package, sorted."""
    package = Path(music_scout.__file__).parent
    found = []
    for path in sorted(package.rglob("*.py")):
        v = visitor(str(path.relative_to(package)), *args)
        v.visit(ast.parse(path.read_text(encoding="utf-8")))
        found += v.found
    return sorted(found)


class OnlyTheAskerRequestsPasses(unittest.TestCase):
    def test_routes_ask_only_through_the_asker_the_field_comes_from(self) -> None:
        """R3-PQ2: a route that called request_pass itself, or built its own
        asker, could ask for a pass without its responses saying so."""
        self.assertEqual(_find(_Calls, {"request_pass", "PassAsker"}), [
            ("PassAsker", "web/common.py", "reports_pass_request.handler"),
            ("request_pass", "web/common.py", "PassAsker.__call__"),
        ])

    def test_only_the_scheduler_and_request_pass_write_the_marker(self) -> None:
        """R4-2: nor may a route write the marker by calling pass_trigger
        itself. The scheduler rewrites it to keep a request it could not serve."""
        writes = [w for w in _find(_MarkerWrites) if w[1] != "scheduler.py"]
        self.assertEqual(writes, [("pass_trigger.request", "web/common.py", "request_pass")])


if __name__ == "__main__":
    unittest.main()
