"""Single-pass mutual exclusion via flock.

The scheduler is the only routine pass-runner, but a human can always
`docker exec huntarr huntarr pass` mid-cycle — this makes that collision
boring instead of corrupting. Kernel-owned locks (fcntl) release
automatically when the holder dies, so there is no stale-PID cleanup
to get wrong.
"""
from __future__ import annotations

import errno
import fcntl
import functools
import logging
import os
import re
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO

log = logging.getLogger(__name__)

# flock errors that mean the filesystem cannot lock at all (NFS without a
# reachable lock manager, some FUSE and SMB mounts), not that someone holds it.
_FLOCK_UNSUPPORTED = frozenset({errno.ENOLCK, errno.EOPNOTSUPP, errno.ENOTSUP, errno.ENOSYS})


class LockBusy(Exception):
    pass


def _acquire(lock_file: Path, *, blocking: bool) -> TextIO:
    """Open *lock_file*, flock it exclusively and write the holder metadata
    (truncating only once the lock is held). Returns the open handle, whose
    closing releases the lock."""
    lock_file = Path(lock_file)
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        handle = os.fdopen(fd, "r+", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise
    try:
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(handle.fileno(), flags)
        except BlockingIOError as exc:
            raise LockBusy(str(lock_file)) from exc
        handle.seek(0)
        handle.truncate(0)
        cmd = " ".join(sys.argv[:3])
        handle.write(f"pid={os.getpid()} ts={int(time.time())} cmd={cmd}\n")
        handle.flush()
    except BaseException:
        handle.close()
        raise
    return handle


@contextmanager
def hold(lock_file: Path, *, blocking: bool = False) -> Iterator[None]:
    """Acquire an exclusive flock on *lock_file* without truncating it before
    the lock is held. Writes holder metadata after lock.

    When *blocking* is False (default), raises ``LockBusy`` immediately if held.
    When *blocking* is True, blocks until the lock is acquired.
    """
    handle = _acquire(lock_file, blocking=blocking)
    try:
        yield
    finally:
        handle.close()   # closing releases the flock


@contextmanager
def hold_advisory(lock_file: Path) -> Iterator[None]:
    """Best-effort ``hold`` (non-blocking): on a filesystem that cannot flock
    at all, run unlocked and warn once for that filesystem, instead of
    failing. For locks that only add to another guard (a run folder's lock
    over the orphan sweep's age check), never for mutual exclusion that
    matters on its own. A held lock still raises ``LockBusy``, and any other
    error is raised."""
    handle: TextIO | None = None
    try:
        handle = _acquire(lock_file, blocking=False)
    except OSError as exc:
        if exc.errno not in _FLOCK_UNSUPPORTED:
            raise
        _warn_no_flock(_filesystem_root(Path(lock_file).parent), exc.strerror or str(exc))
    try:
        yield
    finally:
        if handle is not None:
            handle.close()


def _filesystem_root(path: Path) -> Path:
    """The mount point *path* is on: its highest ancestor on the same device
    (*path* itself if that can't be told)."""
    try:
        path = path.resolve()
        device = path.stat().st_dev
        while path.parent != path and path.parent.stat().st_dev == device:
            path = path.parent
    except OSError:
        pass
    return path


@functools.lru_cache(maxsize=None)
def _warn_no_flock(root: Path, reason: str) -> None:
    """Warn that the filesystem at *root* cannot flock. The cache is the
    process's record of filesystems already warned about, so each is warned
    about once, not once per lock (run folders have fresh names)."""
    log.warning(
        "the filesystem at %s cannot lock files (%s); huntarr runs there without "
        "its run locks and relies on age checks alone",
        root,
        reason,
    )


def read_holder(lock_file: Path) -> str:
    """Return the recorded holder line from *lock_file*, or '' if absent."""
    try:
        return Path(lock_file).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


_HOLDER_PID_RE = re.compile(r"\bpid=(\d+)\b")


def _proc_locks_has_inode(st: os.stat_result, holder_pid: str) -> bool | None:
    """Read-only Linux /proc/locks probe: returns True/False if readable, else None.

    Avoids acquiring LOCK_EX during a probe so concurrent non-blocking ``hold()``
    callers never suffer spurious ``LockBusy`` races.

    The kernel names the device of the inode's superblock, which on Btrfs
    subvolumes (and other filesystems that give ``stat()`` an anonymous device)
    is not ``st_dev``. A lock on this inode number under another device still
    counts when its holder is the pid the lock file records.
    """
    try:
        with open("/proc/locks", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    device = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}"
    inode = str(st.st_ino)
    for line in lines:
        parts = line.split()
        # Format: <n>: FLOCK ADVISORY WRITE <pid> <maj>:<min>:<ino> 0 EOF
        # (a blocked waiter's line reads "<n>: -> FLOCK ...", so it never matches)
        if len(parts) < 6 or parts[1] != "FLOCK":
            continue
        dev, _, ino = parts[5].lower().rpartition(":")
        if ino == inode and (dev == device or parts[4] == holder_pid):
            return True
    return False


def is_locked(lock_file: Path) -> bool:
    """Non-blocking probe: True when another file description holds LOCK_EX."""
    lock_file = Path(lock_file)
    try:
        st = lock_file.stat()
    except OSError:
        return False
    holder = _HOLDER_PID_RE.search(read_holder(lock_file))
    probed = _proc_locks_has_inode(st, holder.group(1) if holder else "")
    if probed is not None:
        return probed
    try:
        fd = os.open(lock_file, os.O_RDONLY)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        os.close(fd)


__all__ = ["LockBusy", "hold", "hold_advisory", "is_locked", "read_holder"]
