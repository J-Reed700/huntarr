"""The UI reads only fields the API sends.

The UI fails closed on a field it does not get: a want without ``active`` is
not called idle, one without ``lossless_only`` is not offered YouTube Music,
and with no ``open_statuses`` nothing that depends on them is drawn. So a
field renamed or dropped on the server breaks nothing loudly in the browser;
it only hides things. Each row below names a field, the JS files that read
it, and the route whose answer carries it. One test checks the JS still reads
each field, so a row cannot go stale; the other asks a live server and checks
the field is in the answer.
"""
from __future__ import annotations

import json
import re
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

import music_scout
from tests.http_harness import LiveServer

_STATIC = Path(music_scout.__file__).parent / "web" / "static"
_ARTIST = "aaaaaaaa-0000-0000-0000-000000000001"
_RGID = "bbbbbbbb-0000-0000-0000-000000000001"
_DISCOGRAPHY = [{"rgid": _RGID, "album": "Debut", "year": 2001, "type": "Album", "secondary": []}]

Locate = Callable[[Any], dict]


def _whole(j: Any) -> dict:
    return j


def _first_want(j: Any) -> dict:
    return j["wants"][0]


def _the_want(j: Any) -> dict:
    return j["want"]


# (field, JS files that read it, GET route answering it ({id}: the want), where in the answer)
_READS: list[tuple[str, list[str], str, Locate]] = [
    ("open_statuses", ["core/status.js"], "/api/status", _whole),
    ("jobs_queued", ["app.js"], "/api/status", _whole),
    ("active", ["views/_primitives.js"], "/api/wants?status=wanted", _first_want),
    ("lossless_only", ["views/queue.js"], "/api/wants?status=wanted", _first_want),
    ("active", ["views/_primitives.js"], "/api/want?id={id}", _the_want),
    ("lossless_only", ["views/_want_drawer.js"], "/api/want?id={id}", _the_want),
    # an album's want comes from wants_status_map, which a want badge reads
    ("active", ["views/_primitives.js"], f"/api/artist_albums?id={_ARTIST}&name=Artist",
     lambda j: j["albums"][0]["want"]),
    ("gapfill_paused", ["views/settings.js"], "/api/automation", lambda j: j["programs"]),
    ("upgrade_paused", ["views/settings.js"], "/api/automation", lambda j: j["programs"]),
    ("sync_ready", ["views/settings.js"], "/api/settings", lambda j: j["spotify"]),
    ("api_ready", ["views/settings.js"], "/api/settings", lambda j: j["spotify"]),
    ("creds_saved", ["views/settings.js"], "/api/settings", lambda j: j["spotify"]),
    ("sync_ready", ["views/spotify.js"], "/api/spotify/overview", _whole),
]
# (field, JS files that read it, POST route answering it, its body ({id}: the want))
_ACTS: list[tuple[str, list[str], str, dict]] = [
    ("pass_request", ["core/pass.js"], "/api/pass", {}),
    ("dropped", ["views/queue.js"], "/api/drop_source", {"source": "playlist:nobody"}),
    ("dropped", ["views/queue.js", "views/_want_drawer.js"], "/api/drop", {"id": "{id}"}),
]


def _js_reads(rel: str, field: str) -> bool:
    return re.search(rf"\b{re.escape(field)}\b", (_STATIC / rel).read_text(encoding="utf-8")) is not None


class TheJsStillReadsEachField(unittest.TestCase):
    def test_every_row_names_a_field_its_files_read(self) -> None:
        for field, files, route, *_ in [*_READS, *_ACTS]:
            for rel in files:
                with self.subTest(field=field, js=rel, route=route):
                    self.assertTrue(_js_reads(rel, field), f"{rel} no longer reads {field}: drop or fix the row")


class TheApiSendsEachField(unittest.TestCase):
    def setUp(self) -> None:
        self.srv = self.enterContext(LiveServer())
        self.enterContext(mock.patch("music_scout.services.count_backfill.submit"))
        self.enterContext(mock.patch("music_scout.clients.mb.artist_release_groups", return_value=_DISCOGRAPHY))
        status, res = self._call("POST", "/api/request", {"rgid": _RGID, "artist": "Artist", "album": "Debut", "year": 2001})
        self.assertEqual((status, res.get("added")), (200, True), res)
        self.want_id = self._call("GET", "/api/wants?status=wanted")[1]["wants"][0]["id"]

    def _call(self, method: str, path: str, body: dict | None = None) -> tuple[int, Any]:
        status, raw = self.srv.request(method, path, body)
        return status, json.loads(raw or b"{}")

    def test_each_route_answers_the_field_the_ui_reads(self) -> None:
        for field, _files, route, locate in _READS:
            with self.subTest(field=field, route=route):
                status, res = self._call("GET", route.format(id=self.want_id))
                self.assertEqual(status, 200, res)
                self.assertIn(field, locate(res))
        # the drop last: it closes the want the reads above look at
        for field, _files, route, body in _ACTS:
            with self.subTest(field=field, route=route):
                sent = {k: self.want_id if v == "{id}" else v for k, v in body.items()}
                status, res = self._call("POST", route, sent)
                self.assertEqual(status, 200, res)
                self.assertIn(field, res)


if __name__ == "__main__":
    unittest.main()
