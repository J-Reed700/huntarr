"""The Spotify tab's views of the sync cache: playlist tracks grouped by album, saved
albums, liked tracks and followed artists, each row joined with its want and with
its beets ownership, and the owned/missing/wanted/partial filters over them.

Layer 4 — read-only over ``MusicScoutState`` and the cached beets library.
"""
from __future__ import annotations

from typing import Any

from music_scout.core.config import MusicScoutConfig
from music_scout.core.domain import OPEN_STATUSES, norm_artist, spotify_want_key
from music_scout.data.library import library
from music_scout.data.state import MusicScoutState

_PAGE = 100
# Rows read to filter a whole list before paging it.
_FILTER_SAVED_ALBUMS = 5000
_FILTER_LIKED = 20000

Row = dict[str, Any]


def annotate_sp_owned(
    cfg: MusicScoutConfig,
    rows: list[Row],
    album_key: str = "album",
) -> list[Row]:
    """Ownership for Spotify-cache rows, memoized per ``(artist, album, expected)``."""
    lib = library.get_cached_library(cfg)
    if lib is None:
        return rows
    cache: dict[tuple[str, str, int | None], Any] = {}
    for r in rows:
        expected = r.get("album_total") or r.get("total_tracks") or None
        key = (r.get("artist") or "", r.get(album_key) or "", expected)
        if key not in cache:
            cache[key] = lib.lookup_owned(
                key[0],
                key[1],
                expected_tracks=expected,
                min_coverage=cfg.owned_coverage,
            )
        res = cache[key]
        r["owned"] = res.owned
        r["have"] = res.item_count
        r["expected"] = res.expected
        r["beets_album_id"] = res.album_id
    return rows


def _track_key(t: Row) -> str:
    return spotify_want_key(t.get("album_id", ""), t["artist"], t["album"])


def _wanted(row: Row) -> bool:
    return (row.get("want") or {}).get("status") in OPEN_STATUSES


def _with_wants(st: MusicScoutState, tracks: list[Row]) -> None:
    """Each track's want key and its want's status, if it has one."""
    wm = st.want_queries.wants_status_map([_track_key(t) for t in tracks])
    for t in tracks:
        k = _track_key(t)
        t["want_key"] = k
        t["want"] = wm.get(k)


def _liked_flag(t: Row) -> Row:
    t["liked"] = bool(t.pop("liked_gen", 0))
    return t


def filter_rows(rows: list[Row], filt: str) -> list[Row]:
    """The rows a Spotify-tab filter keeps: ``owned``, ``missing`` (neither owned nor
    wanted), ``wanted``, ``partial`` (some tracks owned); any other keeps all."""
    if filt == "owned":
        return [r for r in rows if r.get("owned")]
    if filt == "missing":
        return [r for r in rows if not r.get("owned") and not _wanted(r)]
    if filt == "wanted":
        return [r for r in rows if _wanted(r)]
    if filt == "partial":
        return [r for r in rows if not r.get("owned") and (r.get("have") or 0) > 0]
    return rows


def _page(rows: list[Row], filt: str, offset: int) -> tuple[list[Row], int]:
    rows = filter_rows(rows, filt)
    return rows[offset : offset + _PAGE], len(rows)


def playlist_tracks(cfg: MusicScoutConfig, st: MusicScoutState, playlist_id: str) -> Row | None:
    """A cached playlist: its tracks, its albums (tracks grouped by want key) and a
    summary of what is owned and wanted; None for an unknown playlist."""
    meta = st.spotify.playlist_meta(playlist_id)
    if not meta:
        return None
    tracks = [_liked_flag(dict(r)) for r in st.spotify.sp_playlist_track_rows(playlist_id)]
    _with_wants(st, tracks)
    annotate_sp_owned(cfg, tracks)
    albums: dict[str, Row] = {}
    for t in tracks:
        k = t["want_key"]
        a = albums.setdefault(
            k,
            {
                "key": k,
                "want_key": k,
                "artist": t["artist"],
                "album": t["album"],
                "album_id": t.get("album_id", ""),
                "beets_album_id": t.get("beets_album_id"),
                "year": t.get("year"),
                "album_total": t.get("album_total"),
                "tracks": 0,
                "owned": t.get("owned", False),
                "have": t.get("have", 0),
                "expected": t.get("expected"),
                "want": t["want"],
            },
        )
        a["tracks"] += 1
    summary = {
        "tracks": len(tracks),
        "owned": sum(1 for t in tracks if t.get("owned")),
        "wanted": sum(1 for t in tracks if _wanted(t)),
        "albums": len(albums),
        "albums_owned": sum(1 for a in albums.values() if a.get("owned")),
        "albums_wanted": sum(1 for a in albums.values() if _wanted(a)),
    }
    return {
        "id": playlist_id,
        "name": meta["name"],
        "track_count": meta["track_count"],
        "state": meta["tracks_state"],
        "synced_ts": meta["tracks_synced_ts"],
        "hunt": bool(meta["hunt"]),
        "mirror": bool(meta["mirror"]),
        "tracks": tracks,
        "albums": list(albums.values()),
        "summary": summary,
    }


