"""A fake ``/proc/self/mountinfo`` so storage checks never read the host's mount table."""
from __future__ import annotations

import dataclasses
from pathlib import Path
from unittest import mock

from huntarr.config import HuntarrConfig

# root_only.mountinfo has a single entry, ``/`` with this fstype. Every absolute path
# (macOS ``/private/var`` temp dirs included) lands on that one mount, so storage health
# behaves on hosts without ``/proc`` (macOS) exactly as it does on Linux.
ROOT_FSTYPE = "fixturefs"
ROOT_ONLY_MOUNTINFO = str(Path(__file__).with_name("root_only.mountinfo"))


def hermetic_from_env() -> mock._patch:
    """Patch ``HuntarrConfig.from_env`` so every config it builds reads ROOT_ONLY_MOUNTINFO.

    The mount table is a constructor-only field, and the web server and CLI build their
    config with from_env(), so tests swap the table in here. While from_env() returns its
    cached config, the patched call returns one patched object, as production would.
    """
    real_from_env = HuntarrConfig.from_env
    last: list[HuntarrConfig] = []

    def from_env() -> HuntarrConfig:
        built = real_from_env()
        if not last or last[0] is not built:
            last[:] = [built, dataclasses.replace(built, mountinfo=ROOT_ONLY_MOUNTINFO)]
        return last[1]

    return mock.patch.object(HuntarrConfig, "from_env", staticmethod(from_env))
