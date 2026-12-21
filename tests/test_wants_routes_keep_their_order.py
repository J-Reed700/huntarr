"""Two orderings the wants routes kept before their rules moved to services.

- ``POST /api/add`` refused a blocked artist (409) before it checked the year
  and track count (400). A blocked artist sent with a bad count still hears
  that it is blocked.
- ``POST /api/candidates`` read what it needed from the state and closed it
  before the slskd search, which can take 30 s. No connection is held across
  the network call.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data.audit import RefusalTally
from music_scout.data.state import MusicScoutState
from music_scout.infra.db import reset_schema_cache
from music_scout.infra.throttle import Throttle
from music_scout.services import hunting
from music_scout.web.context import Ctx, answer
from music_scout.web.routes import wants as wants_routes
from tests.support.configs import make_cfg


class WantsRoutesKeepTheirOrder(unittest.TestCase):
    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.cfg = make_cfg(state_dir=Path(tmp), slskd_api_key="k")
        self.addCleanup(reset_schema_cache)

    def _post(self, route, path: str, body: dict):
        ctx = Ctx(None, self.cfg, "POST", path, {}, body, throttle=Throttle(), refusals=RefusalTally())
        return answer(route, ctx)

    def test_a_blocked_artist_hears_it_is_blocked_before_a_bad_count(self) -> None:
        with mock.patch("music_scout.data.blocklist.is_blocked", return_value=True):
            resp = self._post(
                wants_routes.add, "/api/add", {"artist": "Blocked Band", "album": "X", "tracks": -1}
            )
        self.assertEqual(resp.code, 409, resp.body)
        self.assertIn("blocklist", json.loads(resp.body)["error"])

    def test_a_bad_count_is_still_refused(self) -> None:
        resp = self._post(wants_routes.add, "/api/add", {"artist": "Band", "album": "X", "tracks": -1})
        self.assertEqual(resp.code, 400, resp.body)
        self.assertEqual(json.loads(resp.body)["error"], "year and tracks must be non-negative")

    def test_candidates_closes_the_state_before_the_slskd_search(self) -> None:
        with MusicScoutState(self.cfg.state_db) as st:
            st.wants.upsert_want("manual:a:b", "A", "B", 0, None, "manual", cfg=self.cfg)
            want_id = st.wants.want_id_by_key("manual:a:b")
        events: list[str] = []
        real_close = MusicScoutState.close

        def close(state: MusicScoutState) -> None:
            events.append("state closed")
            real_close(state)

        def find(*_args, **_kwargs) -> hunting.CandidateSearch:
            events.append("slskd search")
            return hunting.CandidateSearch([], "q", rejected=None)

        with (
            mock.patch.object(MusicScoutState, "close", close),
            mock.patch.object(hunting, "find_candidates", find),
            mock.patch("music_scout.clients.slskd_client.SlskdClient"),
        ):
            resp = self._post(wants_routes.candidates, "/api/candidates", {"id": want_id})
        self.assertEqual(resp.code, 200, resp.body)
        self.assertEqual(events, ["state closed", "slskd search"],
                         "the state stayed open across the slskd search")


if __name__ == "__main__":
    unittest.main()
