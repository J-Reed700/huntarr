"""The PID-1 reaper reaps an orphan that reuses a collected child's PID.

A tracked ``Popen`` stays registered from its child's exit until its owner
unregisters it. If the kernel gives that PID to an orphan in between, the
reaper asked the old ``Popen``, whose ``wait()`` returns the stored code and
reaps nothing. The reaper then saw the same zombie again, which ends its
sweep, so that zombie and every one after it waited for the owner.
"""
from __future__ import annotations

import os
import subprocess
import unittest
from types import SimpleNamespace
from unittest import mock

from music_scout import scheduler
from music_scout.infra import proc_registry


class RecycledPidTest(unittest.TestCase):
    def test_an_orphan_on_a_collected_childs_pid_is_reaped(self) -> None:
        collected = mock.MagicMock(spec=subprocess.Popen, pid=4242, returncode=0)
        with mock.patch("music_scout.infra.proc_registry.subprocess.Popen", return_value=collected):
            proc_registry.spawn(["job"], tag="owner-not-yet-unregistered")
        self.addCleanup(proc_registry.unregister, collected)
        orphan = SimpleNamespace(si_pid=4242)
        with mock.patch("music_scout.scheduler.os.waitid", side_effect=[orphan, None], create=True), \
                mock.patch("music_scout.scheduler.os.waitpid", return_value=(4242, 0)) as waitpid:
            scheduler._reap_zombies()
        waitpid.assert_called_once_with(4242, os.WNOHANG)
        collected.wait.assert_not_called()


if __name__ == "__main__":
    unittest.main()
