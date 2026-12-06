"""Process identity: which process a PID *is*, not just whether it exists.

Layer 0 — stdlib only. A PID is recycled after its process exits; the pair
(boot id, start time in clock ticks since boot) is unique for the life of
the machine, so a stored identity that still matches proves the very same
process is alive.

Without procfs (macOS dev runs) there is no identity, so a process can never
be proven alive. Callers fail safe: a local job left by an earlier scheduler
process is marked lost rather than trusted (``jobs.Jobs._probe``).
"""
from __future__ import annotations

from pathlib import Path

PROC_ROOT = Path("/proc")
_STARTTIME_FIELD = 22  # /proc/<pid>/stat, 1-based (proc(5))


def identity(pid: int, *, proc_root: Path = PROC_ROOT) -> str | None:
    """``"<boot_id>:<starttime>"`` for a live *pid*, or None when the process
    is gone or this platform has no procfs to ask."""
    try:
        boot_id = (proc_root / "sys" / "kernel" / "random" / "boot_id").read_text().strip()
        stat = (proc_root / str(int(pid)) / "stat").read_text()
    except (OSError, ValueError):
        return None
    # comm (field 2) is parenthesised and may itself contain ") ".
    rest = stat[stat.rfind(")") + 2:].split()
    index = _STARTTIME_FIELD - 3
    if not boot_id or len(rest) <= index:
        return None
    return f"{boot_id}:{rest[index]}"


__all__ = ["PROC_ROOT", "identity"]
