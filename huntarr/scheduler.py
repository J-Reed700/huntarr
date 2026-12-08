"""Container PID 1 — the pass supervisor and the only job reconciler.

Spawns `huntarr pass` as a bounded subprocess on its interval, or promptly
when the UI requests one (`pass_trigger`) and the pass lock is free; a
requested pass that could not run keeps its request for a later retry. That
retry is held back 30 s (``REQUEST_RETRY_S``), doubling with each further
miss up to the interval. The back-off lives in memory only: it ends once a
pass runs and resets on restart. A cycle whose pass lock is held by a live
UI pass job spawns no pass and does not count toward the wedge streak
(``lock_busy_streak``), as long as that job is younger than the longest a
pass of the scheduler's own may live. An older one is hung, and counts like
an unknown holder.

Every few seconds, idle or mid-pass, a housekeeping thread does the work no
request path may do. It reaps exited children so PID 1 never accumulates
zombies, settles finished jobs and drains their finalizers (`Jobs.refresh()`
with `job_finalizers.REGISTRY`), and expires download bundles. A slow run
there never delays the supervisor. Recovers interrupted bundles on startup,
reports "starting" to `huntarr health` until the first pass ends, and shuts
down the HTTP UI server cleanly on SIGTERM/SIGINT.
"""
from __future__ import annotations

import contextlib
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from huntarr import __version__, domain, pass_trigger, proc_registry
from huntarr.config import HuntarrConfig
from huntarr.http_client import RedactingLogFilter, default_user_agent
from huntarr.notify import Notifier
from huntarr.pipeline import FAILURE_ALERT_AFTER, is_pass_busy

log = logging.getLogger("huntarr.scheduler")

KILL_GRACE = 120          # seconds past the pass deadline before SIGTERM -> SIGKILL
STOP_GRACE = 7.0          # SIGTERM -> SIGKILL at shutdown, which must fit docker stop's 10 s
TIMEOUT_GRACE = 10.0      # seconds to wait after SIGTERM on deadline timeout
JOB_REFRESH_EVERY = 5.0   # housekeeping cadence, idle or mid-pass
HOUSEKEEPING_STOP_GRACE = 1.0  # shutdown waits this long for a housekeeping run in progress
HOUSEKEEPING_STAMP_EVERY_S = 60  # a newer housekeeping stamp is stored at most this often
REQUEST_POLL_S = 1.0      # idle slice: how fast a UI pass request is noticed
REQUEST_RETRY_S = 30.0    # first retry of an unserved request; doubles up to the interval
TRACKED_REAP_TIMEOUT = 1.0  # an exited tracked child is collected within this
PASS_POLL_S = 0.5         # a running pass is checked (and SIGTERM noticed) this often
TERMINATE_POLL_S = 0.2    # a terminated child is checked for its exit this often

_stop_event = threading.Event()


def _handle_signal(_signum: int, _frame: Any) -> None:
    # Signal handlers must NEVER log (Python logging locks deadlock on re-entry).
    _stop_event.set()


def _reap_zombies() -> None:
    """Reap every exited child: an untracked orphan outright, a tracked child
    through its own Popen, which keeps the exit status for its owner. The
    registry is held throughout, so no child is spawned between a peek and
    its reap. Without os.waitid (macOS dev runs) there is no peek that does
    not reap, so orphans are left alone."""
    if not hasattr(os, "waitid"):
        return
    with proc_registry.held() as tracked:
        seen: set[int] = set()
        while True:
            try:
                res = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except OSError:
                return
            pid = int(getattr(res, "si_pid", 0) or 0)
            if not pid or pid in seen:
                return
            seen.add(pid)
            proc = tracked.get(pid)
            if proc is not None and proc.returncode is not None:
                proc = None     # its child was collected: the PID is an orphan's now
            try:
                if proc is None:
                    os.waitpid(pid, os.WNOHANG)
                else:
                    proc.wait(timeout=TRACKED_REAP_TIMEOUT)
            except subprocess.TimeoutExpired:
                return
            except ChildProcessError:
                continue


