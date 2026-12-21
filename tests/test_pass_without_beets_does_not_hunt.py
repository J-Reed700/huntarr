"""A pass that can't open the beets library must not hunt.

Reconcile is what marks an owned album's want as owned. Without it, a want
for an album that is already in the library still looks open, and the hunt
would download it again.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from music_scout.services import pipeline
from tests.test_pipeline import _create_beets_db, _make_cfg


class PassWithoutBeetsTest(unittest.TestCase):
    def _run(self, *, beets: bool) -> tuple[int, object]:
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(Path(d), apply=False)
            cfg.music_root.mkdir(parents=True)
            cfg.quarantine_dir.mkdir(parents=True)
            if beets:
                _create_beets_db(cfg.beets_db)
            with patch("music_scout.services.pipeline.SlskdClient") as slskd_cls, patch(
                "music_scout.services.pipeline.hunt", return_value={"searched": 0}
            ) as hunt:
                slskd_cls.return_value.__enter__.return_value.download_states.return_value = {}
                rc = pipeline.run_pass(cfg, apply=False)
            return rc, hunt

    def test_no_hunt_when_beets_is_unavailable(self) -> None:
        rc, hunt = self._run(beets=False)
        self.assertEqual(rc, 1)
        hunt.assert_not_called()

    def test_hunts_when_beets_is_available(self) -> None:
        rc, hunt = self._run(beets=True)
        self.assertEqual(rc, 0)
        hunt.assert_called_once()


if __name__ == "__main__":
    unittest.main()
