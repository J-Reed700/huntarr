"""A fake ``/proc/self/mountinfo`` so storage checks never read the host's mount table."""
from __future__ import annotations

import dataclasses
from pathlib import Path
from unittest import mock

from music_scout.core import storage
from music_scout.core.config import MusicScoutConfig

# root_only.mountinfo has a single entry, ``/`` with this fstype. Every absolute path
# (macOS ``/private/var`` temp dirs included) lands on that one mount, so storage health
# behaves on hosts without ``/proc`` (macOS) exactly as it does on Linux.
ROOT_FSTYPE = "fixturefs"
ROOT_ONLY_MOUNTINFO = str(Path(__file__).with_name("root_only.mountinfo"))


class HostMountTableRead(BaseException):
    """A test let storage read the host's mount table. Not an ``Exception``, so the
    ``except Exception`` handlers in the code under test cannot swallow it."""


def forbid_host_mount_table() -> None:
    """For the rest of the test process, any read of the host's mount table fails the test
    that caused it (N2-1): on Linux it would quietly depend on the runner's mounts, and on
    macOS, which has no /proc, it would quietly find no mount at all."""
    read_mount_table = storage.enclosing_mount

    def enclosing_mount(path: str, mountinfo: str = storage.MOUNTINFO) -> tuple[str, str] | None:
        if mountinfo == storage.MOUNTINFO:
            raise HostMountTableRead(
                f"a test made storage read the host's {mountinfo}; give its config "
                "ROOT_ONLY_MOUNTINFO (or wrap it in hermetic_from_env())"
            )
        return read_mount_table(path, mountinfo)

    storage.enclosing_mount = enclosing_mount


def hermetic_from_env() -> mock._patch:
    """Patch ``MusicScoutConfig.from_env`` so every config it builds reads ROOT_ONLY_MOUNTINFO.

    The mount table is a constructor-only field, and the web server and CLI build their
    config with from_env(), so tests swap the table in here. While from_env() returns its
    cached config, the patched call returns one patched object, as production would.
    """
    real_from_env = MusicScoutConfig.from_env
    last: list[MusicScoutConfig] = []

    def from_env() -> MusicScoutConfig:
        built = real_from_env()
        if not last or last[0] is not built:
            last[:] = [built, dataclasses.replace(built, mountinfo=ROOT_ONLY_MOUNTINFO)]
        return last[1]

    return mock.patch.object(MusicScoutConfig, "from_env", staticmethod(from_env))
