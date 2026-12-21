"""PID 1 reaps every orphan without stealing a tracked child's exit status (OPS-10)."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from music_scout import scheduler
from music_scout.clients.ytmusic import account as ytmusic_account
from music_scout.clients.ytmusic import errors as ytmusic_errors
from music_scout.clients.ytmusic import ytdlp
from music_scout.infra import proc_registry
from music_scout.services.jobs.manager import Jobs
from tests.scheduler_harness import make_cfg


class Pid1Reaper(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = make_cfg(Path(self.tmp.name))
        self.cfg.state_dir.mkdir(parents=True)

    def _tracked_fake_child(self) -> tuple[mock.MagicMock, threading.Event, str]:
        """A local job whose (fake) child is 4242; its owner blocks in wait()."""
        release = threading.Event()
        self.addCleanup(release.set)
        fake = mock.MagicMock(pid=4242, returncode=None)
        fake.poll.return_value = None

        def wait(timeout=None):
            if timeout is None:
                release.wait(5)
            return 0
        fake.wait.side_effect = wait
        with mock.patch("subprocess.Popen", return_value=fake):
            res = Jobs(self.cfg).start_local(kind="music_scout", title="t", argv=["x"])
        self.assertTrue(res["ok"], res)
        return fake, release, res["job"]["id"]

    def test_reaper_continues_past_a_tracked_child(self) -> None:
        """OPS-10: a tracked exited child must not stop reaping of the orphans behind it."""
        _fake, release, job_id = self._tracked_fake_child()
        peeks = [SimpleNamespace(si_pid=4242), SimpleNamespace(si_pid=9999), None]
        with mock.patch("os.waitid", create=True, side_effect=peeks), \
             mock.patch("os.waitpid", return_value=(9999, 0)) as waitpid:
            scheduler._reap_zombies()
        waitpid.assert_called_once_with(9999, os.WNOHANG)
        release.set()
        deadline = time.monotonic() + 5
        while Jobs(self.cfg).get(job_id)["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.02)

    def test_reaper_is_a_noop_without_waitid(self) -> None:
        """OPS-10: platforms without os.waitid (macOS) must not crash the supervisor."""
        saved = getattr(os, "waitid", None)
        if saved is not None:
            del os.waitid
            self.addCleanup(setattr, os, "waitid", saved)
        with mock.patch("os.waitpid") as waitpid:
            try:
                scheduler._reap_zombies()
            except AttributeError as exc:
                self.fail(f"OPS-10: reaper crashed without os.waitid: {exc}")
        waitpid.assert_not_called()

    def test_yt_probe_child_is_tracked_from_spawn(self) -> None:
        """OPS-10: a child spawned inside PID 1 is registered before the reaper can see it."""
        locked_at_spawn: list[bool] = []
        real_popen = subprocess.Popen

        def spy(*args, **kwargs):
            locked_at_spawn.append(proc_registry._lock.locked())
            return real_popen(*args, **kwargs)

        with mock.patch.object(ytdlp, "ytdlp_available", return_value=True), \
             mock.patch.object(ytdlp, "_base_ytdlp_cmd",
                               return_value=[sys.executable, "-c", "print('{}')", "--"]), \
             mock.patch("subprocess.Popen", side_effect=spy):
            ytmusic_account.probe_account(self.cfg)
        self.assertEqual(locked_at_spawn, [True], "OPS-10: probe child spawned untracked")

    @unittest.skipUnless(sys.platform.startswith("linux") and hasattr(os, "waitid"),
                         "the reaper peeks with os.waitid, which Linux has")
    def test_a_live_reaper_never_takes_the_probes_exit_status(self) -> None:
        """OPS-10, D-5: PID 1's reaper sweeps without pause while the yt-dlp
        probe runs and exits, and the probe still reads yt-dlp's own exit
        status. A stolen status reads as 0 (Popen's answer to ECHILD), and the
        probe then fails on empty JSON instead of reporting yt-dlp's error."""
        stop = threading.Event()

        def sweep() -> None:
            while not stop.is_set():
                scheduler._reap_zombies()
                time.sleep(0.0005)

        reaper = threading.Thread(target=sweep, daemon=True)
        reaper.start()
        self.addCleanup(reaper.join)
        self.addCleanup(stop.set)
        fails = ["sh", "-c", "echo 'ERROR: no such video' >&2; exit 3", "yt-dlp"]
        with mock.patch.object(ytdlp, "ytdlp_available", return_value=True), \
             mock.patch.object(ytdlp, "_base_ytdlp_cmd", return_value=fails):
            for attempt in range(200):
                try:
                    res = ytmusic_account.probe_account(self.cfg)
                except ytmusic_errors.YtMusicError as exc:
                    self.fail(f"OPS-10: attempt {attempt}: the reaper took yt-dlp's exit status: {exc}")
                self.assertEqual(res["error"], "ERROR: no such video", f"attempt {attempt}")


if __name__ == "__main__":
    unittest.main()
