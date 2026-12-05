"""Huntarr state DB facade — composes focused repositories over a shared ``StateDB``.

Layer 2 — delegates wants, peer reputation, followed artists/calendar/canon,
events/passes/meta, and Spotify cache persistence to ``huntarr.repos.*`` while
preserving the full ``HuntarrState`` API for callers and tests. Operations that span
repositories (following an artist and its release wants) are defined here.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from huntarr.repos import (
    ARTIST_SOURCE_KINDS,
    ArtistsRepo,
    EventsRepo,
    PeersRepo,
    SpotifyRepo,
    StateDB,
    Want,
    WantsRepo,
)


class HuntarrState:
    """Thin facade composing the five domain repositories over one ``StateDB``."""

    def __init__(self, db_path: Path) -> None:
        self.db = StateDB(db_path)
        self.events_repo = EventsRepo(self.db)
        self.wants = WantsRepo(self.db, self.events_repo, owner=self)
        self.peers = PeersRepo(self.db)
        self.artists = ArtistsRepo(self.db)
        self.spotify = SpotifyRepo(self.db)
        self._repos: tuple[Any, ...] = (
            self.wants,
            self.peers,
            self.artists,
            self.events_repo,
            self.spotify,
        )

    @property
    def _conn(self) -> sqlite3.Connection:
        return self.db.conn

    def __enter__(self) -> "HuntarrState":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def transaction(self) -> AbstractContextManager[None]:
        return self.db.transaction()

    def close(self) -> None:
        self.db.close()

    def follow_artist(self, mbid: str, name: str) -> bool:
        """Follow an artist; release wants its unfollow parked return to the queue."""
        with self.db.transaction():
            added = self.artists.follow_artist(mbid, name)
            if added:
                for kind in ARTIST_SOURCE_KINDS:
                    self.wants.resume_source(kind, mbid)
        return added

    def unfollow_artist(self, mbid: str) -> bool:
        """Unfollow an artist and park its release wants that no other active source
        still wants (ACQ-10)."""
        with self.db.transaction():
            removed = self.artists.unfollow_artist(mbid)
            for kind in ARTIST_SOURCE_KINDS:
                self.wants.park_source(kind, mbid)
        return removed

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        for repo in self._repos:
            attr = getattr(repo, name, None)
            if attr is not None:
                return attr
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")


__all__ = [
    "ArtistsRepo",
    "EventsRepo",
    "HuntarrState",
    "PeersRepo",
    "SpotifyRepo",
    "StateDB",
    "Want",
    "WantsRepo",
]
