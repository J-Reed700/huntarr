"""Housekeeping never stalls the pass supervisor (review R1 MINOR-2, OPS-2/OPS-11).

Reaping, job reconciliation and the download sweep run on their own thread,
so a slow tick (a hung docker socket, a busy database) cannot delay the
supervisor's handling of a pass or of SIGTERM. An idle reconcile only reads,
so it does not queue behind a long write elsewhere either.
"""
from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from music_scout import scheduler
from music_scout.infra import db as music_scout_db
from music_scout.services.jobs.manager import Jobs
from tests.job_rows import seed_job
from tests.scheduler_harness import FakeClock, make_cfg, run_scheduler


class _PassChild:
    """A pass child that runs until it is told to stop."""

    pid = 999_999

    def __init__(self) -> None:
        self.rc: int | None = None

    def poll(self) -> int | None:
        return self.rc

    def terminate(self) -> None:
        self.rc = -15

    def kill(self) -> None:
        self.rc = -9

    def wait(self, timeout: float | None = None) -> int | None:
        return self.rc


class SlowHousekeeping(unittest.TestCase):
    def test_a_hung_housekeeping_tick_does_not_delay_shutdown(self) -> None:
        """R1 MINOR-2: SIGTERM is handled while a housekeeping tick hangs."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = make_cfg(Path(tmp.name))
        entered, release, spawned = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.addCleanup(scheduler._stop_event.clear)
        child = _PassChild()

        def hung_housekeep(_cfg) -> None:
            entered.set()
            release.wait(30)

        def popen(*_args, **_kwargs) -> _PassChild:
            spawned.set()
            return child

        with ExitStack() as stack:
            for p in (
                mock.patch("music_scout.scheduler.MusicScoutConfig.from_env", return_value=cfg),
                mock.patch("music_scout.scheduler.logging.basicConfig"),
                mock.patch("music_scout.scheduler.signal.signal"),
                mock.patch("music_scout.services.downloads.recover_on_startup"),
                mock.patch("music_scout.web.server.start_ui", return_value=None),
                mock.patch("music_scout.scheduler.Notifier.send"),
                mock.patch("music_scout.scheduler._reap_zombies"),
                mock.patch("music_scout.scheduler._housekeep", side_effect=hung_housekeep),
                mock.patch("music_scout.scheduler.subprocess.Popen", side_effect=popen),
            ):
                stack.enter_context(p)
            supervisor = threading.Thread(target=scheduler.run_forever, daemon=True)
            supervisor.start()
            self.assertTrue(spawned.wait(5), "no pass was started")
            self.assertTrue(entered.wait(5), "housekeeping never ran")
            scheduler._stop_event.set()
            supervisor.join(5)
            stalled = supervisor.is_alive()
            release.set()
            supervisor.join(5)
            for thread in threading.enumerate():
                if thread.name == "housekeeping":   # the released run stamps supervisor.json
                    thread.join(5)
        self.assertFalse(stalled, "R1 MINOR-2: a hung housekeeping tick blocked shutdown")
        self.assertEqual(child.rc, -15, "the pass child was not terminated")


class HousekeeperThread(unittest.TestCase):
    def test_runs_at_start_and_again_soon_after_a_wake(self) -> None:
        """After a pass the supervisor wakes housekeeping instead of waiting out the period."""
        ran = threading.Semaphore(0)
        housekeeper = scheduler._Housekeeper(3600.0, ran.release)
        housekeeper.start()
        self.addCleanup(housekeeper.stop, 1.0)
        self.assertTrue(ran.acquire(timeout=5), "no run at start")
        housekeeper.wake()
        self.assertTrue(ran.acquire(timeout=5), "wake() did not trigger a run")

    def test_a_failing_run_does_not_end_housekeeping(self) -> None:
        """One bad tick must not silently stop all later reconciles."""
        ran = threading.Semaphore(0)
        calls: list[int] = []

        def flaky() -> None:
            calls.append(1)
            ran.release()
            if len(calls) == 1:
                raise RuntimeError("docker socket went away")

        housekeeper = scheduler._Housekeeper(3600.0, flaky)
        with self.assertLogs("music_scout.scheduler", "ERROR"):
            housekeeper.start()
            self.assertTrue(ran.acquire(timeout=5))
        housekeeper.wake()
        self.assertTrue(ran.acquire(timeout=5), "housekeeping died after a failing run")
        housekeeper.stop(1.0)

    def test_every_cycle_wakes_housekeeping_once(self) -> None:
        """R2 NIT-1: the supervisor wakes housekeeping once per finished cycle."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = make_cfg(Path(tmp.name), interval=300)
        with mock.patch.object(scheduler._Housekeeper, "wake", autospec=True) as wake:
            run_scheduler(cfg, cycles=3, clock=FakeClock(stop_at=10_000))
        self.assertEqual(wake.call_count, 3, "R2 NIT-1: housekeeping not woken once per cycle")


class IdleReconcile(unittest.TestCase):
    def test_an_idle_reconcile_does_not_wait_for_the_write_lock(self) -> None:
        """R1 MINOR-2: with nothing to settle, refresh() takes no write lock."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        cfg = SimpleNamespace(
            state_db=d / "music_scout.db", log_dir=d / "logs", beets_automation_dir=d / "auto",
            docker_sock=f"{d}/no.sock", beets_container="beets", beets_exec_user="abc",
        )
        for job_id, kind in (("j_beet", "beet"), ("j_lib", "library")):
            seed_job(cfg.state_db, id=job_id, kind=kind, status="ok", exit_code=0,
                     finished_ts=2, finalize_state="done")
        writer = sqlite3.connect(cfg.state_db, timeout=0)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")          # a long write elsewhere, e.g. a pass

        def impatient(path: Path) -> sqlite3.Connection:
            return music_scout_db.open_music_scout_db(path, timeout=0.2)

        with mock.patch("music_scout.services.jobs.manager._conn", side_effect=impatient):
            try:
                Jobs(cfg, finalizers={"library": lambda *_: None}).refresh()
            except sqlite3.OperationalError as exc:
                self.fail(f"R1 MINOR-2: an idle reconcile waited for the write lock: {exc}")


if __name__ == "__main__":
    unittest.main()
