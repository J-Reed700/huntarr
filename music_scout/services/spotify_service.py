"""Spotify web/app workflow orchestration (Layer 4).

Coordinates UI-initiated playlist toggles, Spotify track/mirror starts,
Spotify album pick requests, and Spotify/URL resolution without HTTP coupling.
"""
from __future__ import annotations

import logging
from typing import Any

from music_scout.core.config import MusicScoutConfig
from music_scout.core.domain import spotify_want_key
from music_scout.data.state import MusicScoutState
from music_scout.services import album_requests, link_resolver, playlist_sync, spsync
from music_scout.services.album_requests import AlbumAsk

log = logging.getLogger(__name__)


def toggle_playlist_and_sync(
    cfg: MusicScoutConfig,
    pid: str,
    field: str,
    value: bool,
) -> dict[str, Any] | None:
    """Toggle ``hunt`` or ``mirror`` on *pid* and trigger background sync or mirror."""
    with MusicScoutState(cfg.state_db) as st:
        meta = st.spotify.playlist_meta(pid)
        toggled = spsync.toggle_playlist(cfg, st, pid, field, value)
    if toggled is None:
        return None

    name, moved, added = toggled.name, toggled.moved, toggled.added
    sync_status: str | None = None
    mirror_started = False
    needs_track_sync = meta is not None and (
        meta["tracks_state"] != "ok" or not meta["tracks_synced_ts"]
    )
    if value and cfg.spotify_configured and needs_track_sync:
        started, _cool = spsync.start_ui_sync(cfg, "playlist", pid, reset=False)
        if started is spsync.SyncStart.STARTED:
            sync_status = "started"
        elif started in (spsync.SyncStart.RUNNING, spsync.SyncStart.RESET_REFUSED):
            sync_status = "running"
        elif started is spsync.SyncStart.COOLDOWN:
            sync_status = "cooldown"
    elif (
        field == "mirror"
        and value
        and not needs_track_sync
        and cfg.navidrome_user
        and cfg.sync_playlists
    ):
        try:
            mirror_started = playlist_sync.start_mirror_playlist(cfg, pid)
        except Exception as exc:  # noqa: BLE001
            log.warning("on-demand playlist mirror trigger failed for %s: %s", pid, exc)

    log.info(
        "playlist %r %s=%s (%d wants moved, %d new)",
        name,
        field,
        value,
        moved,
        added,
    )
    return {
        "name": name,
        "moved": moved,
        "added": added,
        "sync": sync_status,
        "sync_started": sync_status == "started",
        "mirror_started": mirror_started,
        "request_pass": bool(field == "hunt" and value),
    }


def request_spotify_items(
    cfg: MusicScoutConfig,
    items: list[Any],
    *,
    source_raw: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Build AlbumAsk entries from Spotify UI payloads and enqueue missing wants."""
    asks: list[AlbumAsk] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        artist = str(it.get("artist", "")).strip()
        album = str(it.get("album", "")).strip()
        if not artist or not album:
            continue
        try:
            total = max(0, int(it.get("album_total") or it.get("total_tracks") or 0)) or None
        except (TypeError, ValueError):
            total = None
        try:
            year = max(0, int(it.get("year") or 0))
        except (TypeError, ValueError):
            year = 0
        key = spotify_want_key(str(it.get("album_id", "")).strip(), artist, album)
        asks.append(AlbumAsk(key, artist, album, year, total))

    with MusicScoutState(cfg.state_db) as st:
        tally = album_requests.request_albums(
            cfg,
            st,
            asks,
            source=album_requests.spotify_pick_source(source_raw),
            note="spotify pick via ui",
            force=force,
        )

    skipped_rows = [
        {
            "artist": ask.artist,
            "album": ask.album,
            "have": have.item_count,
            "expected": have.expected,
        }
        for ask, have in tally.owned
    ]
    log.info(
        "spotify pick: %d/%d album(s) requested, %d already owned",
        tally.added,
        len(items),
        len(skipped_rows),
    )
    return {
        "added": tally.added,
        "skipped_owned": len(skipped_rows),
        "skipped_blocked": tally.blocked,
        "skipped": skipped_rows[:20],
    }


def resolve_and_sync_url(cfg: MusicScoutConfig, raw_url: str) -> dict[str, Any]:
    """Resolve an album, artist, or playlist URL and kick off playlist track sync."""
    res = link_resolver.resolve(cfg, raw_url)
    if res.album is not None:
        return {"kind": "album", "album": res.album, "artist": None, "request_pass": False}
    if res.artist is not None:
        return {"kind": "artist", "album": None, "artist": res.artist, "request_pass": False}

    payload: dict[str, Any] = {
        "kind": res.kind,
        "detail": res.detail,
        "album": None,
        "artist": None,
        "request_pass": res.kind == "queued",
    }
    if res.kind == "playlist" and res.playlist_id:
        sync_started = False
        if cfg.spotify_configured:
            started, _cool = spsync.start_ui_sync(cfg, "playlist", res.playlist_id, reset=False)
            sync_started = started is spsync.SyncStart.STARTED
        payload["playlist_id"] = res.playlist_id
        payload["sync_started"] = sync_started
    return payload


def mirror_after_playlist_sync(
    cfg: MusicScoutConfig,
    state: MusicScoutState,
    playlist_id: str,
    budget_s: float,
) -> None:
    """Mirror a playlist to Navidrome right after syncing its Spotify tracks."""
    playlist_sync.mirror_one_playlist(
        cfg,
        playlist_id,
        spotify=spsync.CachedSpotify(state),
        state=state,
        apply=cfg.apply,
        budget_s=budget_s,
    )


spsync.register_playlist_synced_hook(mirror_after_playlist_sync)


__all__ = [
    "mirror_after_playlist_sync",
    "request_spotify_items",
    "resolve_and_sync_url",
    "toggle_playlist_and_sync",
]
