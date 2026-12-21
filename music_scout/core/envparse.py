"""Typed, bounded reads of environment variables: a bad value is logged and
the built-in default used, never an exception.

Layer 0 — imports Layer 0 only (domain).
"""
from __future__ import annotations

import logging
import math
from typing import Any

from music_scout.core.domain import env_get

# Warnings name a setting, so they go to the config log operators already watch.
log = logging.getLogger("music_scout.config")

# Yes/no words for boolean settings, matched case-insensitively; env vars and web forms share them.
TRUE_WORDS = frozenset({"1", "true", "yes", "on", "y", "enable", "enabled"})
FALSE_WORDS = frozenset({"0", "false", "no", "off", "n", "disable", "disabled"})


def env_str(name: str, default: str) -> str:
    # Empty or whitespace-only == unset: compose passes `${VAR:-}`
    # placeholders through as "" — use default rather than blanking.
    raw = env_get(name)
    if raw is None:
        return default
    stripped = raw.strip()
    return stripped if stripped else default


def warn_rejected(name: str, raw: str, problem: str, default: Any) -> None:
    log.warning("%s=%r ignored (%s); using the built-in default %r", name, raw, problem, default)


def env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = (env_get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        warn_rejected(name, raw, "not an integer", default)
        return default
    if not minimum <= value <= maximum:
        warn_rejected(name, raw, f"outside {minimum}-{maximum}", default)
        return default
    return value


def env_float(name: str, default: float, minimum: float, maximum: float) -> float:
    raw = (env_get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        warn_rejected(name, raw, "not a number", default)
        return default
    if not (math.isfinite(value) and minimum <= value <= maximum):
        warn_rejected(name, raw, f"outside {minimum}-{maximum}", default)
        return default
    return value


def env_bool(name: str, default: bool) -> bool:
    raw = (env_get(name) or "").strip()
    if not raw:
        return default
    word = raw.lower()
    if word in TRUE_WORDS or word in FALSE_WORDS:
        return word in TRUE_WORDS
    warn_rejected(name, raw, "not a yes/no word", default)
    return default


def env_int_tuple(
    name: str,
    default: tuple[int, ...],
    minimum: int = 0,
    maximum: int = 30 * 86_400,
) -> tuple[int, ...]:
    raw = (env_get(name) or "").strip()
    if not raw:
        return default
    out: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            v = int(part)
        except ValueError:
            warn_rejected(name, raw, f"{part!r} is not an integer", default)
            return default
        if not minimum <= v <= maximum:
            warn_rejected(name, raw, f"{v} is outside {minimum}-{maximum}", default)
            return default
        out.append(v)
    return tuple(out) if out else default


def env_csv(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = (env_get(name) or "").strip()
    if not raw:
        return default
    items = tuple(p.strip() for p in raw.split(",") if p.strip())
    return items if items else default
