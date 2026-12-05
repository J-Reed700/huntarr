"""A fake ``/proc/self/mountinfo`` so storage checks never read the host's mount table."""
from __future__ import annotations

import os
from pathlib import Path

ROOT_FSTYPE = "fixturefs"
_ROOT_ONLY = f"22 1 0:21 / / rw,relatime - {ROOT_FSTYPE} fixture rw\n"


def fake_mountinfo(directory: str | os.PathLike[str]) -> str:
    """Write a mount table whose only entry is ``/`` into *directory* and return its path.

    Every absolute path (macOS ``/private/var`` temp dirs included) lands on that one
    mount, so storage health behaves on hosts without ``/proc`` (macOS) exactly as it
    does on Linux.
    """
    path = Path(directory) / "mountinfo"
    path.write_text(_ROOT_ONLY, encoding="utf-8")
    return str(path)
