"""Music Scout state DB — composes the focused repositories over one shared ``StateDB``.

Layer 2 — holds the wants, grab claims, hunt queue, want status transitions, want
queries, want sources, peer reputation, followed artists/calendar/canon,
events/passes/meta, Spotify cache and bundles repositories (``music_scout.repos.*``).
Callers name the repo they use, e.g. ``state.wants.upsert_want(...)``; the state
itself owns only the connection's lifetime and transactions.
"""
from __future__ import annotations

from contextlib import AbstractContextManager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sqlite3

from music_scout.data.repos import (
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


class MusicScoutState:
    """The domain repositories over one ``StateDB``, with its transaction and close."""

    def __init__(self, db_path: Path) -> None:
        self.db = StateDB(db_path)
        self.events = EventsRepo(self.db)
        self.sources = SourcesRepo(self.db)
        self.wants = WantsRepo(self.db, self.events, self.sources)
        self.grabs = GrabsRepo(self.db, self.events, self.sources)
        self.hunt_queue = HuntQueueRepo(self.db)
        self.want_status = WantStatusRepo(self.db, self.events, self.sources)
        self.want_queries = WantQueriesRepo(self.db)
        self.peers = PeersRepo(self.db)
        self.artists = ArtistsRepo(self.db)
        self.spotify = SpotifyRepo(self.db)
        self.bundles = BundlesRepo(self.db)

    @property
    def _conn(self) -> sqlite3.Connection:
        # Legacy compatibility for unit-test DB fixture setup; production
        # code uses the typed repositories on MusicScoutState instead.
        return self.db.conn

    def __enter__(self) -> MusicScoutState:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def transaction(self) -> AbstractContextManager[None]:
        return self.db.transaction()

    def close(self) -> None:
        self.db.close()


__all__ = [
    "ArtistsRepo",
    "EventsRepo",
    "MusicScoutState",
    "PeersRepo",
    "SourcesRepo",
    "SpotifyRepo",
    "StateDB",
    "Want",
    "WantsRepo",
]
