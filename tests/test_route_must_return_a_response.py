"""A route returns a ``Response``. The server once wrapped a dict (or None) in
a 200; no route relies on that, so a route that returns anything else is a
programming error, answered 500 and logged, never a made-up success."""
from __future__ import annotations

import unittest
from collections.abc import Callable
from typing import Any
from unittest import mock

from music_scout.web import router
from music_scout.web.router import Perm
from tests.http_harness import LiveServer


class RouteMustReturnAResponseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.live = LiveServer().__enter__()
        self.addCleanup(self.live.__exit__)

    def _get(self, returned: Any) -> int:
        route: dict[str, tuple[Callable, Perm]] = {
            "/api/_test/returns": (lambda _ctx: returned, Perm("viewer", False))
        }
        with mock.patch.dict(router._EXACT["GET"], route), \
             self.assertLogs("music_scout.webui", "ERROR") as logs:
            status, _body = self.live.request("GET", "/api/_test/returns")
        self.assertIn("not a Response", "\n".join(logs.output))
        return status

    def test_a_dict_is_no_response(self) -> None:
        self.assertEqual(self._get({"ok": True}), 500)

    def test_none_is_no_response(self) -> None:
        self.assertEqual(self._get(None), 500)


if __name__ == "__main__":
    unittest.main()
