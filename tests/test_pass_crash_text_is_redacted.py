"""A crashed pass records its error redacted, and viewers never see it.

The crash handler wrote ``str(exc)`` to heartbeat.json and to the pass
history as it was. An exception naming a URL carries its credentials and
query, and ``/api/pulse`` and ``/api/pass_history`` return the history to
any signed-in user. The text is redacted now, and a viewer gets the pass
without its error details, as ``/api/status`` already does for sync errors.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from huntarr import pipeline
from huntarr.auth import Principal
from huntarr.state import HuntarrState
from huntarr.web.context import Ctx
from huntarr.web.routes import core as core_routes
from tests.test_pipeline import _make_cfg

_BOOM = "POST https://admin:hunter2@slskd.lan/api/v0?apikey=k3y failed"


class CrashTextTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = _make_cfg(Path(tmp.name), apply=False)
        with patch("huntarr.pipeline.storage.summary", side_effect=RuntimeError(_BOOM)):
            self.assertEqual(pipeline.run_pass(self.cfg, apply=False), 1)

    def _ctx(self, role: str) -> Ctx:
        user = Principal(id=1, username="u", display="u", role=role)
        return Ctx(handler=None, cfg=self.cfg, method="GET", path="/", query={}, body={}, user=user)

    def test_the_recorded_crash_is_redacted(self) -> None:
        heartbeat = (self.cfg.state_dir / "heartbeat.json").read_text(encoding="utf-8")
        with HuntarrState(self.cfg.state_db) as st:
            stored = json.dumps(st.recent_passes_parsed(1))
        for where, text in (("heartbeat.json", heartbeat), ("pass history", stored)):
            self.assertNotIn("hunter2", text, f"{where} kept the URL's password")
            self.assertNotIn("k3y", text, f"{where} kept the URL's query")
            self.assertIn("slskd.lan", text, f"{where} lost the host")

    def test_a_viewer_gets_no_error_text(self) -> None:
        for route in (core_routes.pass_history, core_routes.pulse):
            body = json.loads(route(self._ctx("viewer")).body)
            self.assertNotIn("slskd.lan", json.dumps(body["passes"]),
                             f"{route.__name__} showed a viewer the crash text")
            self.assertFalse(body["passes"][0]["ok"])

    def test_an_operator_still_gets_it(self) -> None:
        body = json.loads(core_routes.pass_history(self._ctx("operator")).body)
        self.assertIn("slskd.lan", body["passes"][0]["stats"]["error"])


if __name__ == "__main__":
    unittest.main()
