"""Two processes editing the download registry never lose each other's writes.

The registry was ``downloads/index.json``, read, changed and rewritten under
an in-process lock only. The builder rewrote it every second, so a change
another process made between its read and its write was lost.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from music_scout.core import config
from music_scout.services import downloads
from tests.support.bundles import seed_bundles

_ROUNDS = 150


class SharedRegistryTest(unittest.TestCase):
    def test_concurrent_edits_from_two_processes_all_land(self) -> None:
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": d}):
            config.clear_config_cache()
            cfg = config.MusicScoutConfig.from_env()
            seed_bundles(cfg, [
                {"id": "b1", "status": "ready", "created_ts": 1, "served": 0},
                {"id": "b2", "status": "building", "created_ts": 2, "bytes_done": 0},
            ])
            other = subprocess.Popen(
                [sys.executable, "-c", textwrap.dedent(f"""
                    from music_scout.core import config
                    from music_scout.services import downloads
                    cfg = config.MusicScoutConfig.from_env()
                    for _ in range({_ROUNDS}):
                        downloads.mark_served(cfg, "b1")
                """)],
                cwd=Path(__file__).resolve().parent.parent,
                env={**os.environ, "MUSIC_SCOUT_STATE_DIR": d},
            )
            for i in range(1, _ROUNDS + 1):
                downloads._update(cfg, "b2", bytes_done=i)
            self.assertEqual(other.wait(60), 0)
            self.assertEqual(downloads.get(cfg, "b1")["served"], _ROUNDS, "a served count was lost")
            self.assertEqual(downloads.get(cfg, "b2")["bytes_done"], _ROUNDS, "a progress write was lost")
            config.clear_config_cache()

    def test_a_json_registry_is_imported_once(self) -> None:
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": d}):
            config.clear_config_cache()
            cfg = config.MusicScoutConfig.from_env()
            legacy = downloads._dir(cfg) / "index.json"
            legacy.write_text('[{"id": "old", "status": "ready", "created_ts": 5}]', encoding="utf-8")
            (downloads._dir(cfg) / "old.zip").write_bytes(b"zip")
            downloads.recover_on_startup(cfg)
            self.assertEqual(downloads.get(cfg, "old")["status"], "ready")
            self.assertTrue((downloads._dir(cfg) / "old.zip").exists(), "an imported bundle's archive was removed")
            self.assertFalse(legacy.exists())
            config.clear_config_cache()


if __name__ == "__main__":
    unittest.main()
