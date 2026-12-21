"""Focused state repositories sharing a single ``StateDB`` connection/transaction helper.

Layer 2 — composed by ``MusicScoutState`` in ``music_scout.state``.
"""
from __future__ import annotations

from music_scout.repos.artists import ArtistsRepo
from music_scout.repos.base import StateDB
from music_scout.repos.bundles import BundlesRepo
from music_scout.repos.events import EventsRepo
from music_scout.repos.grabs import GrabsRepo
from music_scout.repos.hunt_queue import HuntQueueRepo
from music_scout.repos.peers import PeersRepo
from music_scout.repos.sources import SourcesRepo
from music_scout.repos.spotify import SpotifyRepo
from music_scout.repos.want_queries import WantQueriesRepo
from music_scout.repos.want_rows import Want
from music_scout.repos.want_status import WantStatusRepo
from music_scout.repos.wants import WantsRepo

__all__ = [
    "ArtistsRepo",
    "BundlesRepo",
    "EventsRepo",
    "GrabsRepo",
    "HuntQueueRepo",
    "PeersRepo",
    "SourcesRepo",
    "SpotifyRepo",
    "StateDB",
    "Want",
    "WantQueriesRepo",
    "WantStatusRepo",
    "WantsRepo",
]
