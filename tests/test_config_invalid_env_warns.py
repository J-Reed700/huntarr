"""CI-2: an invalid or out-of-range env value is logged (variable + default used), never silently replaced."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from huntarr.config import HuntarrConfig, clear_config_cache

# variable -> (bad value, expected field, field value after fallback, default text in the log)
_BAD = {
    "HUNTARR_INTERVAL": ("60", "interval", 1800, "1800"),
    "HUNTARR_PASS_DEADLINE": ("abc", "pass_deadline", 1200, "1200"),
    "HUNTARR_OWNED_COVERAGE": ("nan", "owned_coverage", 0.8, "0.8"),
    "HUNTARR_MAX_CANDIDATE_RATIO": ("lots", "max_candidate_ratio", 2.5, "2.5"),
    "HUNTARR_BACKOFF_SECONDS": ("60,soon", "backoff_seconds", (86_400, 259_200, 604_800), "86400"),
    "HUNTARR_PREFER_LOSSLESS": ("maybe", "prefer_lossless", True, "True"),
    "BEETS_CLI": ('beet "unterminated', "beets_cli", ("beet",), "beet"),
}


class InvalidEnvWarningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clear_config_cache()
        self.addCleanup(clear_config_cache)

    def _env(self, **extra: str):
        return mock.patch.dict(os.environ, {"HUNTARR_STATE_DIR": self.tmp.name, **extra}, clear=True)

    def test_each_bad_value_warns_with_variable_and_default(self) -> None:
        with self._env(**{name: bad for name, (bad, *_rest) in _BAD.items()}):
            with self.assertLogs("huntarr.config", "WARNING") as logs:
                cfg = HuntarrConfig.from_env()
        for name, (bad, field, value, default_text) in _BAD.items():
            with self.subTest(variable=name):
                self.assertEqual(getattr(cfg, field), value)
                lines = [line for line in logs.output if name in line]
                self.assertTrue(lines, f"CI-2: no warning names {name}={bad!r}")
                self.assertIn(default_text, lines[0], f"CI-2: warning for {name} must state the default used")
                # N-8: settings.json may still override the env var, so name the code default.
                self.assertIn("built-in default", lines[0])

    def test_valid_values_stay_quiet(self) -> None:
        with self._env(
            HUNTARR_INTERVAL="600",
            HUNTARR_OWNED_COVERAGE="0.9",
            HUNTARR_BACKOFF_SECONDS="60,120",
            HUNTARR_PREFER_LOSSLESS="off",
            HUNTARR_APPLY="yes",
            BEETS_CLI="beet -c /config/config.yaml",
        ):
            with self.assertNoLogs("huntarr.config", "WARNING"):
                cfg = HuntarrConfig.from_env()
        self.assertEqual(
            (cfg.interval, cfg.owned_coverage, cfg.backoff_seconds, cfg.prefer_lossless, cfg.apply),
            (600, 0.9, (60, 120), False, True),
        )


if __name__ == "__main__":
    unittest.main()
