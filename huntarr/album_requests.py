"""A user's album request: refused for an artist on the blocklist, skipped when the
album is already owned (unless forced), otherwise wanted, a closed want resurrected,
with a request event; an album asked for by release group gets its track count
backfilled from MusicBrainz.

Layer 4 — over ``HuntarrState``, the cached beets owned-oracle and ``count_backfill``.
"""
from __future__ import annotations

import enum
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, TypeVar

import requests

from huntarr import blocklist, count_backfill, domain, library, mb
from huntarr.config import HuntarrConfig
from huntarr.library import OwnedResult
from huntarr.state import HuntarrState

T = TypeVar("T")

# What the Spotify tab may file a pick under, besides a user's request.
_SPOTIFY_PICK_SOURCES = ("saved_albums", "liked")
# Release-group types a discography request asks for unless told otherwise.
_DISCOGRAPHY_TYPES = frozenset({"album", "ep"})


class ArtistBlocked(Exception):
    """The artist is on the import blocklist."""


class LookupFailed(Exception):
    """An upstream lookup a request needs failed; ``busy`` when it is worth retrying
    shortly (the service is rate limiting or busy)."""

    def __init__(self, message: str, *, busy: bool = False) -> None:
        super().__init__(message)
        self.busy = busy


def musicbrainz(fetch: Callable[[], T]) -> T:
    """``fetch`` from MusicBrainz, its failure a ``LookupFailed``."""
    try:
        return fetch()
    except mb.MBUnavailable as exc:
        raise LookupFailed("MusicBrainz is busy", busy=True) from exc
    except (requests.RequestException, ValueError) as exc:
        raise LookupFailed(f"musicbrainz: {exc}") from exc


def already_have(
    cfg: HuntarrConfig,
    artist: str,
    album: str,
    *,
    rgid: str | None = None,
    total: int | None = None,
) -> OwnedResult | None:
    """The owned gate: the beets album that already satisfies a request, or None. Fails
    OPEN when the library is unavailable."""
    lib = library.get_cached_library(cfg)
    if lib is None:
        return None
    return lib.already_have(
        artist,
        album,
        rgid=rgid,
        expected_tracks=total,
        min_coverage=cfg.owned_coverage,
    )


@dataclass(frozen=True)
class AlbumAsk:
    """One album a user asks for, under its want ``key``."""

    key: str
    artist: str
    album: str
    year: int = 0
    tracks: int | None = None
    rgid: str | None = None   # the release group, when asked for by one


class Outcome(enum.Enum):
    BLOCKED = "blocked"   # the artist is on the blocklist: nothing written
    OWNED = "owned"       # the library has it: nothing written
    ADDED = "added"       # the album entered the queue
    KEPT = "kept"         # it was wanted already, and stays as it was


@dataclass(frozen=True)
class RequestResult:
    outcome: Outcome
    have: OwnedResult | None = None   # the owned album, when OWNED

    @property
    def added(self) -> bool:
        return self.outcome is Outcome.ADDED


def request_album(
    cfg: HuntarrConfig,
    st: HuntarrState,
    ask: AlbumAsk,
    *,
    source: str,
    note: str,
    force: bool = False,
    count_tracks: bool = True,
) -> RequestResult:
    """Want ``ask`` for ``source``, resurrecting a closed want for it. ``force`` skips the
    owned gate; ``note`` is the request event's detail, logged when the album is added;
    ``count_tracks`` backfills an added release group's track count."""
    if blocklist.is_blocked(ask.artist, cfg):
        return RequestResult(Outcome.BLOCKED)
    if not force:
        have = already_have(cfg, ask.artist, ask.album, rgid=ask.rgid, total=ask.tracks)
        if have:
            return RequestResult(Outcome.OWNED, have)
    if not st.upsert_want(
        ask.key, ask.artist, ask.album, ask.year, ask.tracks, source, resurrect=True, cfg=cfg
    ):
        return RequestResult(Outcome.KEPT)
    if note:
        st.log_event("request", ask.artist, ask.album, note)
    if count_tracks and ask.rgid:
        count_backfill.submit(cfg, [(ask.key, ask.rgid)])
    return RequestResult(Outcome.ADDED)


@dataclass
class RequestTally:
    """What came of a batch of requests."""

    added: int = 0
    blocked: int = 0
    owned: list[tuple[AlbumAsk, OwnedResult]] = field(default_factory=list)


def request_albums(
    cfg: HuntarrConfig,
    st: HuntarrState,
    asks: Iterable[AlbumAsk],
    *,
    source: str,
    note: str,
    force: bool = False,
    count_tracks: bool = True,
) -> RequestTally:
    """``request_album`` for each of ``asks``, tallied."""
    tally = RequestTally()
    for ask in asks:
        res = request_album(
            cfg, st, ask, source=source, note=note, force=force, count_tracks=count_tracks
        )
        if res.outcome is Outcome.BLOCKED:
            tally.blocked += 1
        elif res.outcome is Outcome.OWNED and res.have is not None:
            tally.owned.append((ask, res.have))
        elif res.added:
            tally.added += 1
    return tally


def discography_asks(
    artist: str, release_groups: list[dict[str, Any]], types: set[str] | None
) -> list[AlbumAsk]:
    """The release groups of ``artist`` a discography request asks for: those of
    ``types`` (albums and EPs when not given; every type when empty), never a
    compilation, live album or other secondary type."""
    wanted = _DISCOGRAPHY_TYPES if types is None else types
    return [
        AlbumAsk(domain.request_key(rg["rgid"]), artist, rg["album"], rg["year"], rgid=rg["rgid"])
        for rg in release_groups
        if not (wanted and (rg.get("type") or "album").lower() not in wanted)
        and not rg.get("secondary")
    ]


@dataclass(frozen=True)
class DiscographyResult:
    added: int          # albums that entered the queue
    total: int          # release groups the artist has
    skipped_owned: int  # albums the library has


def request_discography(
    cfg: HuntarrConfig,
    st: HuntarrState,
    artist_id: str,
    artist: str,
    types: set[str] | None,
    *,
    force: bool = False,
) -> DiscographyResult:
    """Request the albums of a MusicBrainz artist (``discography_asks``). Raises
    ``ArtistBlocked`` before any lookup for an artist on the blocklist, and
    ``LookupFailed`` when MusicBrainz fails."""
    if blocklist.is_blocked(artist, cfg):
        raise ArtistBlocked(artist)
    release_groups = musicbrainz(lambda: mb.artist_release_groups(artist_id, cfg=cfg))
    tally = request_albums(
        cfg,
        st,
        discography_asks(artist, release_groups, types),
        source="request",
        note="",
        force=force,
        count_tracks=False,
    )
    return DiscographyResult(tally.added, len(release_groups), len(tally.owned))


def spotify_pick_source(raw: str) -> str:
    """The source a pick from the Spotify tab is filed under. A pick from a playlist
    view is the user's request, named for the playlist; the playlist itself wants only
    what its sync links by id."""
    if raw.startswith("playlist:"):
        return "request:" + raw.removeprefix("playlist:")
    return raw if raw in _SPOTIFY_PICK_SOURCES else "request"


__all__ = [
    "AlbumAsk",
    "ArtistBlocked",
    "DiscographyResult",
    "LookupFailed",
    "Outcome",
    "RequestResult",
    "RequestTally",
    "already_have",
    "discography_asks",
    "musicbrainz",
    "request_album",
    "request_albums",
    "request_discography",
    "spotify_pick_source",
]
