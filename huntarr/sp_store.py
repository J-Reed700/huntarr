"""Backwards-compatibility shim re-exporting ``SpotifyRepo`` from ``huntarr.repos.spotify``.

Layer 2 — new code should import ``SpotifyRepo`` from ``huntarr.repos`` or access
``state.spotify`` directly.
"""
from __future__ import annotations

from huntarr.repos.spotify import SpotifyRepo

SpotifyStoreMixin = SpotifyRepo

__all__ = ["SpotifyRepo", "SpotifyStoreMixin"]
