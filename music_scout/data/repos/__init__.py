"""Focused state repositories sharing a single ``StateDB`` connection/transaction helper.

Layer 2 — composed by ``MusicScoutState`` in ``music_scout.state``.
"""
from __future__ import annotations

from music_scout.data.repos.artists import ArtistsRepo
from music_scout.data.repos.base import StateDB
from music_scout.data.repos.bundles import BundlesRepo
from music_scout.data.repos.events import EventsRepo
from music_scout.data.repos.grabs import GrabsRepo
from music_scout.data.repos.hunt_queue import HuntQueueRepo
from music_scout.data.repos.peers import PeersRepo
from music_scout.data.repos.sources import SourcesRepo
from music_scout.data.repos.spotify import SpotifyRepo
from music_scout.data.repos.want_queries import WantQueriesRepo
from music_scout.data.repos.want_rows import Want
from music_scout.data.repos.want_status import WantStatusRepo
from music_scout.data.repos.wants import WantsRepo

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
