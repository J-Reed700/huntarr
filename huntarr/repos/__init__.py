"""Focused state repositories sharing a single ``StateDB`` connection/transaction helper.

Layer 2 — composed by ``HuntarrState`` in ``huntarr.state``.
"""
from __future__ import annotations

from huntarr.repos.artists import ArtistsRepo
from huntarr.repos.base import StateDB
from huntarr.repos.bundles import BundlesRepo
from huntarr.repos.events import EventsRepo
from huntarr.repos.grabs import GrabsRepo
from huntarr.repos.hunt_queue import HuntQueueRepo
from huntarr.repos.peers import PeersRepo
from huntarr.repos.sources import SourcesRepo
from huntarr.repos.spotify import SpotifyRepo
from huntarr.repos.want_queries import WantQueriesRepo
from huntarr.repos.want_rows import Want
from huntarr.repos.want_status import WantStatusRepo
from huntarr.repos.wants import WantsRepo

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
