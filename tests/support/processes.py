"""Probes for tests that kill child processes and check nothing survived."""
from __future__ import annotations

import os
import time
from pathlib import Path


def is_zombie(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] == "Z"


def gone(pid: int, within: float = 5.0) -> bool:
    """True once *pid* has exited; a zombie still awaiting its reaper counts."""
    end = time.monotonic() + within
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        if is_zombie(pid):
            return True
        time.sleep(0.02)
    return False
