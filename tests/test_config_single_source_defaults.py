"""CI-3: HuntarrConfig's own defaults are exactly what from_env() builds from an empty environment."""
from __future__ import annotations

import os
import tempfile
import unittest
from dataclasses import MISSING, fields
from pathlib import Path
from unittest import mock

from huntarr.config import HuntarrConfig, clear_config_cache

# Intentional differences, each with the reason it cannot be a static default.
_PROBED_AT_BUILD = {
    # With HUNTARR_QUARANTINE_DIR unset, from_env() enables quarantine only when the
    # conventional /quarantine mount exists on this host (see
    # test_config_empty_quarantine_dir_is_unset); a hand-built config has an explicit
    # quarantine_dir, which from_env() always treats as enabled.
    "quarantine_enabled",
}


def _required_fields() -> list[str]:
    return [
        f.name
        for f in fields(HuntarrConfig)
        if f.default is MISSING and f.default_factory is MISSING
    ]


class SingleSourceDefaultsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clear_config_cache()
        self.addCleanup(clear_config_cache)

    def _from_empty_env(self) -> HuntarrConfig:
        # Empty environment apart from a private state dir, so no host /state file leaks in.
        with mock.patch.dict(os.environ, {"HUNTARR_STATE_DIR": self.tmp.name}, clear=True):
            return HuntarrConfig.from_env()

    def test_every_dataclass_default_matches_the_empty_env_build(self) -> None:
        built = self._from_empty_env()
        by_default = HuntarrConfig(**{name: getattr(built, name) for name in _required_fields()})
        diverged = {
            f.name: (getattr(by_default, f.name), getattr(built, f.name))
            for f in fields(HuntarrConfig)
            if f.name not in _PROBED_AT_BUILD
            and getattr(by_default, f.name) != getattr(built, f.name)
        }
        self.assertEqual(
            diverged,
            {},
            "CI-3: field -> (HuntarrConfig default, from_env() under an empty environment)",
        )

    def test_derived_beets_roots_follow_the_huntarr_mounts(self) -> None:
        built = self._from_empty_env()
        cfg = HuntarrConfig(
            **{
                **{name: getattr(built, name) for name in _required_fields()},
                "music_root": Path("/data/music/"),
                "quarantine_dir": Path("/data/quarantine"),
            }
        )
        self.assertEqual(
            (cfg.beets_music_root, cfg.beets_quarantine_root),
            ("/data/music", "/data/quarantine"),
            "CI-3: unset beets roots must default to Huntarr's own music/quarantine paths",
        )

    def test_ytmusic_cookies_live_in_the_state_dir(self) -> None:
        built = self._from_empty_env()
        self.assertEqual(
            built.ytmusic_cookies_file,
            Path(self.tmp.name) / "yt_cookies.txt",
            "CI-3: the YouTube cookies file is derived from state_dir",
        )


if __name__ == "__main__":
    unittest.main()
