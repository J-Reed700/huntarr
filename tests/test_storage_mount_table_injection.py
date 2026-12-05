"""CI-10: storage health reads the mount table the config names, not always the host's /proc."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from huntarr import storage
from huntarr.config import HuntarrConfig, clear_config_cache
from tests.support.mountinfo import ROOT_FSTYPE, fake_mountinfo


class MountTableInjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        clear_config_cache()
        self.addCleanup(clear_config_cache)

    def _merged_mount(self, summary: dict) -> tuple[str | None, str | None]:
        return summary["merged"]["mountpoint"], summary["merged"]["fstype"]

    def test_summary_reads_the_mount_table_named_by_cfg(self) -> None:
        cfg = SimpleNamespace(
            music_root=self.root,
            quarantine_dir=self.root,
            storage_fstype=None,
            mountinfo=fake_mountinfo(self.root),
        )
        self.assertEqual(
            self._merged_mount(storage.summary(cfg)),
            ("/", ROOT_FSTYPE),
            "CI-10: storage.summary(cfg) must probe cfg.mountinfo, not the host's /proc/self/mountinfo",
        )

    def test_from_env_takes_the_mount_table_from_HUNTARR_MOUNTINFO(self) -> None:
        env = {
            "HUNTARR_STATE_DIR": str(self.root),
            "HUNTARR_MUSIC_ROOT": str(self.root),
            "HUNTARR_QUARANTINE_DIR": str(self.root),
            "HUNTARR_MOUNTINFO": fake_mountinfo(self.root),
        }
        with mock.patch.dict(os.environ, env, clear=True):
            cfg = HuntarrConfig.from_env()
        self.assertEqual(
            self._merged_mount(storage.summary(cfg)),
            ("/", ROOT_FSTYPE),
            "CI-10: HUNTARR_MOUNTINFO must reach storage health through HuntarrConfig",
        )


if __name__ == "__main__":
    unittest.main()
