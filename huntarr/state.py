"""Huntarr state DB facade — composes focused repositories over a shared ``StateDB``.

Layer 2 — delegates wants, grab claims, the hunt queue, want status transitions,
want queries, want sources, peer reputation, followed artists/calendar/canon,
events/passes/meta, and Spotify cache persistence to ``huntarr.repos.*`` while
preserving the full ``HuntarrState`` API for callers and tests.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from huntarr.repos import (
    ArtistsRepo,
    BundlesRepo,
    EventsRepo,
    GrabsRepo,
    HuntQueueRepo,
    PeersRepo,
    SourcesRepo,
    SpotifyRepo,
    StateDB,
    Want,
    WantQueriesRepo,
    WantsRepo,
    WantStatusRepo,
)


class HuntarrState:
    """Thin facade composing the domain repositories over one ``StateDB``."""

    def __init__(self, db_path: Path) -> None:
        self.db = StateDB(db_path)
        self.events_repo = EventsRepo(self.db)
        self.sources = SourcesRepo(self.db)
        self.wants = WantsRepo(self.db, self.events_repo, self.sources, owner=self)
        self.grabs = GrabsRepo(self.db, self.events_repo, self.sources)
        self.hunt_queue = HuntQueueRepo(self.db)
        self.want_status = WantStatusRepo(self.db, self.events_repo, self.sources)
        self.want_queries = WantQueriesRepo(self.db)
        self.peers = PeersRepo(self.db)
        self.artists = ArtistsRepo(self.db)
        self.spotify = SpotifyRepo(self.db)
        # Reached directly, not through the facade below.
        self.bundles = BundlesRepo(self.db)
        self._repos: tuple[Any, ...] = (
            self.wants,
            self.grabs,
            self.hunt_queue,
            self.want_status,
            self.want_queries,
            self.sources,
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
    "SourcesRepo",
    "SpotifyRepo",
    "StateDB",
    "Want",
    "WantsRepo",
]