def _housekeep(cfg: HuntarrConfig) -> None:
    """The reconciler's duties, which no request path performs."""
    from huntarr import downloads, job_finalizers
    from huntarr.jobs import Jobs

    _reap_zombies()
    try:
        Jobs(cfg, finalizers=job_finalizers.REGISTRY).refresh()
    except Exception as exc:                       # noqa: BLE001
        log.warning("job refresh failed: %s", exc)
    try:
        downloads.sweep(cfg)
    except Exception as exc:                       # noqa: BLE001
        log.warning("download sweep failed: %s", exc)


class _Housekeeper:
    """Runs *fn* on its own daemon thread: at start, every *period_s*, and
    again soon after ``wake()``. The supervisor owns it. A slow run (a hung
    docker socket, a busy database) never delays a pass or shutdown, and
    ``stop`` waits at most *timeout* for a run in progress."""

    def __init__(self, period_s: float, fn: Callable[[], None]) -> None:
        self._period_s = period_s
        self._fn = fn
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="housekeeping", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def stop(self, timeout: float) -> None:
        self._stop.set()
        self._wake.set()
        self._thread.join(timeout)
        if self._thread.is_alive():
            log.warning("housekeeping still running at shutdown — leaving it to the exit")

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._fn()
            except Exception:
                log.exception("housekeeping failed")
            self._wake.wait(self._period_s)
            self._wake.clear()


class _SupervisorFile:
    """``supervisor.json``, read by ``huntarr health``. The main loop sets the
    cycle state; the housekeeping thread stamps ``housekeeping_ts`` as each
    run ends. Both write under one lock, and each write keeps the other's
    part. The stamp starts at boot and is in every write, the first one
    included, so a first run that never ends shows too. Health reads a
    missing stamp as healthy (a file from before stamps existed), which is
    safe only because this file always has one.

    Every write is durable (fsynced), and a run ends every few seconds, so
    a run's stamp is only written once the stored one is
    ``HOUSEKEEPING_STAMP_EVERY_S`` old; until then it waits in memory for
    that or the next cycle write. The stored stamp lags the last finished
    run by less than that."""

    def __init__(self, cfg: HuntarrConfig) -> None:
        self._dir = cfg.state_dir
        self._lock = threading.Lock()
        self._cycle: dict[str, Any] = {}
        self._housekeeping_ts = int(time.time())
        self._stored_housekeeping_ts = 0

    def set_cycle(self, cycle: dict[str, Any]) -> None:
        with self._lock:
            self._cycle = cycle
            self._write()

    def housekeeping_done(self) -> None:
        with self._lock:
            self._housekeeping_ts = int(time.time())
            if self._housekeeping_ts - self._stored_housekeeping_ts >= HOUSEKEEPING_STAMP_EVERY_S:
                self._write()

    def _write(self) -> None:
        payload = {**self._cycle, "housekeeping_ts": self._housekeeping_ts}
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            domain.atomic_write_json(self._dir / "supervisor.json", payload, indent=None)
        except OSError as exc:
            log.warning("supervisor.json write failed: %s", exc)
            return
        self._stored_housekeeping_ts = self._housekeeping_ts


def _should_alert(streak: int, threshold: int) -> bool:
    return streak >= threshold and (streak == threshold or (streak - threshold) % 3 == 0)


def _terminate_proc(
    proc: subprocess.Popen[bytes], grace_s: float, *, force_rc: int | None = None
) -> int:
    """Send SIGTERM, wait up to *grace_s*, then escalate to SIGKILL. A shutdown
    requested meanwhile cuts the wait to STOP_GRACE, which fits docker stop."""
    with contextlib.suppress(OSError):
        proc.terminate()
    grace_end = time.monotonic() + grace_s
    while time.monotonic() < grace_end:
        rc = proc.poll()
        if rc is not None:
            return rc
        if _stop_event.is_set():
            grace_end = min(grace_end, time.monotonic() + STOP_GRACE)
        time.sleep(TERMINATE_POLL_S)
    with contextlib.suppress(OSError):
        proc.kill()
    waited = proc.wait()
    return waited if force_rc is None else force_rc


