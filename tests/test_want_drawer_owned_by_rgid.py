"""The want drawer (``GET /api/want``) asks the library about the want's own
release group (``ident_rgid``, learned from any of its keys), not only one
spelled into the key it was first wanted under."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.core import config
from music_scout.data.audit import RefusalTally
from music_scout.data.library.library import OwnedResult
from music_scout.data.state import MusicScoutState
from music_scout.infra.db import reset_schema_cache
from music_scout.infra.throttle import Throttle
from music_scout.web import common
from music_scout.web.context import Ctx
from music_scout.web.routes import wants as wants_routes

RGID = "bbbbbbbb-0000-0000-0000-000000000001"


class WantDrawerOwnedByRgidTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": str(Path(self._tmp.name))}):
            config.clear_config_cache()
            self.cfg = config.MusicScoutConfig.from_env()
        self.addCleanup(config.clear_config_cache)
        self.addCleanup(reset_schema_cache)

    def test_a_want_keyed_by_spotify_is_looked_up_by_its_release_group(self) -> None:
        with MusicScoutState(self.cfg.state_db) as st:
            st.wants.upsert_want("sp-record", "Band", "Record", 2000, 10, "saved_albums", cfg=self.cfg)
            # The same album asked for by release group joins it as an alias.
            st.wants.upsert_want(f"request:rg:{RGID}", "Band", "Record", 2000, 10, "request", cfg=self.cfg)
            want = st.wants.want_by_key("sp-record")
        self.assertEqual((want.spotify_album_id, want.rgid), ("sp-record", RGID))

        lib = mock.Mock()
        lib.lookup_owned.return_value = OwnedResult(owned=True, album_id=7, item_count=10, coverage=1.0, expected=10)
        with mock.patch.object(common, "library", return_value=lib):
            resp = wants_routes.want(Ctx(mock.Mock(), self.cfg, "GET", "/api/want", {"id": [str(want.id)]}, {}, throttle=Throttle(), refusals=RefusalTally()))
        self.assertEqual(resp.code, 200, resp.body)
        self.assertEqual(lib.lookup_owned.call_args.kwargs["rgid"], RGID)
        self.assertTrue(json.loads(resp.body)["owned"]["owned"])


if __name__ == "__main__":
    unittest.main()
