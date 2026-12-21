"""The radio route reaches AudioMuse through the shared HTTP client.

``/api/radio`` called ``requests.get`` itself and returned the exception
text to the browser. requests echoes a URL it cannot route, so an
``AUDIOMUSE_URL`` carrying credentials was shown back whole. The shared
client redacts its errors; the route uses it now.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from music_scout.data.audit import RefusalTally
from music_scout.data.auth import Principal
from music_scout.infra.throttle import Throttle
from music_scout.web.context import Ctx, answer
from music_scout.web.routes import spotify as spotify_routes
from tests.scheduler_harness import make_cfg


class RadioRedactionTest(unittest.TestCase):
    def test_a_failed_request_does_not_echo_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            cfg = replace(make_cfg(Path(d)), audiomuse_url="admin:s3cret@audiomuse:8000",
                          audiomuse_token="tok", navidrome_user="nd")
            user = Principal(id=1, username="op", display="op", role="admin")
            ctx = Ctx(handler=None, cfg=cfg, method="POST", path="/api/radio", query={},
                      body={"title": "Roads", "artist": "Portishead"}, user=user, throttle=Throttle(), refusals=RefusalTally())
            res = answer(spotify_routes.radio, ctx)
        self.assertEqual(res.code, 502)
        error = json.loads(res.body)["error"]
        self.assertNotIn("s3cret", error, "the radio error showed AUDIOMUSE_URL's password")
        self.assertTrue(error.startswith("AudioMuse:"), error)


if __name__ == "__main__":
    unittest.main()
