"""Seed the download-bundle registry for tests."""
from __future__ import annotations

from huntarr import downloads
from huntarr.config import HuntarrConfig


def seed_bundles(cfg: HuntarrConfig, bundles: list[dict]) -> None:
    """Replace the registry's bundles with *bundles*."""
    with downloads._registry(cfg) as reg:
        reg[:] = bundles
