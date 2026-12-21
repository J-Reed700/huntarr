"""DATA-11: domain.atomic_write_bytes makes its rename durable."""
from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.core import domain


class AtomicWriteDirFsyncTests(unittest.TestCase):
    def test_parent_directory_is_fsynced_after_the_replace(self) -> None:
        """DATA-11: without a directory fsync a crash can lose the rename itself."""
        real_fsync = os.fsync
        synced: list[tuple[bool, bool]] = []

        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "state.json"

            def recording_fsync(fd: int) -> None:
                synced.append((stat.S_ISDIR(os.fstat(fd).st_mode), target.exists()))
                real_fsync(fd)

            with mock.patch("os.fsync", recording_fsync):
                domain.atomic_write_bytes(target, b"{}")

            self.assertEqual(target.read_bytes(), b"{}")
        self.assertIn((True, True), synced, "DATA-11: directory not fsynced after os.replace")


if __name__ == "__main__":
    unittest.main()
