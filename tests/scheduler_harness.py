"""Drive ``scheduler.run_forever`` through scripted pass cycles: no real pass
subprocess, UI server, signal handlers or zombie reaping. Shared by the
scheduler-level regression tests."""
from __future__ import annotations

import dataclasses
import os
from pathlib import Path
from typing import Callable
from unittest import mock

from huntarr import config, scheduler


def make_cfg(root: Path, **overrides) -> config.HuntarrConfig:
    env = {
        "HUNTARR_STATE_DIR": str(root / "state"),
        "HUNTARR_BEETS_DB": str(root / "beets" / "library.db"),
        "HUNTARR_BEETS_AUTOMATION": str(root / "beets"),
        "HUNTARR_MUSIC_ROOT": str(root / "music"),
        "HUNTARR_QUARANTINE_DIR": str(root / "quarantine"),
        "HUNTARR_STORAGE_FSTYPE": "",
        "DOCKER_SOCK": str(root / "no-docker.sock"),
    }
    with mock.patch.dict(os.environ, env, clear=False):
        config.clear_config_cache()
        cfg = config.HuntarrConfig.from_env()
    config.clear_config_cache()
    return dataclasses.replace(cfg, ui_port=0, **overrides)


def run_scheduler(
    cfg: config.HuntarrConfig,
    *,
    cycles: int = 1,
    on_pass: Callable[[int], int] = lambda _n: 0,
    idle_wait: Callable[[float], bool] | None = None,
) -> mock.MagicMock:
    """Run the supervisor until *cycles* passes finished; ``on_pass(n)`` runs
    while pass *n* is "in flight" and returns its exit code. Returns the
    ``Popen`` mock (one call per spawned pass)."""
    done = {"n": 0}

    def fake_wait_for_pass(_proc, *_args, **_kw) -> int:
        done["n"] += 1
        rc = on_pass(done["n"])
        if done["n"] >= cycles:
            scheduler._stop_event.set()
        return rc

    patches = [
        mock.patch("huntarr.scheduler.HuntarrConfig.from_env", return_value=cfg),
        mock.patch("huntarr.scheduler.logging.basicConfig"),
        mock.patch("huntarr.scheduler.signal.signal"),
        mock.patch("huntarr.downloads.recover_on_startup"),
        mock.patch("huntarr.web.server.start_ui", return_value=None),
        mock.patch("huntarr.scheduler.Notifier.send"),
        mock.patch("huntarr.scheduler._wait_for_pass", side_effect=fake_wait_for_pass),
        mock.patch("huntarr.scheduler._reap_zombies"),
    ]
    if idle_wait is not None:
        patches.append(mock.patch.object(scheduler._stop_event, "wait", side_effect=idle_wait))
    popen = mock.patch("huntarr.scheduler.subprocess.Popen")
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
