"""A pasted link, resolved to what it names: a MusicBrainz release group or artist, a
Spotify playlist (registered for its Hunt/Mirror switches), or a Spotify album or
track, matched to its MusicBrainz release group, or else queued by name.

Layer 4 — over ``mb``, ``spotify``, ``MusicScoutState`` and ``album_requests``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import requests

from music_scout.clients import mb, spotify
from music_scout.core import domain
from music_scout.core.config import MusicScoutConfig
from music_scout.core.refusal import Refusal, Refused
from music_scout.data import blocklist
from music_scout.data.state import MusicScoutState
from music_scout.services import album_requests
from music_scout.services.album_requests import AlbumAsk, Outcome

_MB_RELEASE_GROUP = re.compile(r"musicbrainz\.org/release-group/([0-9a-f-]{36})")
_MB_ARTIST = re.compile(r"musicbrainz\.org/artist/([0-9a-f-]{36})")
_SPOTIFY = re.compile(r"open\.spotify\.com(?:/[a-z-]+)?/(album|track|playlist)/([A-Za-z0-9]+)")


@dataclass(frozen=True)
class Resolution:
    """What a link names. ``kind`` is ``album`` (``album``: a MusicBrainz release group,
    to be annotated with ownership), ``artist`` (``artist``), ``playlist``, ``owned``
    (the library has the album) or ``queued`` (wanted by name); ``detail`` says what
    happened for the last three."""

    kind: str
    album: dict[str, Any] | None = None
    artist: dict[str, str] | None = None
    detail: str = ""
    playlist_id: str | None = None


def resolve(cfg: MusicScoutConfig, url: str) -> Resolution:
    """Resolve ``url``. Raises ``Refused``: ``INVALID`` for a link it does not know
    and for a Spotify album or track link without the Spotify Web API,
    ``blocklist.refusal`` for an album queued by name whose artist is on the
    blocklist, and ``album_requests.musicbrainz``'s refusals when MusicBrainz or
    Spotify fails."""
    m = _MB_RELEASE_GROUP.search(url)
    if m:
        rgid = m.group(1)
        rg = album_requests.musicbrainz(
            lambda: mb.mb_get(f"/release-group/{rgid}", {"inc": "artist-credits"}, cfg=cfg)
        )
        return Resolution("album", album={
            "rgid": rg["id"],
            "album": rg.get("title", ""),
            "artist": mb.credit(rg.get("artist-credit")),
            "year": mb.rg_year(rg),
            "type": rg.get("primary-type") or "",
        })
    m = _MB_ARTIST.search(url)
    if m:
        mbid = m.group(1)
        a = album_requests.musicbrainz(lambda: mb.mb_get(f"/artist/{mbid}", {}, cfg=cfg))
        return Resolution("artist", artist={"id": a["id"], "name": a.get("name", "")})
    m = _SPOTIFY.search(url)
    if m:
        sp_kind, sp_id = m.group(1), m.group(2)
        if sp_kind == "playlist":
            return _register_playlist(cfg, sp_id)
        if not cfg.spotify_api_ready:
            raise Refused(Refusal.INVALID, "connect Spotify to resolve Spotify links")
        return _resolve_spotify_album(cfg, sp_kind, sp_id)
    raise Refused(
        Refusal.INVALID,
        "unrecognized URL — MusicBrainz release-group/artist and"
        " Spotify album/track/playlist links are supported",
    )


def _spotify_client(cfg: MusicScoutConfig) -> spotify.SpotifyClient:
    return spotify.SpotifyClient(
        cfg.spotify_client_id, cfg.spotify_client_secret, cfg.token_file, cfg=cfg
    )


def _spotify_failed(exc: spotify.SpotifyError) -> Refused:
    if isinstance(exc, spotify.SpotifyRateLimitError):
        return album_requests.lookup_busy(f"spotify rate limited: {exc}")
    return Refused(Refusal.UPSTREAM_FAILED, f"spotify: {exc}")


def _register_playlist(cfg: MusicScoutConfig, playlist_id: str) -> Resolution:
    if not cfg.spotify_api_ready:
        return Resolution("playlist", detail="Connect Spotify first, then paste this link again.")
    try:
        with _spotify_client(cfg) as client:
            pl = client.playlist_info(playlist_id)
        with MusicScoutState(cfg.state_db) as st:
            st.spotify.upsert_playlist(pl.id, pl.name, pl.track_count, manual=True)
    except spotify.SpotifyError as exc:
        raise _spotify_failed(exc) from exc
    return Resolution(
        "playlist",
        playlist_id=pl.id,
        detail=(
            f"Playlist “{pl.name}” ({pl.track_count} tracks)"
            " registered — flip Hunt/Mirror in Spotify → Playlists."
        ),
    )


def _resolve_spotify_album(cfg: MusicScoutConfig, sp_kind: str, sp_id: str) -> Resolution:
    """A Spotify album (or a track's album): its MusicBrainz release group if a search
    finds one by the same artist and title, else owned, else wanted by name."""
    try:
        with _spotify_client(cfg) as client:
            sp_album = client.album(sp_id) if sp_kind == "album" else client.track_album(sp_id)
    except spotify.SpotifyError as exc:
        raise _spotify_failed(exc) from exc
    try:
        hits = mb.search("album", f"{sp_album.artist} {sp_album.name}", cfg=cfg)
    except (requests.RequestException, ValueError, mb.MBUnavailable):
        hits = []
    match = next(
        (
            h
            for h in hits
            if domain.norm_artist(h["artist"]) == domain.norm_artist(sp_album.artist)
            and domain.norm_album(h["album"]) == domain.norm_album(sp_album.name)
        ),
        None,
    )
    if match:
        return Resolution("album", album=match)
    total = sp_album.total_tracks or None
    have = album_requests.already_have(cfg, sp_album.artist, sp_album.name, total=total)
    if have:
        return Resolution("owned", detail=(
            f"Already in your library: {sp_album.artist} — {sp_album.name}"
            f" ({have.item_count}/{have.expected} tracks). Nothing queued."
        ))
    ask = AlbumAsk(
        domain.manual_key(sp_album.artist, sp_album.name),
        sp_album.artist,
        sp_album.name,
        sp_album.year,
        total,
    )
    with MusicScoutState(cfg.state_db) as st:
        # Owned was asked above, so a link to an owned album by a blocked artist
        # answers owned.
        res = album_requests.request_album(cfg, st, ask, source="manual", note="", force=True)
        if res.outcome is Outcome.BLOCKED:
            raise blocklist.refusal(sp_album.artist)
        # Logged whether the album was added or wanted already.
        st.events.log_event(
            "request", sp_album.artist, sp_album.name, "spotify url, no MB match — free-text want"
        )
    return Resolution("queued", detail=(
        f"No MusicBrainz match for {sp_album.artist} — {sp_album.name};"
        " queued as a free-text want instead."
    ))


__all__ = ["Resolution", "resolve"]
