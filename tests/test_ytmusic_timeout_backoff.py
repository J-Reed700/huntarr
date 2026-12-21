"""ACQ-1: a yt-dlp failure or timeout never crashes the hunt. It records
backoff, honours the pass deadline, kills yt-dlp's whole process group and
leaves no staging folders behind."""
from __future__ import annotations

import contextlib
import dataclasses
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

from music_scout.clients.ytmusic import (
    download as ytmusic_download,
)
from music_scout.clients.ytmusic import (
    errors as ytmusic_errors,
)
from music_scout.clients.ytmusic import (
    search as ytmusic_search,
)
from music_scout.core.config import MusicScoutConfig
from music_scout.data.state import MusicScoutState
from music_scout.services import hunting
from tests.fake_ytdlp import WRITE_ONE_TRACK, install_fake_ytdlp
from tests.support.processes import gone

PLAYLIST_ID = "OLAK5uy_timeout01"
ROOT = Path(__file__).resolve().parent.parent

# Starts a grandchild (as yt-dlp does with ffmpeg/node), records both pids,
# then hangs.
HANG_WITH_GRANDCHILD = """
import os, pathlib, subprocess, sys, time
_child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
pathlib.Path(os.environ["FAKE_YTDLP_PIDS"]).write_text(f"{os.getpid()} {_child.pid}")
time.sleep(60)
"""

# Makes its own staging folder look hours old (as a wall-clock jump or NAS
# mtime skew would), has another Music Scout process sweep the drop folder, then
# finishes the download into it.
SWEEP_OWN_STAGING = f"""
import os, pathlib, sys, time
sys.path.insert(0, {str(ROOT)!r})
from music_scout.clients.ytmusic import download as ytmusic_download, ytdlp
_args = sys.argv[1:]
_staging = pathlib.Path(_args[_args.index("-o") + 1]).parent
_old = time.time() - 6 * 3600
os.utime(_staging, (_old, _old))
ytdlp.sweep_orphans(_staging.parent, ytmusic_download._STAGING_PREFIX + "*")
""" + WRITE_ONE_TRACK


def _candidate() -> ytmusic_search.YtAlbumCandidate:
    return ytmusic_search.YtAlbumCandidate(
        browse_id="MPREb_t",
        playlist_id=PLAYLIST_ID,
        title="Album",
        credits=("Artist",),
        year=2024,
        track_count=1,
        kind="album",
        url=f"https://music.youtube.com/playlist?list={PLAYLIST_ID}",
        score=95.0,
    )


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
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGKILL)


class YtMusicTimeoutBackoffTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.drop = self.tmp / "incoming"
        self.drop.mkdir()
        self.bin = self.tmp / "bin"
        self.env = {
            "MUSIC_SCOUT_STATE_DIR": str(self.tmp),
            "MUSIC_SCOUT_YTMUSIC_FALLBACK": "1",
            "MUSIC_SCOUT_YTMUSIC_AFTER_MISSES": "1",
            "MUSIC_SCOUT_YTMUSIC_MAX_PER_PASS": "2",
            "MUSIC_SCOUT_YTMUSIC_DROP_DIR": str(self.drop),
            "MUSIC_SCOUT_YTMUSIC_SLEEP_SECONDS": "0",
        }
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.cfg = MusicScoutConfig.from_env()
        self.st = MusicScoutState(self.cfg.state_db)
        self.pids: list[int] = []

    def tearDown(self) -> None:
        for pid in self.pids:
            _kill_quietly(pid)
        self.st.close()
        self._td.cleanup()

    def _want(self, key: str) -> int:
        # One album per key: the same artist and title under a second key
        # would join the first want (ACQ-3).
        self.st.wants.upsert_want(key, "Artist", f"Album {key}", 2024, 2, "saved_albums", cfg=self.cfg)
        want = self.st.wants.want_by_key(key)
        assert want is not None
        return want.id

    def _hunt(self, deadline: float) -> dict[str, int]:
        slskd = mock.MagicMock()
        slskd.search.return_value = []
        with mock.patch.object(ytmusic_search, "search_albums", return_value=[_candidate()]):
            return hunting.hunt(self.cfg, self.st, slskd, None, True, 2, deadline)

    def _assert_backed_off_once(self, want_id: int) -> None:
        want = self.st.wants.get_want(want_id)
        assert want is not None
        self.assertEqual(want.search_misses, 1)
        self.assertGreater(want.next_attempt_ts, time.time())

    def _assert_backed_off_untried(self, want_id: int) -> None:
        """A deferred download backs the want off without counting a miss:
        YouTube Music has not tried it yet."""
        want = self.st.wants.get_want(want_id)
        assert want is not None
        self.assertEqual(want.search_misses, 0)
        self.assertGreater(want.next_attempt_ts, time.time())

    def test_spent_per_pass_cap_does_not_count_a_miss(self) -> None:
        """A want due for YouTube Music after the pass's cap is spent was never
        tried by it, so the empty search must not move it toward exhausted."""
        self.cfg = dataclasses.replace(self.cfg, ytmusic_max_per_pass=1)
        first, second = self._want("sp:1"), self._want("sp:2")
        with mock.patch.dict(os.environ, install_fake_ytdlp(self.bin, WRITE_ONE_TRACK)):
            stats = self._hunt(time.time() + 600)
        self.assertEqual(stats["ytmusic"], 1)
        grabbed, capped = sorted((first, second), key=lambda i: self.st.wants.get_want(i).status != "grabbed")
        self.assertEqual(self.st.wants.get_want(grabbed).status, "grabbed")
        self._assert_backed_off_untried(capped)

    def test_unrunnable_ytdlp_is_a_ytmusic_miss_not_a_hunt_crash(self) -> None:
        """ACQ-1: yt-dlp that cannot be executed never crashes the hunt: every
        want records backoff, the hunt carries on, and the playlist is not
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
            self.assertEqual(self.st.grabs.tried_candidates(want_id), set())
        self.assertEqual(list(self.drop.glob(".music_scout_yt_*")), [])

    def test_unrunnable_ytdlp_warns_once_and_skips_the_tier_for_the_pass(self) -> None:
        """Review D-7: yt-dlp that cannot be executed is a misconfiguration,
        not a miss to retry quietly: one WARNING, and no further YouTube
        Music attempt for the rest of the pass."""
        path_env = install_fake_ytdlp(self.bin, "", interpreter="/nonexistent/interpreter")
        self._want("sp:1")
        self._want("sp:2")
        slskd = mock.MagicMock()
        slskd.search.return_value = []
        with (
            mock.patch.dict(os.environ, path_env),
            mock.patch.object(ytmusic_search, "search_albums", return_value=[_candidate()]) as search,
            self.assertLogs("music_scout", "INFO") as logs,
        ):
            hunting.hunt(self.cfg, self.st, slskd, None, True, 2, time.time() + 600)
        self.assertEqual(search.call_count, 1, "D-7: the YouTube Music tier ran again after yt-dlp could not start")
        unrunnable = [r.levelname for r in logs.records if "could not run yt-dlp" in r.getMessage()]
        self.assertEqual(unrunnable, ["WARNING"], logs.output)

    def test_environment_errors_are_unavailable_not_a_failed_candidate(self) -> None:
        """Review D-7: no yt-dlp on PATH, or no drop folder, says nothing
        about the candidate: YtMusicUnavailable, never a plain YtMusicError."""
        empty_bin = self.tmp / "empty-bin"
        empty_bin.mkdir()
        with (
            mock.patch.dict(os.environ, {"PATH": str(empty_bin)}),
            self.assertRaises(ytmusic_errors.YtMusicUnavailable, msg="D-7: missing yt-dlp"),
        ):
            ytmusic_download.download_album(self.cfg, _candidate())
        self.drop.rmdir()
        try:
            with (
                mock.patch.dict(os.environ, install_fake_ytdlp(self.bin, WRITE_ONE_TRACK)),
                self.assertRaises(ytmusic_errors.YtMusicUnavailable, msg="D-7: missing drop folder"),
            ):
                ytmusic_download.download_album(self.cfg, _candidate())
        finally:
            self.drop.mkdir()

    @unittest.skipIf(os.geteuid() == 0, "root can write to a read-only folder")
    def test_read_only_drop_folder_does_not_blame_the_playlist(self) -> None:
        """Review D-7: an unwritable drop folder backs the want off without
        marking the playlist tried."""
        want_id = self._want("sp:1")
        self.drop.chmod(0o555)
        try:
            with mock.patch.dict(os.environ, install_fake_ytdlp(self.bin, WRITE_ONE_TRACK)):
                self._hunt(time.time() + 600)
        finally:
            self.drop.chmod(0o755)
        self.assertEqual(self.st.grabs.tried_candidates(want_id), set())
        self._assert_backed_off_once(want_id)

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
            self.assertEqual(self.st.grabs.tried_candidates(want_id), {("ytmusic", PLAYLIST_ID)})

    def test_long_non_ascii_names_fit_the_filename_limit(self) -> None:
        """ACQ-1: folder names are cut by bytes, so a long Cyrillic artist and
        album stay under NAME_MAX (255 bytes on Linux) instead of failing
        with ENAMETOOLONG on every pass."""
        cand = ytmusic_search.YtAlbumCandidate(
            browse_id="MPREb_t",
            playlist_id=PLAYLIST_ID,
            title="Ю" * 120,
            credits=("Ж" * 120,),
            year=2024,
            track_count=1,
            kind="album",
            url=f"https://music.youtube.com/playlist?list={PLAYLIST_ID}",
            score=95.0,
        )
        with mock.patch.dict(os.environ, install_fake_ytdlp(self.bin, WRITE_ONE_TRACK)):
            res = ytmusic_download.download_album(self.cfg, cand)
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
        self.assertEqual(self.st.grabs.tried_candidates(want_id), set())
        self._assert_backed_off_untried(want_id)
        self.assertEqual(list(self.drop.glob(".music_scout_yt_*")), [])

    def test_deadline_capped_timeout_kills_the_whole_process_group(self) -> None:
        """ACQ-1: the timeout is capped at deadline - margin. On expiry yt-dlp's
        whole process group dies, staging is removed, and the want backs off
        without blacklisting the playlist.

        Reads the new ``ytmusic_download._DEADLINE_MARGIN_S``: the base commit has no
        deadline-aware timeout (its minimum is 180 s), so it cannot express a
        short timeout at all."""
        pids_file = self.tmp / "pids"
        want_id = self._want("sp:1")
        env = {**install_fake_ytdlp(self.bin, HANG_WITH_GRANDCHILD), "FAKE_YTDLP_PIDS": str(pids_file)}
        with mock.patch.dict(os.environ, env), mock.patch.object(ytmusic_download, "_DEADLINE_MARGIN_S", 0.0):
            started = time.monotonic()
            self._hunt(time.time() + 3.0)
            elapsed = time.monotonic() - started
        ytdlp_pid, grandchild_pid = _read_pids(pids_file)
        self.pids += [ytdlp_pid, grandchild_pid]
        self.assertLess(elapsed, 10.0, "ACQ-1: yt-dlp outlived the pass deadline")
        self.assertTrue(gone(ytdlp_pid), "ACQ-1: yt-dlp survived its timeout")
        self.assertTrue(gone(grandchild_pid), "ACQ-1: yt-dlp's child survived the timeout")
        self.assertEqual(list(self.drop.glob(".music_scout_yt_*")), [])
        self.assertEqual(self.st.grabs.tried_candidates(want_id), set())
        self._assert_backed_off_untried(want_id)

    def test_timeout_with_a_distant_deadline_fails_the_candidate(self) -> None:
        """Review D-8: yt-dlp outliving its own time limit, with the pass
        deadline far off, is a failed candidate (tried, WARNING "timed out"),
        not a deferral that retries the same stuck playlist every pass."""
        pids_file = self.tmp / "pids"
        want_id = self._want("sp:1")
        env = {**install_fake_ytdlp(self.bin, HANG_WITH_GRANDCHILD), "FAKE_YTDLP_PIDS": str(pids_file)}
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(ytmusic_download, "_download_timeout_s", return_value=1.0),
            self.assertLogs("music_scout", "WARNING") as logs,
        ):
            self._hunt(time.time() + 600)
        self.pids += list(_read_pids(pids_file))
        self.assertEqual(self.st.grabs.tried_candidates(want_id), {("ytmusic", PLAYLIST_ID)})
        self.assertTrue(any("timed out" in line for line in logs.output), logs.output)
        self.assertEqual(list(self.drop.glob(".music_scout_yt_*")), [])

    def test_stale_staging_folders_are_swept_before_a_download(self) -> None:
        """ACQ-1: staging folders orphaned by a killed run are swept once past
        the janitor threshold; a recent (possibly live) one is kept."""
        stale = self.drop / ".music_scout_yt_deadbeef0000"
        stale.mkdir()
        (stale / "01 - Half.m4a").write_bytes(b"partial")
        old = time.time() - 6 * 3600
        os.utime(stale, (old, old))
        live = self.drop / ".music_scout_yt_feedface0000"
        live.mkdir()
        with mock.patch.dict(os.environ, install_fake_ytdlp(self.bin, WRITE_ONE_TRACK)):
            res = ytmusic_download.download_album(self.cfg, _candidate())
        self.assertFalse(stale.exists(), "ACQ-1: orphaned staging folder was never swept")
        self.assertTrue(live.is_dir())
        self.assertTrue(Path(res.dir_path).is_dir())

    def test_live_staging_folder_survives_a_sweep_after_a_clock_jump(self) -> None:
        """Review D-10: liveness is the run's lock, not the folder's age, so a
        sweep by another process never deletes a download in progress whose
        folder merely looks old."""
        with mock.patch.dict(os.environ, install_fake_ytdlp(self.bin, SWEEP_OWN_STAGING)):
            try:
                res = ytmusic_download.download_album(self.cfg, _candidate())
            except ytmusic_errors.YtMusicError as exc:
                self.fail(f"D-10: a sweep deleted a live run's staging folder: {exc}")
        self.assertEqual(res.files, ("01 - Track.m4a",))
        self.assertEqual(sorted(p.name for p in Path(res.dir_path).iterdir()), ["01 - Track.m4a"])
        self.assertEqual(list(self.drop.glob(".music_scout_yt_*")), [])

    def test_run_lock_is_gone_before_the_album_folder_appears(self) -> None:
        """Review D-30: the run lock is removed while the folder is still
        staging, so a process killed right after the rename never leaves a
        ``.lock`` in the finished album folder beets imports."""
        real_replace = os.replace
        lock_at_rename: list[bool] = []

        def replace(src: str, dst: str) -> None:
            lock_at_rename.append((Path(src) / ".lock").exists())
            real_replace(src, dst)

        with mock.patch.dict(os.environ, install_fake_ytdlp(self.bin, WRITE_ONE_TRACK)), \
                mock.patch("music_scout.clients.ytmusic.download.os.replace", side_effect=replace):
            res = ytmusic_download.download_album(self.cfg, _candidate())
        self.assertEqual(lock_at_rename, [False], "D-30: the album folder appeared with its run lock in it")
        self.assertEqual(sorted(p.name for p in Path(res.dir_path).iterdir()), ["01 - Track.m4a"])

    def _start_grab_job(self) -> tuple[subprocess.Popen[bytes], int, int]:
        """Start a yt-grab job in its own process group, as ``jobs`` does; return
        it once yt-dlp and yt-dlp's child are running."""
        pids_file = self.tmp / "pids"
        script = textwrap.dedent(
            f"""
            from music_scout.clients.ytmusic import download as ytmusic_download, search as ytmusic_search
            from music_scout.core.config import MusicScoutConfig
            ytmusic_download.download_album(MusicScoutConfig.from_env(), ytmusic_search.YtAlbumCandidate(
                browse_id="MPREb_t", playlist_id={PLAYLIST_ID!r}, title="Album", credits=("Artist",),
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
        self.assertTrue(gone(ytdlp_pid), "ACQ-1: yt-dlp outlived the cancelled job")
        self.assertTrue(gone(grandchild_pid), "ACQ-1: yt-dlp's child outlived the cancelled job")
        self.assertEqual(
            list(self.drop.glob(".music_scout_yt_*")),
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
        self.assertTrue(gone(ytdlp_pid), "ACQ-1: yt-dlp outlived the force-cancelled job")


if __name__ == "__main__":
    unittest.main()
