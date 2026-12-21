"""DATA-9: yt-dlp rewrites its ``--cookies`` jar on exit. Every run must use a
private 0600 copy that is deleted afterwards (or swept by a later run if its
process is killed), so the user's canonical cookie file is never rewritten,
and a cookie save during a download is never lost.

The fake yt-dlp drives the real ``yt_dlp`` library's cookie jar (local file
I/O only), so the write-back is the genuine one."""
from __future__ import annotations

import contextlib
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients.ytmusic import (
    account as ytmusic_account,
)
from music_scout.clients.ytmusic import (
    cookies as ytmusic_cookies,
)
from music_scout.clients.ytmusic import (
    download as ytmusic_download,
)
from music_scout.clients.ytmusic import (
    search as ytmusic_search,
)
from music_scout.clients.ytmusic import (
    ytdlp,
)
from music_scout.core.config import MusicScoutConfig
from tests.fake_ytdlp import WRITE_ONE_TRACK, install_fake_ytdlp

OLD_JAR = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2000000000\tSAPISID\told-sapisid\n"
NEW_HEADER = "Cookie: SAPISID=new-sapisid; LOGIN_INFO=new-login"

# Loads the jar the way any yt-dlp extraction does, optionally waits for the
# test, then lets YoutubeDL.close() write the jar back.
REAL_JAR_ROUNDTRIP = """
import json, os, pathlib, stat, sys, time
import yt_dlp
_args = sys.argv[1:]
_jar = _args[_args.index("--cookies") + 1]
_ydl = yt_dlp.YoutubeDL({"cookiefile": _jar, "quiet": True})
_ydl.cookiejar
pathlib.Path(os.environ["FAKE_YTDLP_RECORD"]).write_text(json.dumps(
    {"jar": _jar, "mode": stat.S_IMODE(os.stat(_jar).st_mode)}))
_go = os.environ.get("FAKE_YTDLP_GO")
if _go:
    _end = time.monotonic() + 10
    while not pathlib.Path(_go).exists() and time.monotonic() < _end:
        time.sleep(0.01)
_ydl.close()
if "--dump-single-json" in _args:
    print(json.dumps({"formats": []}))
    raise SystemExit(0)
""" + WRITE_ONE_TRACK

# Records its cookie jar and pid, then hangs like a long download.
HANG_HOLDING_JAR = """
import json, os, pathlib, sys, time
_args = sys.argv[1:]
pathlib.Path(os.environ["FAKE_YTDLP_RECORD"]).write_text(json.dumps(
    {"jar": _args[_args.index("--cookies") + 1], "pid": os.getpid()}))
time.sleep(60)
"""


def _age(copy: Path) -> None:
    """Make a cookie copy and its folder look hours old."""
    old = time.time() - 6 * 3600
    for path in (copy, copy.parent):
        os.utime(path, (old, old))


def _candidate() -> ytmusic_search.YtAlbumCandidate:
    return ytmusic_search.YtAlbumCandidate(
        browse_id="MPREb_c",
        playlist_id="OLAK5uy_cookie01",
        title="Album",
        credits=("Artist",),
        year=2024,
        track_count=1,
        kind="album",
        url="https://music.youtube.com/playlist?list=OLAK5uy_cookie01",
        score=95.0,
    )


class YtDlpCookieJarIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.drop = self.tmp / "incoming"
        self.drop.mkdir()
        self.record = self.tmp / "record.json"
        self.base_env = {
            "MUSIC_SCOUT_STATE_DIR": str(self.tmp),
            "MUSIC_SCOUT_YTMUSIC_DROP_DIR": str(self.drop),
            "MUSIC_SCOUT_YTMUSIC_SLEEP_SECONDS": "0",
        }
        with mock.patch.dict(os.environ, self.base_env, clear=True):
            self.cfg = MusicScoutConfig.from_env()
        self.jar = self.cfg.ytmusic_cookies_file
        assert self.jar is not None
        ytmusic_cookies.save_cookies(self.jar, OLD_JAR)
        self.env = {
            **install_fake_ytdlp(self.tmp / "bin", REAL_JAR_ROUNDTRIP),
            "FAKE_YTDLP_RECORD": str(self.record),
        }

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_run_leaves_canonical_cookie_file_untouched(self) -> None:
        """DATA-9: a download never rewrites the canonical jar's bytes or mode."""
        before = (self.jar.read_bytes(), stat.S_IMODE(self.jar.stat().st_mode))
        with mock.patch.dict(os.environ, self.env):
            ytmusic_download.download_album(self.cfg, _candidate())
        after = (self.jar.read_bytes(), stat.S_IMODE(self.jar.stat().st_mode))
        self.assertEqual(after, before, "DATA-9: yt-dlp rewrote the canonical cookie file")

    def test_each_run_uses_a_private_0600_copy_that_is_deleted(self) -> None:
        """DATA-9: yt-dlp gets a 0600 temp copy, removed once the run ends."""
        with mock.patch.dict(os.environ, self.env):
            ytmusic_account.probe_account(self.cfg)
        seen = json.loads(self.record.read_text())
        self.assertNotEqual(Path(seen["jar"]), self.jar, "DATA-9: yt-dlp got the canonical jar")
        self.assertEqual(seen["mode"], 0o600)
        self.assertFalse(Path(seen["jar"]).exists(), "DATA-9: the temp cookie copy was left behind")

    def _await_record(self, within: float = 10.0) -> dict:
        end = time.monotonic() + within
        while time.monotonic() < end:
            try:
                return json.loads(self.record.read_text())
            except (OSError, ValueError):
                time.sleep(0.02)
        raise AssertionError("fake yt-dlp never started")

    def test_cookie_copies_stay_out_of_the_shared_temp_dir(self) -> None:
        """DATA-9: the copy lives beside the canonical jar, so a leftover
        never sits in the world-shared temp dir."""
        with mock.patch.dict(os.environ, self.env):
            ytmusic_account.probe_account(self.cfg)
        jar = Path(json.loads(self.record.read_text())["jar"]).resolve()
        self.assertIn(self.cfg.state_dir.resolve(), jar.parents, "DATA-9: cookie copy left the state dir")

    def _orphan_a_cookie_copy(self) -> Path:
        """SIGKILL a probe job mid-run and return the cookie copy it left behind."""
        script = (
            "from music_scout.clients.ytmusic import account as ytmusic_account\n"
            "from music_scout.core.config import MusicScoutConfig\n"
            "ytmusic_account.probe_account(MusicScoutConfig.from_env())\n"
        )
        env = {
            **self.base_env,
            **install_fake_ytdlp(self.tmp / "hang-bin", HANG_HOLDING_JAR),
            "FAKE_YTDLP_RECORD": str(self.record),
        }
        job = subprocess.Popen(
            [sys.executable, "-c", script], cwd=os.getcwd(), env=env, start_new_session=True
        )
        seen: dict = {}
        try:
            seen = self._await_record()
            os.killpg(job.pid, signal.SIGKILL)
            job.wait(timeout=10)
        finally:
            if job.poll() is None:
                os.killpg(job.pid, signal.SIGKILL)
                job.wait()
            if seen:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(seen["pid"], signal.SIGKILL)
        orphan = Path(seen["jar"])
        self.assertTrue(orphan.exists(), "a SIGKILLed run cannot have removed its own copy")
        return orphan

    def test_disconnect_removes_cookie_copies_left_by_killed_runs(self) -> None:
        """DATA-9: disconnecting YouTube Music deletes every cookie copy, so
        credentials never outlive the disconnect on the state volume."""
        orphan = self._orphan_a_cookie_copy()
        ytmusic_cookies.delete_cookies(self.jar)
        self.assertFalse(orphan.exists(), "DATA-9: a cookie copy outlived the disconnect")

    def test_cookie_copy_orphaned_by_a_killed_run_is_swept(self) -> None:
        """DATA-9: a run SIGKILLed mid-download cannot delete its cookie copy;
        a later run sweeps it once it is older than any run can last."""
        orphan = self._orphan_a_cookie_copy()
        _age(orphan)
        with mock.patch.dict(os.environ, self.env):
            ytmusic_account.probe_account(self.cfg)
        self.assertFalse(orphan.exists(), "DATA-9: a cookie copy orphaned by a killed run was never swept")

    def test_orphaned_copy_is_swept_even_without_a_canonical_jar(self) -> None:
        """Review D-17: removing the canonical jar by hand does not strand a
        killed run's copy; the next run sweeps it anyway."""
        orphan = self._orphan_a_cookie_copy()
        _age(orphan)
        self.jar.unlink()
        with mock.patch.dict(os.environ, self.env):
            ytmusic_account.probe_account(self.cfg)
        self.assertFalse(orphan.exists(), "D-17: an orphaned cookie copy outlived the canonical jar")

    def test_cookie_copy_folder_is_private(self) -> None:
        """Review D-17: the folder holding the copies is 0700."""
        with mock.patch.dict(os.environ, self.env):
            ytmusic_account.probe_account(self.cfg)
        copies = ytmusic_cookies.cookie_copy_dir(self.jar)
        self.assertEqual(stat.S_IMODE(copies.stat().st_mode), 0o700, "D-17: cookie copy folder is not 0700")

    def test_live_cookie_copy_survives_a_sweep_after_a_clock_jump(self) -> None:
        """Review D-10: a run's cookie copy that merely looks old (a wall-clock
        jump) is still in use, so another run's sweep keeps it."""
        with ytdlp._private_cookie_jar(self.jar) as live:
            assert live is not None
            _age(live)
            with mock.patch.dict(os.environ, self.env):
                ytmusic_account.probe_account(self.cfg)
            self.assertTrue(live.exists(), "D-10: a sweep deleted a live run's cookie copy")
        self.assertFalse(live.exists())

    def test_cookies_saved_during_a_download_survive_it(self) -> None:
        """DATA-9: a cookie save racing a download is not clobbered when yt-dlp exits."""
        go = self.tmp / "go"
        errors: list[BaseException] = []

        def run() -> None:
            try:
                ytmusic_download.download_album(self.cfg, _candidate())
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        with mock.patch.dict(os.environ, {**self.env, "FAKE_YTDLP_GO": str(go)}):
            worker = threading.Thread(target=run)
            worker.start()
            end = time.monotonic() + 10
            while not self.record.exists() and time.monotonic() < end:
                time.sleep(0.01)
            ytmusic_cookies.save_cookies(self.jar, NEW_HEADER)
            go.write_text("go")
            worker.join(timeout=20)
        self.assertEqual(errors, [])
        jar_text = self.jar.read_text()
        self.assertIn("new-sapisid", jar_text, "DATA-9: yt-dlp's exit clobbered freshly saved cookies")
        self.assertNotIn("old-sapisid", jar_text)


if __name__ == "__main__":
    unittest.main()
