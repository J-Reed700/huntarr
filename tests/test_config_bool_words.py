"""G-1 (review of CI-2): boolean settings read the same yes/no words everywhere.

Before the CI-2 warnings, every word that was not a "true" word meant False, so
``MUSIC_SCOUT_SYNC_PLAYLISTS=n`` or ``MUSIC_SCOUT_PROWLARR_FALLBACK=disabled`` turned a feature off.
Those words must still mean False; only a word that is neither true nor false falls back
to the default, with a warning. Web forms (``Ctx.bb``) accept the same words.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from music_scout.core import config
from music_scout.data.audit import RefusalTally
from music_scout.infra.throttle import Throttle
from music_scout.web.context import Ctx

_ON_BY_DEFAULT = (
    ("MUSIC_SCOUT_SYNC_PLAYLISTS", "sync_playlists"),
    ("MUSIC_SCOUT_PROWLARR_FALLBACK", "prowlarr_fallback"),
    ("MUSIC_SCOUT_PREFER_LOSSLESS", "prefer_lossless"),
)


class EnvBoolWordTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_dir = tmp.name
        self.addCleanup(config.clear_config_cache)

    def _build(self, **env: str) -> config.MusicScoutConfig:
        config.clear_config_cache()
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": self.state_dir, **env}, clear=True):
            return config.MusicScoutConfig.from_env()

    def test_false_words_turn_a_default_on_setting_off(self) -> None:
        for word in ("n", "N", "disabled", "Disable", "no", "off", "false", "0"):
            for var, field in _ON_BY_DEFAULT:
                with self.subTest(var=var, word=word):
                    self.assertIs(getattr(self._build(**{var: word}), field), False, f"G-1: {var}={word!r}")

    def test_true_words_turn_a_default_off_setting_on(self) -> None:
        for word in ("y", "Y", "enable", "Enabled", "yes", "on", "true", "1"):
            with self.subTest(word=word):
                cfg = self._build(MUSIC_SCOUT_YTMUSIC_FALLBACK=word)
                self.assertIs(cfg.ytmusic_fallback, True, f"G-1: MUSIC_SCOUT_YTMUSIC_FALLBACK={word!r}")

    def test_only_unrecognised_words_keep_the_default_and_warn(self) -> None:
        with self.assertLogs("music_scout.config", "WARNING") as logs:
            cfg = self._build(MUSIC_SCOUT_SYNC_PLAYLISTS="maybe")
        self.assertIs(cfg.sync_playlists, True)
        self.assertIn("MUSIC_SCOUT_SYNC_PLAYLISTS", "\n".join(logs.output))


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
