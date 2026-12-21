"""CI-3: MusicScoutConfig's own defaults are exactly what from_env() builds from an empty environment."""
from __future__ import annotations

import dataclasses
import os
import tempfile
import unittest
from dataclasses import MISSING, fields
from pathlib import Path
from unittest import mock

from music_scout.core.config import MusicScoutConfig, clear_config_cache
from music_scout.data.removal import helper as removal_helper

# Intentional differences, each with the reason it cannot be a static default.
_PROBED_AT_BUILD = {
    # With MUSIC_SCOUT_QUARANTINE_DIR unset, from_env() enables quarantine only when the
    # conventional /quarantine mount exists on this host (see
    # test_config_empty_quarantine_dir_is_unset); a hand-built config has an explicit
    # quarantine_dir, which from_env() always treats as enabled.
    "quarantine_enabled",
}


def _required_fields() -> list[str]:
    return [
        f.name
        for f in fields(MusicScoutConfig)
        if f.default is MISSING and f.default_factory is MISSING
    ]


class SingleSourceDefaultsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clear_config_cache()
        self.addCleanup(clear_config_cache)

    def _from_empty_env(self) -> MusicScoutConfig:
        # Empty environment apart from a private state dir, so no host /state file leaks in.
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": self.tmp.name}, clear=True):
            return MusicScoutConfig.from_env()

    def test_every_dataclass_default_matches_the_empty_env_build(self) -> None:
        built = self._from_empty_env()
        by_default = MusicScoutConfig(**{name: getattr(built, name) for name in _required_fields()})
        diverged = {
            f.name: (getattr(by_default, f.name), getattr(built, f.name))
            for f in fields(MusicScoutConfig)
            if f.name not in _PROBED_AT_BUILD
            and getattr(by_default, f.name) != getattr(built, f.name)
        }
        self.assertEqual(
            diverged,
            {},
            "CI-3: field -> (MusicScoutConfig default, from_env() under an empty environment)",
        )

    def test_derived_beets_roots_follow_the_music_scout_mounts(self) -> None:
        built = self._from_empty_env()
        cfg = MusicScoutConfig(
            **{
                **{name: getattr(built, name) for name in _required_fields()},
                "music_root": Path("/data/music/"),
                "quarantine_dir": Path("/data/quarantine"),
            }
        )
        self.assertEqual(
            (cfg.effective_beets_music_root, cfg.effective_beets_quarantine_root),
            ("/data/music", "/data/quarantine"),
            "CI-3: unset beets roots must default to Music Scout's own music/quarantine paths",
        )
        self.assertEqual((cfg.beets_music_root, cfg.beets_quarantine_root), ("", ""))

    def test_replaced_mounts_carry_the_derived_beets_roots(self) -> None:
        """G-10: dataclasses.replace() of Music Scout's mounts must not leave stale beets roots behind."""
        moved = dataclasses.replace(
            self._from_empty_env(),
            music_root=Path("/data/music"),
            quarantine_dir=Path("/data/quarantine"),
        )
        argv, _env = removal_helper.exec_spec(moved, ["--preflight"])
        self.assertEqual(
            (argv[argv.index("--music-root") + 1], argv[argv.index("--quarantine-root") + 1]),
            ("/data/music", "/data/quarantine"),
            "G-10: the removal helper must be given the beets roots of the replaced mounts",
        )

    def test_ui_tunable_bounds_also_bound_the_env_vars(self) -> None:
        """G-11: UI_TUNABLE is the one bounds table for a tunable, in settings.json and env alike."""
        int_tunables = {k: v for k, v in MusicScoutConfig.UI_TUNABLE.items() if v is not None}
        baseline = self._from_empty_env()
        narrowed = {key: (lo, hi - 1) for key, (lo, hi) in int_tunables.items()}
        env = {f"MUSIC_SCOUT_{key.upper()}": str(hi) for key, (_lo, hi) in int_tunables.items()}
        clear_config_cache()
        with (
            mock.patch.dict(MusicScoutConfig.UI_TUNABLE, narrowed),
            mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": self.tmp.name, **env}, clear=True),
            mock.patch("music_scout.core.envparse.log"),
        ):
            built = MusicScoutConfig.from_env()
        for key in int_tunables:
            with self.subTest(tunable=key):
                self.assertEqual(
                    getattr(built, key),
                    getattr(baseline, key),
                    f"G-11: MUSIC_SCOUT_{key.upper()} above UI_TUNABLE[{key!r}] must fall back to the default",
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
