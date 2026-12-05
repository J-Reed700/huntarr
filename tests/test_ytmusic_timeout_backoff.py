"""ACQ-1: a yt-dlp failure or timeout never crashes the hunt. It records
backoff, honours the pass deadline, kills yt-dlp's whole process group and
leaves no staging folders behind."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from huntarr import hunting, ytmusic
from huntarr.config import HuntarrConfig
from huntarr.state import HuntarrState
from tests.fake_ytdlp import WRITE_ONE_TRACK, install_fake_ytdlp

PLAYLIST_ID = "OLAK5uy_timeout01"

# Starts a grandchild (as yt-dlp does with ffmpeg/node), records both pids,
# then hangs.
HANG_WITH_GRANDCHILD = """
import os, pathlib, subprocess, sys, time
_child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
pathlib.Path(os.environ["FAKE_YTDLP_PIDS"]).write_text(f"{os.getpid()} {_child.pid}")
time.sleep(60)
"""


def _candidate() -> ytmusic.YtAlbumCandidate:
    return ytmusic.YtAlbumCandidate(
        browse_id="MPREb_t",
        playlist_id=PLAYLIST_ID,
        title="Album",
        artist="Artist",
        year=2024,
        track_count=2,
        kind="album",
        url=f"https://music.youtube.com/playlist?list={PLAYLIST_ID}",
        score=95.0,
    )


def _is_zombie(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] == "Z"


def _gone(pid: int, within: float = 3.0) -> bool:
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


def _read_pids(path: Path, within: float = 10.0) -> tuple[int, int]:
    end = time.monotonic() + within
    while time.monotonic() < end:
        try:
            ytdlp_pid, child_pid = (int(p) for p in path.read_text().split())
            return ytdlp_pid, child_pid
        except (OSError, ValueError):
            time.sleep(0.02)
    raise AssertionError("fake yt-dlp never started")


def _kill_quietly(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


class YtMusicTimeoutBackoffTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.drop = self.tmp / "incoming"
        self.drop.mkdir()
        self.bin = self.tmp / "bin"
        self.env = {
            "HUNTARR_STATE_DIR": str(self.tmp),
            "HUNTARR_YTMUSIC_FALLBACK": "1",
            "HUNTARR_YTMUSIC_AFTER_MISSES": "1",
            "HUNTARR_YTMUSIC_MAX_PER_PASS": "2",
            "HUNTARR_YTMUSIC_DROP_DIR": str(self.drop),
            "HUNTARR_YTMUSIC_SLEEP_SECONDS": "0",
        }
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.cfg = HuntarrConfig.from_env()
        self.st = HuntarrState(self.cfg.state_db)
        self.pids: list[int] = []

    def tearDown(self) -> None:
        for pid in self.pids:
            _kill_quietly(pid)
        self.st.close()
        self._td.cleanup()

    def _want(self, key: str) -> int:
        self.st.upsert_want(key, "Artist", "Album", 2024, 2, "saved_albums")
        want = self.st.want_by_key(key)
        assert want is not None
        return want.id

    def _hunt(self, deadline: float) -> dict[str, int]:
        slskd = mock.MagicMock()
        slskd.search.return_value = []
        with mock.patch.object(ytmusic, "search_albums", return_value=[_candidate()]):
            return hunting.hunt(self.cfg, self.st, slskd, None, True, 2, deadline)

    def _assert_backed_off_once(self, want_id: int) -> None:
        want = self.st.get_want(want_id)
        assert want is not None
        self.assertEqual(want.search_misses, 1)
        self.assertGreater(want.next_attempt_ts, time.time())

    def test_unrunnable_ytdlp_is_a_ytmusic_miss_not_a_hunt_crash(self) -> None:
        """ACQ-1: an OSError starting yt-dlp is a YtMusicError: every want
        records backoff, the hunt carries on, and the playlist is not
        blamed for a broken yt-dlp install."""
        path_env = install_fake_ytdlp(self.bin, "", interpreter="/nonexistent/interpreter")
        first, second = self._want("sp:1"), self._want("sp:2")
        with mock.patch.dict(os.environ, path_env):
            try:
                stats = self._hunt(time.time() + 600)
            except Exception as exc:  # noqa: BLE001
                self.fail(f"ACQ-1: hunt crashed on a yt-dlp exec failure: {exc!r}")
        self.assertEqual(stats["no_candidate"], 2)
        for want_id in (first, second):
            self._assert_backed_off_once(want_id)
            self.assertEqual(self.st.tried_candidates(want_id), set())
        self.assertEqual(list(self.drop.glob(".huntarr_yt_*")), [])

    def test_local_error_after_download_fails_the_candidate_not_the_hunt(self) -> None:
        """ACQ-1: an OSError once yt-dlp has run (here the staging folder
        vanishes under it) is a failed candidate: the hunt carries on, and
        the album is not downloaded again on every pass."""
        body = (
            "import pathlib, shutil, sys\n"
            "_args = sys.argv[1:]\n"
            "shutil.rmtree(pathlib.Path(_args[_args.index('-o') + 1]).parent)\n"
        )
        first, second = self._want("sp:1"), self._want("sp:2")
        with mock.patch.dict(os.environ, install_fake_ytdlp(self.bin, body)):
            try:
                stats = self._hunt(time.time() + 600)
            except OSError as exc:
                self.fail(f"ACQ-1: hunt crashed on a local filesystem error: {exc!r}")
        self.assertEqual(stats["no_candidate"], 2)
        for want_id in (first, second):
            self._assert_backed_off_once(want_id)
            self.assertEqual(self.st.tried_candidates(want_id), {("ytmusic", PLAYLIST_ID)})

    def test_long_non_ascii_names_fit_the_filename_limit(self) -> None:
        """ACQ-1: folder names are cut by bytes, so a long Cyrillic artist and
        album stay under NAME_MAX (255 bytes on Linux) instead of failing
        with ENAMETOOLONG on every pass."""
        cand = ytmusic.YtAlbumCandidate(
            browse_id="MPREb_t",
            playlist_id=PLAYLIST_ID,
            title="Ю" * 120,
            artist="Ж" * 120,
            year=2024,
            track_count=1,
            kind="album",
            url=f"https://music.youtube.com/playlist?list={PLAYLIST_ID}",
            score=95.0,
        )
        with mock.patch.dict(os.environ, install_fake_ytdlp(self.bin, WRITE_ONE_TRACK)):
            res = ytmusic.download_album(self.cfg, cand)
        self.assertLessEqual(len(Path(res.dir_path).name.encode()), 255, "ACQ-1: folder name exceeds NAME_MAX")

    def test_no_download_starts_when_the_pass_deadline_leaves_no_budget(self) -> None:
        """ACQ-1: yt-dlp never starts once the pass deadline (minus its margin)
        has no room left; the want backs off without blacklisting the playlist."""
        started = self.tmp / "started"
        body = f"import pathlib\npathlib.Path({str(started)!r}).write_text('x')\nraise SystemExit(1)\n"
        want_id = self._want("sp:1")
        with mock.patch.dict(os.environ, install_fake_ytdlp(self.bin, body)):
            self._hunt(time.time() + 5)
        self.assertFalse(
            started.exists(),
            "ACQ-1: yt-dlp was started although the pass deadline leaves no time to finish",
        )
        self.assertEqual(self.st.tried_candidates(want_id), set())
        self._assert_backed_off_once(want_id)
        self.assertEqual(list(self.drop.glob(".huntarr_yt_*")), [])

    def test_deadline_capped_timeout_kills_the_whole_process_group(self) -> None:
        """ACQ-1: the timeout is capped at deadline - margin. On expiry yt-dlp's
        whole process group dies, staging is removed, and the want backs off
        without blacklisting the playlist.

        Reads the new ``ytmusic._DEADLINE_MARGIN_S``: the base commit has no
        deadline-aware timeout (its minimum is 180 s), so it cannot express a
        short timeout at all."""
        pids_file = self.tmp / "pids"
        want_id = self._want("sp:1")
        env = {**install_fake_ytdlp(self.bin, HANG_WITH_GRANDCHILD), "FAKE_YTDLP_PIDS": str(pids_file)}
        with mock.patch.dict(os.environ, env):
            started = time.monotonic()
            self._hunt(time.time() + ytmusic._DEADLINE_MARGIN_S + 3.0)
            elapsed = time.monotonic() - started
        ytdlp_pid, grandchild_pid = _read_pids(pids_file)
        self.pids += [ytdlp_pid, grandchild_pid]
        self.assertLess(elapsed, 10.0, "ACQ-1: yt-dlp outlived the pass deadline")
        self.assertTrue(_gone(ytdlp_pid), "ACQ-1: yt-dlp survived its timeout")
        self.assertTrue(_gone(grandchild_pid), "ACQ-1: yt-dlp's child survived the timeout")
        self.assertEqual(list(self.drop.glob(".huntarr_yt_*")), [])
        self.assertEqual(self.st.tried_candidates(want_id), set())
        self._assert_backed_off_once(want_id)

    def test_stale_staging_folders_are_swept_before_a_download(self) -> None:
        """ACQ-1: staging folders orphaned by a killed run are swept once past
        the janitor threshold; a recent (possibly live) one is kept."""
        stale = self.drop / ".huntarr_yt_deadbeef0000"
        stale.mkdir()
        (stale / "01 - Half.m4a").write_bytes(b"partial")
        old = time.time() - 6 * 3600
        os.utime(stale, (old, old))
        live = self.drop / ".huntarr_yt_feedface0000"
        live.mkdir()
        with mock.patch.dict(os.environ, install_fake_ytdlp(self.bin, WRITE_ONE_TRACK)):
            res = ytmusic.download_album(self.cfg, _candidate())
        self.assertFalse(stale.exists(), "ACQ-1: orphaned staging folder was never swept")
        self.assertTrue(live.is_dir())
        self.assertTrue(Path(res.dir_path).is_dir())

    def _start_grab_job(self) -> tuple[subprocess.Popen[bytes], int, int]:
        """Start a yt-grab job in its own process group, as ``jobs`` does; return
        it once yt-dlp and yt-dlp's child are running."""
        pids_file = self.tmp / "pids"
        script = textwrap.dedent(
            f"""
            from huntarr import ytmusic
            from huntarr.config import HuntarrConfig
            ytmusic.download_album(HuntarrConfig.from_env(), ytmusic.YtAlbumCandidate(
                browse_id="MPREb_t", playlist_id={PLAYLIST_ID!r}, title="Album", artist="Artist",
                year=2024, track_count=2, kind="album",
                url="https://music.youtube.com/playlist?list={PLAYLIST_ID}", score=95.0))
            """
        )
        env = {
            **self.env,
            **install_fake_ytdlp(self.bin, HANG_WITH_GRANDCHILD),
            "FAKE_YTDLP_PIDS": str(pids_file),
        }
        job = subprocess.Popen(
            [sys.executable, "-c", script], cwd=os.getcwd(), env=env, start_new_session=True
        )
        self.pids.append(job.pid)
        self.addCleanup(job.wait)
        ytdlp_pid, grandchild_pid = _read_pids(pids_file)
        self.pids += [ytdlp_pid, grandchild_pid]
        return job, ytdlp_pid, grandchild_pid

    def test_job_cancel_sigterm_kills_ytdlp_and_removes_staging(self) -> None:
        """ACQ-1: cancelling a yt-grab job (SIGTERM to the job's process group)
        takes yt-dlp's own process group down and leaves no staging folder."""
        job, ytdlp_pid, grandchild_pid = self._start_grab_job()
        os.killpg(job.pid, signal.SIGTERM)
        job.wait(timeout=10)
        self.assertTrue(_gone(ytdlp_pid), "ACQ-1: yt-dlp outlived the cancelled job")
        self.assertTrue(_gone(grandchild_pid), "ACQ-1: yt-dlp's child outlived the cancelled job")
        self.assertEqual(
            list(self.drop.glob(".huntarr_yt_*")),
            [],
            "ACQ-1: a cancelled job leaked its staging folder",
        )

    @unittest.skipUnless(sys.platform.startswith("linux"), "parent-death signals are Linux-only")
    def test_force_cancel_sigkill_still_kills_ytdlp(self) -> None:
        """ACQ-1: a force cancel SIGKILLs only the job's process group, which
        yt-dlp's own session is outside of; yt-dlp must still die with the job."""
        job, ytdlp_pid, _grandchild_pid = self._start_grab_job()
        os.killpg(job.pid, signal.SIGKILL)
        job.wait(timeout=10)
        self.assertTrue(_gone(ytdlp_pid), "ACQ-1: yt-dlp outlived the force-cancelled job")


if __name__ == "__main__":
    unittest.main()
