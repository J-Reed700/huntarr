"""CI-10: storage health reads the mount table the config names, not always the host's /proc."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from music_scout.core import storage
from music_scout.core.config import MusicScoutConfig, clear_config_cache
from tests.support.mountinfo import ROOT_FSTYPE, ROOT_ONLY_MOUNTINFO, HostMountTableRead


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
            quarantine_enabled=True,
            storage_fstype=None,
            mountinfo=ROOT_ONLY_MOUNTINFO,
        )
        self.assertEqual(
            self._merged_mount(storage.summary(cfg)),
            ("/", ROOT_FSTYPE),
            "CI-10: storage.summary(cfg) must probe cfg.mountinfo, not the host's /proc/self/mountinfo",
        )

    def test_summary_takes_the_fstype_from_cfg_not_the_environment(self) -> None:
        """N2-1: storage_fstype=None means any filesystem, whatever MUSIC_SCOUT_STORAGE_FSTYPE says."""
        cfg = SimpleNamespace(
            music_root=self.root,
            quarantine_dir=self.root,
            quarantine_enabled=True,
            storage_fstype=None,
            mountinfo=ROOT_ONLY_MOUNTINFO,
        )
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STORAGE_FSTYPE": "fuse.mergerfs"}):
            got = storage.summary(cfg)
        self.assertIsNone(got["required_fstype"], "N2-1: summary must not read the env var behind cfg's back")
        self.assertTrue(got["ok"], got.get("error"))

    def test_a_cfg_without_a_mount_table_is_an_error_not_a_host_read(self) -> None:
        """N2-1: no fallback to the host's mount table for a config that lacks one."""
        cfg = SimpleNamespace(
            music_root=self.root, quarantine_dir=self.root, quarantine_enabled=True, storage_fstype=None
        )
        with self.assertRaises(AttributeError):
            storage.summary(cfg)

    def test_reading_the_host_mount_table_fails_the_test(self) -> None:
        """N2-1: the suite-wide guard (tests/__init__.py) is on, so a test that forgets to
        inject a mount table fails instead of depending on the host."""
        with self.assertRaises(HostMountTableRead):
            storage.probe(self.root)

    def test_the_mount_table_is_not_an_environment_setting(self) -> None:
        """N-7: the mount table is a constructor-only test seam; no env var reaches it."""
        env = {"MUSIC_SCOUT_STATE_DIR": str(self.root), "MUSIC_SCOUT_MOUNTINFO": ROOT_ONLY_MOUNTINFO}
        with mock.patch.dict(os.environ, env, clear=True):
            cfg = MusicScoutConfig.from_env()
        self.assertEqual(cfg.mountinfo, storage.MOUNTINFO, "N-7: from_env() must not read MUSIC_SCOUT_MOUNTINFO")


if __name__ == "__main__":
    unittest.main()
