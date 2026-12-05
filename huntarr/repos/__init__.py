"""Focused state repositories sharing a single ``StateDB`` connection/transaction helper.

Layer 2 — composed by ``HuntarrState`` in ``huntarr.state``.
"""
from __future__ import annotations

from huntarr.repos.artists import ArtistsRepo
from huntarr.repos.base import StateDB
from huntarr.repos.events import EventsRepo
from huntarr.repos.peers import PeersRepo
from huntarr.repos.spotify import SpotifyRepo
from huntarr.repos.wants import ARTIST_SOURCE_KINDS, Want, WantsRepo

__all__ = [
    "ARTIST_SOURCE_KINDS",
    "ArtistsRepo",
    "EventsRepo",
    "PeersRepo",
    "SpotifyRepo",
    "StateDB",
    "Want",
    "WantsRepo",
]
