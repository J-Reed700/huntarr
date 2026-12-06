"""One factory for a real ``HuntarrConfig`` in tests, in place of hand-built fakes."""
from __future__ import annotations

import dataclasses
import os
from pathlib import Path
from typing import Any
from unittest import mock

from huntarr import config
from huntarr.config import HuntarrConfig
from tests.support.mountinfo import ROOT_ONLY_MOUNTINFO

# The base config's host paths live here, so it never reads the runner's /state,
# /quarantine, beets mounts or Docker socket. Nothing is ever created under it.
_NOWHERE = Path("/nonexistent/huntarr-test")


def make_cfg(**overrides: Any) -> HuntarrConfig:
    """``HuntarrConfig.from_env()`` on an empty environment, then *overrides*.

    Every field not overridden keeps its production default. The host paths point
    at a directory that does not exist, and storage reads ROOT_ONLY_MOUNTINFO. A
    ``state_dir`` override builds the config from that dir, so the fields derived
    from it (``state_db``, ``log_dir``, ``token_file``, ``apply``, its settings)
    follow it unless they are overridden too.
    """
    env = {
        "HUNTARR_STATE_DIR": str(overrides.get("state_dir", _NOWHERE / "state")),
        "HUNTARR_QUARANTINE_DIR": str(_NOWHERE / "quarantine"),
        "HUNTARR_BEETS_AUTOMATION": str(_NOWHERE / "beets-automation"),
        "HUNTARR_BEETS_DB": str(_NOWHERE / "beets" / "musiclibrary.db"),
        "HUNTARR_NAVIDROME_DB": str(_NOWHERE / "navidrome" / "navidrome.db"),
        "HUNTARR_MUSIC_ROOT": str(_NOWHERE / "music"),
        "DOCKER_SOCK": str(_NOWHERE / "docker.sock"),
    }
    with mock.patch.dict(os.environ, env, clear=True):
        config.clear_config_cache()
        base = HuntarrConfig.from_env()
    config.clear_config_cache()
    overrides.setdefault("mountinfo", ROOT_ONLY_MOUNTINFO)
    return dataclasses.replace(base, **overrides)
