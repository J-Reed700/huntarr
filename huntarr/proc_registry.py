"""Unified in-process child-process registry.

Layer 1 — stdlib only. Every child huntarr spawns in-process goes through
``spawn``/``run``, which register it inside the same critical section that
forks it. The PID-1 reaper (scheduler) peeks and reaps only while ``held()``,
so it can never see a tracked child as an untracked orphan and steal the
exit status its owner is waiting for.
"""
from __future__ import annotations

import subprocess
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

_lock = threading.Lock()
_procs: dict[subprocess.Popen[Any], Any] = {}


def spawn(argv: Sequence[str], *, tag: Any = None, **popen_kw: Any) -> subprocess.Popen[Any]:
    """``Popen(argv, **popen_kw)``, tracked under *tag* until ``unregister``."""
    with _lock:
        proc = subprocess.Popen(argv, **popen_kw)
        _procs[proc] = tag
    return proc


def run(
    argv: Sequence[str],
    *,
    timeout: float | None = None,
    capture_output: bool = False,
    check: bool = False,
    **popen_kw: Any,
) -> subprocess.CompletedProcess[Any]:
    """``subprocess.run`` semantics for a tracked child."""
    if capture_output:
        popen_kw["stdout"] = popen_kw["stderr"] = subprocess.PIPE
    proc = spawn(argv, **popen_kw)
    try:
        with proc:
            try:
                out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise
            except BaseException:
                proc.kill()
                raise
    finally:
        unregister(proc)
    if check and proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, argv, out, err)
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def unregister(proc: subprocess.Popen[Any]) -> None:
    """Stop tracking *proc* (its owner has collected its exit status)."""
    with _lock:
        _procs.pop(proc, None)


def get(tag: Any) -> subprocess.Popen[Any] | None:
    """The tracked process registered under *tag*, exited or not."""
    with _lock:
        return next((p for p, t in _procs.items() if t == tag), None)


@contextmanager
def held() -> Iterator[dict[int, subprocess.Popen[Any]]]:
    """Freeze the registry and yield ``{pid: proc}``: nothing is spawned or
    unregistered until the block exits."""
    with _lock:
        yield {int(p.pid): p for p in _procs}


__all__ = ["get", "held", "run", "spawn", "unregister"]
