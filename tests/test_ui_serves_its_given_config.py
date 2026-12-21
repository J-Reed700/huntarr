"""The UI server answers with the configuration it was started with.

``start_ui(cfg)`` bound its port and state DB from *cfg*, then built every
request's config from the environment instead, so one server ran on two
sources that could disagree: another token, another state dir. It now
takes one config source, asked at start and on every request, so settings
saved from the UI still apply without a restart.
"""
from __future__ import annotations

import http.client
import unittest
from dataclasses import replace

from music_scout.web import start_ui
from tests.http_harness import TOKEN, LiveServer

_GIVEN = "given-token-" + "x" * 40


class GivenConfigTest(unittest.TestCase):
    def _status(self, port: int, token: str) -> int:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request("GET", "/api/status", headers={"X-Music-Scout-Token": token})
            return conn.getresponse().status
        finally:
            conn.close()

    def test_requests_use_the_source_it_was_given(self) -> None:
        with LiveServer() as live:
            given = replace(live.cfg, ui_token=_GIVEN)
            server = start_ui(lambda: given, host="127.0.0.1", port=0)
            assert server is not None
            try:
                port = server.server_address[1]
                self.assertEqual(self._status(port, _GIVEN), 200,
                                 "the server refused the token it was configured with")
                self.assertEqual(self._status(port, TOKEN), 401,
                                 "the server took the environment's token instead")
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
