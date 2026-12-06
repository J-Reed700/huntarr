"""G-1 (review of CI-2): boolean settings read the same yes/no words everywhere.

Before the CI-2 warnings, every word that was not a "true" word meant False, so
``HUNTARR_SYNC_PLAYLISTS=n`` or ``HUNTARR_PROWLARR_FALLBACK=disabled`` turned a feature off.
Those words must still mean False; only a word that is neither true nor false falls back
to the default, with a warning. Web forms (``Ctx.bb``) accept the same words.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from huntarr import config
from huntarr.audit import RefusalTally
from huntarr.throttle import Throttle
from huntarr.web.context import Ctx

_ON_BY_DEFAULT = (
    ("HUNTARR_SYNC_PLAYLISTS", "sync_playlists"),
    ("HUNTARR_PROWLARR_FALLBACK", "prowlarr_fallback"),
    ("HUNTARR_PREFER_LOSSLESS", "prefer_lossless"),
)


class EnvBoolWordTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_dir = tmp.name
        self.addCleanup(config.clear_config_cache)

    def _build(self, **env: str) -> config.HuntarrConfig:
        config.clear_config_cache()
        with mock.patch.dict(os.environ, {"HUNTARR_STATE_DIR": self.state_dir, **env}, clear=True):
            return config.HuntarrConfig.from_env()

    def test_false_words_turn_a_default_on_setting_off(self) -> None:
        for word in ("n", "N", "disabled", "Disable", "no", "off", "false", "0"):
            for var, field in _ON_BY_DEFAULT:
                with self.subTest(var=var, word=word):
                    self.assertIs(getattr(self._build(**{var: word}), field), False, f"G-1: {var}={word!r}")

    def test_true_words_turn_a_default_off_setting_on(self) -> None:
        for word in ("y", "Y", "enable", "Enabled", "yes", "on", "true", "1"):
            with self.subTest(word=word):
                cfg = self._build(HUNTARR_YTMUSIC_FALLBACK=word)
                self.assertIs(cfg.ytmusic_fallback, True, f"G-1: HUNTARR_YTMUSIC_FALLBACK={word!r}")

    def test_only_unrecognised_words_keep_the_default_and_warn(self) -> None:
        with self.assertLogs("huntarr.config", "WARNING") as logs:
            cfg = self._build(HUNTARR_SYNC_PLAYLISTS="maybe")
        self.assertIs(cfg.sync_playlists, True)
        self.assertIn("HUNTARR_SYNC_PLAYLISTS", "\n".join(logs.output))


class WebFormBoolWordTests(unittest.TestCase):
    @staticmethod
    def _bb(value: str, default: bool) -> bool:
        ctx = Ctx(None, None, "POST", "/", {}, {"flag": value}, throttle=Throttle(), refusals=RefusalTally())  # type: ignore[arg-type]
        return ctx.bb("flag", default)

    def test_web_forms_read_the_same_words_as_the_environment(self) -> None:
        for word in ("n", "disabled", "no", "off", "false", "0", ""):
            with self.subTest(word=word):
                self.assertIs(self._bb(word, True), False, f"G-1: form value {word!r}")
        for word in ("y", "enabled", "yes", "on", "true", "1"):
            with self.subTest(word=word):
                self.assertIs(self._bb(word, False), True, f"G-1: form value {word!r}")
        self.assertIs(self._bb("maybe", True), True)
        self.assertIs(self._bb("maybe", False), False)


if __name__ == "__main__":
    unittest.main()
