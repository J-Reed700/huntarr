"""Unified in-process child-process PID registry.

Layer 1 — stdlib only. Shared by ``jobs.py`` (L4), ``web/common.py`` (L5), and
``scheduler.py`` (L5) so PID 1 zombie reaping never steals exit codes from
tracked subprocesses without sideways Layer-5 coupling.
"""
from __future__ import annotations

import subprocess
import threading
from typing import Any

_lock = threading.Lock()
_procs: dict[subprocess.Popen[Any], Any] = {}


def register(proc: subprocess.Popen[Any], tag: Any = None) -> None:
    """Track *proc* (with optional dedup *tag*) until unregistered or exited."""
    with _lock:
        _procs[proc] = tag


def unregister(proc: subprocess.Popen[Any]) -> None:
    """Stop tracking *proc*."""
    with _lock:
        _procs.pop(proc, None)


def find_active_by_tag(tag: Any) -> subprocess.Popen[Any] | None:
    """Return a still-running tracked process matching *tag*, pruning exited ones."""
    with _lock:
        for proc in list(_procs):
            if proc.poll() is not None:
                _procs.pop(proc, None)
                continue
            if _procs.get(proc) == tag:
                return proc
    return None


def tracked_pids() -> set[int]:
    """Thread-safe snapshot of live tracked child PIDs."""
    with _lock:
        out: set[int] = set()
        for proc in list(_procs):
            pid = getattr(proc, "pid", None)
            if pid is None:
                continue
            try:
                if proc.poll() is None:
                    out.add(int(pid))
            except OSError:
                continue
        return out


def reap_exited() -> int:
    """Poll tracked processes and drop those that have already exited."""
    with _lock:
        done = [p for p in _procs if p.poll() is not None]
        for p in done:
            _procs.pop(p, None)
        return len(done)


__all__ = [
    "find_active_by_tag",
    "reap_exited",
    "register",
    "tracked_pids",
    "unregister",
]
