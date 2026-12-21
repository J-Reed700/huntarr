"""Persist the settings the web UI edits: the ``UI_TUNABLE`` overrides in
``settings.json`` and the live apply-mode switch ``apply_override``.
``MusicScoutConfig.from_env()`` reads both back.

Layer 0 — imports Layer 0 only (config, domain, lock).
"""
from __future__ import annotations

import logging
import threading
from typing import Any

from music_scout.core import lock
from music_scout.core.config import (
    APPLY_OVERRIDE_FILE,
    SETTINGS_FILE,
    MusicScoutConfig,
    clear_config_cache,
    parse_tunable,
)
from music_scout.core.domain import atomic_write_json, atomic_write_text, read_json_dict

log = logging.getLogger("music_scout.config")

_WRITE_LOCK = threading.Lock()


def save_tunables(cfg: MusicScoutConfig, patch: dict[str, Any]) -> dict[str, int | bool]:
    """Validate *patch* against ``UI_TUNABLE`` and atomically persist to
    ``settings.json``. Returns the dict of keys actually applied."""
    target = cfg.state_dir / SETTINGS_FILE
    with _WRITE_LOCK, lock.hold(cfg.state_dir / "settings.lock", blocking=True):
        current = read_json_dict(target)
        applied: dict[str, int | bool] = {}
        for key, raw in patch.items():
            if key not in MusicScoutConfig.UI_TUNABLE:
                continue
            try:
                val = parse_tunable(key, raw)
            except ValueError as exc:
                log.warning("ignoring invalid tunable %s: %s", key, exc)
                continue
            current[key] = applied[key] = val
        if applied:
            atomic_write_json(target, current, indent=2)
            clear_config_cache()
        return applied


def save_apply_override(cfg: MusicScoutConfig, enabled: bool) -> None:
    """Atomically write ``apply_override`` ('1' or '0')."""
    target = cfg.state_dir / APPLY_OVERRIDE_FILE
    with _WRITE_LOCK:
        atomic_write_text(target, "1" if enabled else "0")
        clear_config_cache()
