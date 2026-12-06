"""Every yt-dlp child is registered in proc_registry as it is spawned and stays there
until its exit status is collected, so the PID-1 reaper never takes it. It runs in its
own session, and a timeout kills its whole process group. The account probe runs inside
PID 1 (the web UI) and gets no pre-exec hook (D-5, OPS-10)."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from huntarr import proc_registry, ytmusic
from tests.scheduler_harness import make_cfg

# Starts a grandchild (as yt-dlp does with ffmpeg), records its pid, then hangs.
_HANG_WITH_GRANDCHILD = textwrap.dedent("""
    import pathlib, subprocess, sys, time
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    pathlib.Path({pid_file!r}).write_text(str(child.pid))
    time.sleep(60)
""")


def _die_with_parent() -> None:
    """Stands in for the Linux PDEATHSIG hook on every platform."""


def _is_zombie(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] == "Z"


def _gone(pid: int, within: float = 5.0) -> bool:
    """True once *pid* has exited; a zombie still awaiting its reaper counts."""
    end = time.monotonic() + within
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        if _is_zombie(pid):
            return True
        time.sleep(0.02)
    return False


class YtDlpTrackedChildren(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.cfg = make_cfg(self.tmp)
        self.spawns: list[tuple[subprocess.Popen, bool, dict]] = []
        real_popen = subprocess.Popen

        def spy(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            self.spawns.append((proc, proc_registry._lock.locked(), kwargs))
            return proc

        for patcher in (
            mock.patch("subprocess.Popen", side_effect=spy),
            mock.patch.object(ytmusic, "_die_with_parent_hook", return_value=_die_with_parent),
            mock.patch.object(ytmusic, "ytdlp_available", return_value=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _ytdlp(self, script: str) -> mock._patch:
        return mock.patch.object(ytmusic, "_base_ytdlp_cmd", return_value=[sys.executable, "-c", script])

    def _assert_one_tracked_spawn(self, *, hook) -> subprocess.Popen:
        self.assertEqual(len(self.spawns), 1, self.spawns)
        proc, locked, kwargs = self.spawns[0]
        self.assertTrue(locked, "D-5: yt-dlp was spawned outside proc_registry")
        self.assertTrue(kwargs.get("start_new_session"), "D-5: yt-dlp shares huntarr's session")
        self.assertIs(kwargs.get("preexec_fn"), hook)
        with proc_registry.held() as tracked:
            self.assertNotIn(proc, tracked.values(), "D-5: yt-dlp stayed registered after it was collected")
        self.assertIsNotNone(proc.returncode)
        return proc

    def test_the_probe_is_tracked_and_gets_no_pre_exec_hook(self) -> None:
        with self._ytdlp("print('{}')"):
            ytmusic.probe_account(self.cfg)
        self._assert_one_tracked_spawn(hook=None)

    def test_a_download_run_is_tracked_and_dies_with_its_parent(self) -> None:
        with self._ytdlp("print('ok')"):
            out = ytmusic._run_ytdlp(self.cfg, [], timeout=30, die_with_parent=True)
        self.assertEqual((out.returncode, out.stdout.strip()), (0, "ok"))
        self._assert_one_tracked_spawn(hook=_die_with_parent)

    def test_a_timeout_kills_the_group_and_unregisters_the_child(self) -> None:
        pid_file = self.tmp / "grandchild"
        started = time.monotonic()
        with (
            self._ytdlp(_HANG_WITH_GRANDCHILD.format(pid_file=str(pid_file))),
            self.assertRaises(subprocess.TimeoutExpired),
        ):
            ytmusic._run_ytdlp(self.cfg, [], timeout=1.5, die_with_parent=True)
        self.assertLess(time.monotonic() - started, 10, "the timeout did not stop yt-dlp")
        self._assert_one_tracked_spawn(hook=_die_with_parent)
        self.assertTrue(pid_file.exists(), "fake yt-dlp never started its child")
        self.assertTrue(_gone(int(pid_file.read_text())), "D-5: yt-dlp's child survived the timeout")


if __name__ == "__main__":
    unittest.main()
