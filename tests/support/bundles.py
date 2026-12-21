"""Seed the download-bundle registry for tests."""
from __future__ import annotations

from music_scout.core.config import MusicScoutConfig
from music_scout.services import downloads


def seed_bundles(cfg: MusicScoutConfig, bundles: list[dict]) -> None:
    """Replace the registry's bundles with *bundles*."""
    with downloads._registry(cfg) as reg:
        reg[:] = bundles
