"""Drive ``scheduler.run_forever`` through scripted pass cycles: no real pass
subprocess, UI server, signal handlers or zombie reaping. Shared by the
scheduler-level regression tests."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from unittest import mock

from music_scout import scheduler
from music_scout.core import config
from tests.support import configs


def make_cfg(root: Path, **overrides) -> config.MusicScoutConfig:
    """``tests.support.configs.make_cfg`` with every host path under *root*."""
    fields = {
        "state_dir": root / "state",
        "beets_db": root / "beets" / "library.db",
        "beets_automation_dir": root / "beets",
        "music_root": root / "music",
        "quarantine_dir": root / "quarantine",
        "docker_sock": str(root / "no-docker.sock"),
        "ui_port": 0,
    }
    return configs.make_cfg(**{**fields, **overrides})


class FakeClock:
    """The supervisor's monotonic clock, moved on only by its idle slices:
    ``wait(t)`` advances it by *t*, runs each event once its time has come,
    and stops the supervisor at *stop_at*. Pass it as ``run_scheduler(clock=)``."""

    def __init__(self, stop_at: float, events: dict[float, Callable[[], None]] | None = None):
        self.t = 0.0
        self.stop_at = stop_at
        self._events = sorted((events or {}).items())

    def monotonic(self) -> float:
        return self.t

    def wait(self, timeout: float | None = None) -> bool:
        self.t += float(timeout or 0)
        while self._events and self._events[0][0] <= self.t:
            self._events.pop(0)[1]()
        if self.t >= self.stop_at:
            scheduler._stop_event.set()
            return True
        return False


def run_scheduler(
    cfg: config.MusicScoutConfig,
    *,
    cycles: int = 1,
    on_pass: Callable[[int], int] = lambda _n: 0,
    idle_wait: Callable[[float], bool] | None = None,
    clock: FakeClock | None = None,
    alerts: mock.MagicMock | None = None,
) -> mock.MagicMock:
    """Run the supervisor until *cycles* passes finished; ``on_pass(n)`` runs
    while pass *n* is "in flight" and returns its exit code. Returns the
    ``Popen`` mock (one call per spawned pass). A *clock* replaces both the
    supervisor's monotonic time and its idle wait. *alerts* receives every
    ``Notifier.send`` call."""
    done = {"n": 0}

    def fake_wait_for_pass(_proc, *_args, **_kw) -> int:
        done["n"] += 1
        rc = on_pass(done["n"])
        if done["n"] >= cycles:
            scheduler._stop_event.set()
        return rc

    patches = [
        mock.patch("music_scout.scheduler.MusicScoutConfig.from_env", return_value=cfg),
        mock.patch("music_scout.scheduler.logging.basicConfig"),
        mock.patch("music_scout.scheduler.signal.signal"),
        mock.patch("music_scout.services.downloads.recover_on_startup"),
        mock.patch("music_scout.web.server.start_ui", return_value=None),
        mock.patch("music_scout.scheduler.Notifier.send", alerts or mock.MagicMock()),
        mock.patch("music_scout.scheduler._wait_for_pass", side_effect=fake_wait_for_pass),
        mock.patch("music_scout.scheduler._reap_zombies"),
    ]
    if clock is not None:
        idle_wait = clock.wait
        patches.append(mock.patch("music_scout.scheduler.time.monotonic", side_effect=clock.monotonic))
    if idle_wait is not None:
        patches.append(mock.patch.object(scheduler._stop_event, "wait", side_effect=idle_wait))
    popen = mock.patch("music_scout.scheduler.subprocess.Popen")
    for p in patches:
        p.start()
    spawned = popen.start()
    try:
        scheduler.run_forever()
    finally:
        popen.stop()
        for p in reversed(patches):
            p.stop()
        scheduler._stop_event.clear()
    return spawned