def saved_albums(
    cfg: MusicScoutConfig, st: MusicScoutState, q: str, sort: str, offset: int, filt: str
) -> tuple[list[Row], int]:
    """A page of saved albums and the total, filtered by ``filt`` when given."""
    if filt:
        rows, total = st.spotify.sp_saved_album_rows(q, sort, _FILTER_SAVED_ALBUMS, 0)
    else:
        rows, total = st.spotify.sp_saved_album_rows(q, sort, _PAGE, offset)
    albums = [dict(r) for r in rows]
    wm = st.want_queries.wants_status_map([a["album_id"] for a in albums])
    annotate_sp_owned(cfg, albums, album_key="name")
    for a in albums:
        a["want_key"] = a["album_id"]
        a["want"] = wm.get(a["album_id"])
    return _page(albums, filt, offset) if filt else (albums, total)


def liked(
    cfg: MusicScoutConfig, st: MusicScoutState, q: str, offset: int, filt: str
) -> tuple[list[Row], int]:
    """A page of liked tracks and the total, filtered by ``filt`` when given."""
    if filt:
        rows, total = st.spotify.sp_liked_rows(q, _FILTER_LIKED, 0)
    else:
        rows, total = st.spotify.sp_liked_rows(q, _PAGE, offset)
    tracks = [{**r, "liked": True} for r in map(dict, rows)]
    _with_wants(st, tracks)
    annotate_sp_owned(cfg, tracks)
    return _page(tracks, filt, offset) if filt else (tracks, total)


def artists_page(
    cfg: MusicScoutConfig,
    st: MusicScoutState,
    q: str,
    *,
    limit: int = 2000,
    offset: int = 0,
) -> tuple[list[Row], int]:
    """Followed Spotify artists page and total matching count."""
    total = st.spotify.sp_artist_count(q)
    rows = st.spotify.sp_artist_rows(q, limit=limit, offset=offset)
    followed = {norm_artist(r["name"]): r["mbid"] for r in st.artists.followed_artists()}
    out = []
    for r in rows:
        n = norm_artist(r["name"])
        out.append(
            {
                "artist_id": r["artist_id"],
                "name": r["name"],
                "genres": r["genres"],
                "music_scout_followed": n in followed,
                "music_scout_mbid": followed.get(n, ""),
            }
        )
    lib = library.get_cached_library(cfg)
    if lib is not None:
        counts = lib.artist_album_counts()
        for o in out:
            o["library_albums"] = counts.get(norm_artist(o["name"]), 0)
    return out, total


def artists(cfg: MusicScoutConfig, st: MusicScoutState, q: str) -> list[Row]:
    """Followed Spotify artists, with whether Music Scout follows each (and its MBID) and,
    with the library available, how many albums of theirs it has."""
    rows, _total = artists_page(cfg, st, q)
    return rows


def album_tracks(st: MusicScoutState, album_id: str) -> list[Row]:
    """The cached tracks of one Spotify album."""
    return [_liked_flag(dict(r)) for r in st.spotify.sp_album_track_rows(album_id)]


__all__ = [
    "album_tracks",
    "annotate_sp_owned",
    "artists",
    "artists_page",
    "filter_rows",
    "liked",
    "playlist_tracks",
    "saved_albums",
]
