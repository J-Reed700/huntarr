"""is_locked() must see a held lock when /proc/locks names another device.

/proc/locks prints the device of the inode's superblock. On a Btrfs subvolume
(and other filesystems that give stat() an anonymous device) that differs from
os.stat().st_dev, so matching on device:inode alone missed every held lock: the
scheduler then took a running pass for a wedged one and the Spotify tab showed
a running sync as partial.
"""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.core import lock


def _fake_proc_locks(text: str):
    real_open = open

    def fake_open(path, *args, **kwargs):
        if str(path) == "/proc/locks":
            return io.StringIO(text)
        return real_open(path, *args, **kwargs)

    return mock.patch("music_scout.core.lock.open", create=True, side_effect=fake_open)


class LockProbeDeviceMismatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.lock_file = Path(self._tmp.name) / "pass.lock"
        self.lock_file.write_text("pid=4242 ts=1 cmd=music-scout pass\n", encoding="utf-8")
        st = self.lock_file.stat()
        self.ino = st.st_ino
        self.dev = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}"
        # A device that is not the one stat() reports, as Btrfs gives.
        self.other_dev = "00:2b" if self.dev != "00:2b" else "00:2c"

    def test_held_lock_reported_under_another_device_is_seen(self) -> None:
        text = f"1: FLOCK  ADVISORY  WRITE 4242 {self.other_dev}:{self.ino} 0 EOF\n"
        with _fake_proc_locks(text):
            self.assertTrue(lock.is_locked(self.lock_file))

    def test_same_inode_number_held_by_another_process_elsewhere_is_not_ours(self) -> None:
        text = f"1: FLOCK  ADVISORY  WRITE 777 {self.other_dev}:{self.ino} 0 EOF\n"
        with _fake_proc_locks(text):
            self.assertFalse(lock.is_locked(self.lock_file))

    def test_a_waiter_is_not_a_holder(self) -> None:
        text = f"1: -> FLOCK  ADVISORY  WRITE 4242 {self.other_dev}:{self.ino} 0 EOF\n"
        with _fake_proc_locks(text):
            self.assertFalse(lock.is_locked(self.lock_file))

    def test_matching_device_still_counts(self) -> None:
        text = f"1: FLOCK  ADVISORY  WRITE 9 {self.dev}:{self.ino} 0 EOF\n"
        with _fake_proc_locks(text):
            self.assertTrue(lock.is_locked(self.lock_file))

    def test_no_lock_listed_is_not_locked(self) -> None:
        with _fake_proc_locks("1: POSIX  ADVISORY  WRITE 1 08:01:1 0 EOF\n"):
            self.assertFalse(lock.is_locked(self.lock_file))


if __name__ == "__main__":
    unittest.main()
