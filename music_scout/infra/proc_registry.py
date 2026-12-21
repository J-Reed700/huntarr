"""Unified in-process child-process registry.

Layer 1 — stdlib only. Every child Music Scout spawns in-process goes through
``spawn``/``spawn_group``/``run_group``, which register it inside the same
critical section that forks it. The PID-1 reaper (scheduler) peeks and reaps
only while ``held()``, so it can never see a tracked child as an untracked
orphan and steal the exit status its owner is waiting for.

A child spawned by ``spawn_group`` or ``run_group`` leads its own session, so
its own children (yt-dlp's ffmpeg, a job's tools) share its process group, and
``signal_group`` reaches all of them. This module is the only place Music Scout
signals a process group.
"""
from __future__ import annotations

import ctypes
import logging
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from typing import Any

log = logging.getLogger("music_scout.proc_registry")

_lock = threading.Lock()
_procs: dict[subprocess.Popen[Any], Any] = {}

_PR_SET_PDEATHSIG = 1  # <linux/prctl.h>


def spawn(argv: Sequence[str], *, tag: Any = None, **popen_kw: Any) -> subprocess.Popen[Any]:
    """``Popen(argv, **popen_kw)``, tracked under *tag* until ``unregister``."""
    with _lock:
        proc = subprocess.Popen(argv, **popen_kw)
        _procs[proc] = tag
    return proc


def spawn_group(argv: Sequence[str], *, tag: Any = None, **popen_kw: Any) -> subprocess.Popen[Any]:
    """``spawn`` as the leader of a new session: ``signal_group(proc.pid, …)``
    reaches the child and every process it starts."""
    return spawn(argv, tag=tag, start_new_session=True, **popen_kw)


def signal_group(pid: int, sig: int) -> None:
    """Send *sig* to the process group *pid* leads (a ``spawn_group`` or
    ``run_group`` child); where the group may not be signalled, to *pid*
    alone. ``ProcessLookupError`` when neither exists any more."""
    try:
        os.killpg(pid, sig)
    except PermissionError:
        os.kill(pid, sig)


def run_group(
    argv: Sequence[str],
    *,
    timeout: float,
    die_with_parent: bool = False,
    **popen_kw: Any,
) -> subprocess.CompletedProcess[Any]:
    """``subprocess.run`` for a tracked ``spawn_group`` child.

    On timeout, Ctrl-C or any other exception while the child runs, its whole
    process group is SIGKILLed and the child collected before the exception
    propagates. That holds after communicate() has reaped the child too: the
    group outlives it while any member (yt-dlp's ffmpeg) lives, which keeps
    the PGID reserved. SIGTERM (a job cancel, the scheduler's deadline) never reaches
    a child in its own session, so on the main thread it raises
    ``SystemExit(128 + SIGTERM)`` while the child runs, which kills the group
    the same way.

    With *die_with_parent* the kernel also SIGKILLs the child when the calling
    thread dies (Linux ``PR_SET_PDEATHSIG``), which covers a SIGKILL to this
    process: a force cancel, which reaches only the caller's own group. Its
    pre-exec hook is set only while this process runs a single thread (see
    ``_die_with_parent_hook``); the child's own children are not covered."""
    hook = _die_with_parent_hook(argv[0]) if die_with_parent else None
    with _sigterm_raises_exit():
        proc = spawn_group(argv, preexec_fn=hook, **popen_kw)
        try:
            with proc:
                try:
                    out, err = proc.communicate(timeout=timeout)
                except BaseException:
                    with suppress(ProcessLookupError):
                        signal_group(proc.pid, signal.SIGKILL)
                    proc.wait()
                    raise
        finally:
            unregister(proc)
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _thread_count() -> int:
    """This process's threads, native ones included (Linux procfs)."""
    return len(os.listdir("/proc/self/task"))


def _die_with_parent_hook(name: str) -> Callable[[], None] | None:
    """A pre-exec hook that has the kernel SIGKILL the child when the thread
    that started it dies, or None where none is safe.

    A pre-exec hook runs Python in the forked child, where a lock another
    thread held at the fork stays held for ever, so it is set only while
    this process runs one thread: then no other thread exists to hold one,
    and none can start before the fork. ``music-scout pass`` and ``Music Scout
    yt-grab`` start no thread. PID 1 does (the web UI, housekeeping), so a
    child of PID 1 gets none, and its death ends the container anyway.

    Best effort: a failed ``prctl`` (e.g. under a seccomp filter) is ignored
    rather than failing the run."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        threads = _thread_count()
    except OSError:
        threads = 0
    if threads != 1:
        log.warning(
            "%s will not die with this process: it runs %s threads, where a pre-exec hook is unsafe",
            name, threads or "an unknown number of",
        )
        return None
    prctl = ctypes.CDLL(None).prctl
    option, sig = ctypes.c_int(_PR_SET_PDEATHSIG), ctypes.c_ulong(signal.SIGKILL)
    parent = os.getpid()

    def _hook() -> None:
        prctl(option, sig)
        if os.getppid() != parent:  # the parent died before prctl took effect
            os._exit(1)

    return _hook


@contextmanager
def _sigterm_raises_exit() -> Iterator[None]:
    """Turn SIGTERM into ``SystemExit(128 + SIGTERM)`` for the block; the
    earlier handler is back after it. Handlers can only be set on the main
    thread, so elsewhere this does nothing."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _exit(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, _exit)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL if previous is None else previous)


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


__all__ = ["get", "held", "run_group", "signal_group", "spawn", "spawn_group", "unregister"]
