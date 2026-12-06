"""CI-4: the artist blocklist lives at the same path whether or not a cfg is passed."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from huntarr import blocklist
from huntarr.config import HuntarrConfig, clear_config_cache


class BlocklistPathRuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        clear_config_cache()
        self.addCleanup(clear_config_cache)
        blocklist.invalidate()
        self.addCleanup(blocklist.invalidate)

    def _assert_same_rule(self, env: dict[str, str]) -> None:
        with mock.patch.dict(os.environ, env, clear=True):
            clear_config_cache()
            self.assertEqual(
                blocklist.path(),
                blocklist.path(HuntarrConfig.from_env()),
                "CI-4: blocklist.path() without cfg must follow the configured rule",
            )

    def test_no_state_dir_env_and_no_automation_mount(self) -> None:
        # The default deployment: native blocklist in the default state dir.
        self._assert_same_rule({"HUNTARR_BEETS_AUTOMATION": str(self.root / "not-mounted")})

    def test_explicit_state_dir(self) -> None:
        self._assert_same_rule(
            {
                "HUNTARR_STATE_DIR": str(self.root / "state"),
                "HUNTARR_BEETS_AUTOMATION": str(self.root / "not-mounted"),
            }
        )

    def test_mounted_automation_dir(self) -> None:
        (self.root / "auto").mkdir()
        self._assert_same_rule({"HUNTARR_BEETS_AUTOMATION": str(self.root / "auto")})


if __name__ == "__main__":
    unittest.main()