def _wait_for_pass(proc: subprocess.Popen[bytes], budget_s: float) -> int:
    """Wait for *proc* in PASS_POLL_S slices, forwarding SIGTERM on shutdown or timeout."""
    deadline = time.monotonic() + budget_s
    while True:
        rc = proc.poll()
        if rc is not None:
            return rc

        if _stop_event.is_set():
            log.info("shutdown requested — terminating active pass child")
            return _terminate_proc(proc, STOP_GRACE)

        if time.monotonic() >= deadline:
            log.error("pass exceeded %ss — sending SIGTERM", int(budget_s))
            rc = _terminate_proc(proc, TIMEOUT_GRACE, force_rc=-9)
            if rc == -9:
                log.error("pass ignored SIGTERM — SIGKILL")
            return rc

        _stop_event.wait(PASS_POLL_S)


def _pass_budget_s(cfg: HuntarrConfig) -> float:
    """The longest a scheduler-spawned pass lives: its deadline, then the
    grace before SIGTERM, then the grace before SIGKILL."""
    return cfg.pass_deadline + KILL_GRACE + TIMEOUT_GRACE


def _run_pass_child(cfg: HuntarrConfig) -> int | None:
    """Spawn one ``huntarr pass`` and wait for it within its budget. Returns
    its exit code, or None when it could not be spawned."""
    try:
        proc = proc_registry.spawn(
            [sys.executable, "-m", "huntarr.cli", "pass"], tag="scheduler_pass"
        )
    except OSError as exc:
        log.error("failed to spawn pass: %s", exc)
        return None
    try:
        return _wait_for_pass(proc, float(cfg.pass_deadline + KILL_GRACE))
    finally:
        proc_registry.unregister(proc)


def _ui_pass_job_running(cfg: HuntarrConfig) -> bool:
    """Whether a live, tracked UI pass job, started within the budget the
    scheduler gives its own passes, explains a busy pass lock. An older job
    or an unreadable jobs table counts as no: the holder is then unknown."""
    from huntarr.jobs import PASS_EXCLUSIVE, Jobs

    started_after = int(time.time() - _pass_budget_s(cfg))
    try:
        return Jobs(cfg).exclusive_running(PASS_EXCLUSIVE, started_after=started_after)
    except (OSError, sqlite3.Error) as exc:
        log.warning("could not check for a UI pass job: %s", exc)
        return False


def _ui_pass_job_queued(cfg: HuntarrConfig) -> bool:
    """Whether a queued UI pass job already waits for dispatch."""
    from huntarr.jobs import PASS_EXCLUSIVE, Jobs

    try:
        return Jobs(cfg).has_queued_exclusive(PASS_EXCLUSIVE) is True
    except (OSError, sqlite3.Error):
        return False


