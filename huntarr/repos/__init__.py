"""Focused state repositories sharing a single ``StateDB`` connection/transaction helper.

Layer 2 — composed by ``HuntarrState`` in ``huntarr.state``.
"""
from __future__ import annotations

from huntarr.repos.artists import ArtistsRepo
from huntarr.repos.base import StateDB
from huntarr.repos.bundles import BundlesRepo
from huntarr.repos.events import EventsRepo
from huntarr.repos.peers import PeersRepo
from huntarr.repos.sources import SourcesRepo
from huntarr.repos.spotify import SpotifyRepo
from huntarr.repos.wants import Want, WantsRepo

__all__ = [
    "ArtistsRepo",
    "BundlesRepo",
    "EventsRepo",
    "PeersRepo",
    "SourcesRepo",
    "SpotifyRepo",
    "StateDB",
    "Want",
    "WantsRepo",
]
