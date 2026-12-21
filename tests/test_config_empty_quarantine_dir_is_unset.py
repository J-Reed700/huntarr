"""CI-6: an empty MUSIC_SCOUT_QUARANTINE_DIR means "unset", and .env.example leaves derived roots derived."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.core.config import MusicScoutConfig, clear_config_cache
from tests.support.repo_files import env_file_assignments, read


class EmptyQuarantineDirTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clear_config_cache()
        self.addCleanup(clear_config_cache)

    def _build(self, quarantine_env: dict[str, str], conventional_mount: bool) -> MusicScoutConfig:
        orig_exists = Path.exists

        def _exists(p: Path) -> bool:
            if str(p) == "/quarantine":
                return conventional_mount
            return orig_exists(p)

        env = {"MUSIC_SCOUT_STATE_DIR": self.tmp.name, **quarantine_env}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(Path, "exists", autospec=True, side_effect=_exists),
        ):
            return MusicScoutConfig.from_env()

    def test_empty_value_uses_the_conventional_mount_like_unset(self) -> None:
        for raw in ("", "   "):
            for mounted in (True, False):
                with self.subTest(value=repr(raw), quarantine_mounted=mounted):
                    clear_config_cache()
                    unset = self._build({}, mounted)
                    clear_config_cache()
                    empty = self._build({"MUSIC_SCOUT_QUARANTINE_DIR": raw}, mounted)
                    self.assertEqual(
                        (empty.quarantine_dir, empty.quarantine_enabled),
                        (unset.quarantine_dir, unset.quarantine_enabled),
                        "CI-6: MUSIC_SCOUT_QUARANTINE_DIR='' must behave exactly like unset",
                    )
                    self.assertEqual(empty.quarantine_enabled, mounted)

    def test_explicit_dir_is_enabled_even_before_it_is_mounted(self) -> None:
        cfg = self._build({"MUSIC_SCOUT_QUARANTINE_DIR": "/srv/q"}, conventional_mount=False)
        self.assertEqual((cfg.quarantine_dir, cfg.quarantine_enabled), (Path("/srv/q"), True))

    def test_env_example_does_not_pin_derived_beets_roots(self) -> None:
        active = env_file_assignments(read(".env.example"))
        pinned = sorted(
            k for k in ("MUSIC_SCOUT_BEETS_MUSIC_ROOT", "MUSIC_SCOUT_BEETS_QUARANTINE_ROOT") if k in active
        )
        self.assertEqual(
            pinned,
            [],
            "CI-6: .env.example must leave the beets roots unset so they follow "
            "MUSIC_SCOUT_MUSIC_ROOT / MUSIC_SCOUT_QUARANTINE_DIR",
        )


if __name__ == "__main__":
    unittest.main()