def run_forever() -> int:
    stdout = logging.StreamHandler(sys.stdout)
    stdout.addFilter(RedactingLogFilter())
    logging.basicConfig(
        handlers=[stdout],
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    _stop_event.clear()
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    cfg = HuntarrConfig.from_env()
    notifier = Notifier(cfg.webhook_url, cfg.notify_min_interval, cfg.state_dir,
                        user_agent=default_user_agent(cfg))

    try:
        from huntarr import downloads

        downloads.recover_on_startup(cfg)
    except Exception as exc:                       # noqa: BLE001
        log.warning("download startup recovery failed: %s", exc)

    from huntarr.web.server import start_ui

    boot = time.time()
    supervisor = _SupervisorFile(cfg)
    supervisor.set_cycle(
        {
            "status": "starting",
            "ts": int(boot),
            "starting_until": int(boot + _pass_budget_s(cfg)),
        },
    )
    http_server = start_ui(HuntarrConfig.from_env)

    def housekeep() -> None:
        _housekeep(cfg)
        supervisor.housekeeping_done()

    housekeeper = _Housekeeper(JOB_REFRESH_EVERY, housekeep)
    from huntarr import job_queue
    job_queue.register_wake(housekeeper.wake)

    log.info(
        "huntarr %s starting | interval=%ss apply=%s spotify=%s slskd=%s",
        __version__,
        cfg.interval,
        cfg.apply,
        "configured" if cfg.spotify_configured else "unconfigured",
        "configured" if cfg.slskd_configured else "unconfigured",
    )

    consecutive_failures = 0
    lock_busy_streak = 0
    requested = False      # this cycle was started early by a UI request
    retry_after = 0.0      # back-off before a kept request may start a pass

    housekeeper.start()
    try:
        while not _stop_event.is_set():
            cfg = HuntarrConfig.from_env()
            started_mono = time.monotonic()
            streak_before = lock_busy_streak
            busy = is_pass_busy(cfg)
            served = False
            rc: int | None
            if busy and _ui_pass_job_running(cfg):
                # The lock's holder is known and alive: a pass would only
                # exit 3, and nothing is wedged. Spawn none, count nothing.
                log.info("a UI pass job holds the pass lock — no pass this cycle")
                rc = 3
            elif not busy and _ui_pass_job_queued(cfg):
                log.info("a queued UI pass job is waiting — letting housekeeper dispatch it")
                housekeeper.wake()
                rc = 3
            else:
                # This pass serves any pending request, unless the pass lock is
                # held: then it exits 3 at once and the request waits for the lock.
                served = not busy and pass_trigger.consume(cfg.state_dir)
                rc = _run_pass_child(cfg)
                if rc is None:
                    lock_busy_streak = 0
                    consecutive_failures += 1
                elif _stop_event.is_set() and rc not in (0, 3):
                    # Exit now, without reaping: that could wait past the stop
                    # budget, and the container (or init) takes any zombies.
                    log.info("pass interrupted by shutdown (rc=%s)", rc)
                    break
                elif rc == 3:
                    # A wedge shows on the interval; requests can come far more often.
                    if not requested:
                        lock_busy_streak += 1
                else:
                    lock_busy_streak = 0
                    consecutive_failures = 0 if rc == 0 else consecutive_failures + 1

            if served and rc in (None, 3):
                pass_trigger.request(cfg.state_dir)   # not served: keep it for a retry
                retry_after = min(float(cfg.interval), retry_after * 2 or REQUEST_RETRY_S)
            elif rc not in (None, 3):
                retry_after = 0.0

            housekeeper.wake()            # settle the pass's jobs and drain their finalizers
            elapsed = max(0.0, time.monotonic() - started_mono)
            log.info(
                "cycle done rc=%s in %.0fs | failures=%d busy=%d | next in %ds",
                rc,
                elapsed,
                consecutive_failures,
                lock_busy_streak,
                max(0, int(cfg.interval - elapsed)),
            )
            supervisor.set_cycle(
                {
                    "status": "running",
                    "ts": int(time.time()),
                    "rc": rc,
                    "cycle_s": int(elapsed),
                    "consecutive_failures": consecutive_failures,
                    "lock_busy_streak": lock_busy_streak,
                },
            )

            if rc != 3 and _should_alert(consecutive_failures, FAILURE_ALERT_AFTER):
                notifier.send(
                    f"huntarr: {consecutive_failures} consecutive pass failures "
                    "(rc != 0) — check `docker logs huntarr`",
                    force=True,
                    bucket="alert",
                    tags=["huntarr", "warning"],
                )
            if lock_busy_streak > streak_before and _should_alert(
                lock_busy_streak, FAILURE_ALERT_AFTER + 1
            ):
                notifier.send(
                    f"huntarr: pass lock held for {lock_busy_streak} consecutive "
                    "cycles — a pass is likely wedged; check `docker logs huntarr`",
                    force=True,
                    bucket="alert",
                    tags=["huntarr", "warning"],
                )

            requested = False
            wake_mono = started_mono + cfg.interval
            while not _stop_event.is_set() and time.monotonic() < wake_mono:
                if (time.monotonic() - started_mono >= retry_after
                        and pass_trigger.pending(cfg.state_dir) and not is_pass_busy(cfg)):
                    log.info("pass requested from the UI — starting it now")
                    requested = True
                    break
                rem = wake_mono - time.monotonic()
                if rem <= 0:
                    break
                _stop_event.wait(min(REQUEST_POLL_S, rem))
    finally:
        job_queue.register_wake(None)
        housekeeper.stop(HOUSEKEEPING_STOP_GRACE)
        if http_server is not None:
            try:
                http_server.shutdown()
                http_server.server_close()
            except Exception as exc:               # noqa: BLE001
                log.debug("http server shutdown failed: %s", exc)

    log.info("scheduler stopped cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(run_forever())
