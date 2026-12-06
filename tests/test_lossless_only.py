"""An upgrade want is satisfied only by a lossless copy: the hunter, the fallbacks and
the API read one rule, ``Want.lossless_only``."""
from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from huntarr import config, hunting
from huntarr.db import reset_schema_cache
from huntarr.slskd_client import SlskdClient
from huntarr.state import HuntarrState
from huntarr.web import common
from huntarr.web.context import Ctx
from huntarr.web.routes import automation as automation_routes
from huntarr.web.routes import wants as wants_routes


class LosslessOnlyTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        state_dir = Path(self._tmp.name)
        with mock.patch.dict(os.environ, {"HUNTARR_STATE_DIR": str(state_dir)}):
            config.clear_config_cache()
            self.cfg = dataclasses.replace(
                config.HuntarrConfig.from_env(),
                state_db=state_dir / "huntarr.db",
                min_bitrate=192,
                ytmusic_fallback=False,
            )
        self.st = HuntarrState(self.cfg.state_db)
        self.slskd = mock.MagicMock(spec=SlskdClient)
        lossy = [
            {"filename": f"Band/Record/{n:02}.mp3", "size": 9_000_000, "bitRate": 320}
            for n in range(1, 11)
        ]
        self.slskd.search.return_value = [{"username": "p1", "hasFreeUploadSlot": True, "files": lossy}]

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        config.clear_config_cache()
        self._tmp.cleanup()

    def _hunt(self) -> None:
        hunting.hunt(self.cfg, self.st, self.slskd, None, True, 2, time.time() + 60)

    def test_hunter_never_grabs_a_lossy_copy_for_an_upgrade(self) -> None:
        """R2-3: a 320 kbps copy an ordinary want takes is refused for an upgrade want."""
        self.st.upsert_want("upgrade:beets:9", "Band", "Record", 2000, 10, "upgrade")
        self._hunt()
        self.slskd.enqueue.assert_not_called()
        self.assertEqual(self.st.want_by_key("upgrade:beets:9").status, "wanted",
                         "R2-3: an upgrade want grabbed a lossy copy")
        self.st.upsert_want("sp-record", "Band", "Record", 2000, 10, "saved_albums")
        self._hunt()
        self.assertEqual(self.slskd.enqueue.call_count, 1, "the lossy copy is not a viable candidate at all")
        self.assertEqual(self.st.want_by_key("sp-record").status, "grabbed")

    def _api(self, handler, method: str, query: dict, body: dict) -> dict:
        with (
            mock.patch.object(common, "spawn_pass"),
            mock.patch("huntarr.library.get_cached_library", return_value=None),
        ):
            return json.loads(handler(Ctx(mock.Mock(), self.cfg, method, "/", query, body)).body)

    def test_api_reports_the_lossless_rule_after_clear_and_retry(self) -> None:
        """R2-lossless: /api/wants and /api/want say which wants only a lossless copy
        satisfies, by the rule the server enforces: an upgrade want cleared with its
        program and retried is still lossless-only, and an ordinary want is not."""
        self.st.upsert_want("upgrade:beets:9", "Band", "Record", 2000, 10, "upgrade")
        self.st.upsert_want("sp-other", "Band", "Other", 2000, 10, "saved_albums")
        upgrade = self.st.want_id_by_key("upgrade:beets:9")
        self._api(automation_routes.program, "POST", {}, {"program": "upgrade", "action": "clear"})
        self._api(wants_routes.retry, "POST", {}, {"id": upgrade})
        self.assertEqual(self.st.get_want(upgrade).status, "wanted")
        rows = self._api(wants_routes.wants, "GET", {}, {})["wants"]
        listed = {w["spotify_album_id"]: w.get("lossless_only") for w in rows}
        self.assertEqual(listed, {"upgrade:beets:9": True, "sp-other": False}, "R2-lossless: /api/wants")
        one = self._api(wants_routes.want, "GET", {"id": [str(upgrade)]}, {})
        self.assertIs(one["want"].get("lossless_only"), True, "R2-lossless: /api/want")


if __name__ == "__main__":
    unittest.main()
