"""The library catalogue as Music Scout shows it: beets reads joined with
Music Scout's own state.

``libquery`` answers from beets alone; this module adds what Music Scout knows
about the same albums and artists — the wants open on an album, whether an
artist is followed or blocked — and turns the music-scout-side artist filters
(followed, blocked and their opposites) into the names beets should match.

Layer 2.
"""
from __future__ import annotations

from typing import Any

from music_scout.core import domain
from music_scout.core.config import MusicScoutConfig
from music_scout.data import blocklist
from music_scout.data.library.libquery import facade as libquery
from music_scout.data.state import MusicScoutState

# Artist filters Music Scout answers, not beets.
_MUSIC_SCOUT_ARTIST_FLAGS = {"followed", "unfollowed", "blocked", "unblocked"}


def backend_info(cfg: MusicScoutConfig) -> dict[str, Any]:
    caps = libquery.capabilities(cfg)
    return {
        "active": caps.to_dict(),
        "available": list(libquery.available_backends()),
    }


def supports_mutations(cfg: MusicScoutConfig) -> tuple[bool, str]:
    caps = libquery.capabilities(cfg)
    return bool(caps.supports_mutations), caps.name


def overview(cfg: MusicScoutConfig) -> dict[str, Any]:
    return libquery.overview(cfg)


def _attach_wants(
    cfg: MusicScoutConfig,
    rows: list[dict],
    *,
    state: MusicScoutState | None = None,
) -> None:
    if not rows:
        return
    keys: list[str] = []
    for r in rows:
        keys += [
            domain.library_want_key("gapfill", cfg.library_backend, r["id"]),
            domain.library_want_key("upgrade", cfg.library_backend, r["id"]),
        ]
        if r.get("rgid"):
            keys.append(domain.request_key(r["rgid"]))
    if state is not None:
        wm = state.want_queries.wants_status_map(keys)
    else:
        with MusicScoutState(cfg.state_db) as st:
            wm = st.want_queries.wants_status_map(keys)
    for r in rows:
        r["wants"] = {
            k: v
            for k, v in (
                ("gapfill", wm.get(domain.library_want_key("gapfill", cfg.library_backend, r["id"]))),
                ("upgrade", wm.get(domain.library_want_key("upgrade", cfg.library_backend, r["id"]))),
                ("request", wm.get(domain.request_key(r["rgid"])) if r.get("rgid") else None),
            )
            if v
        }


def albums(cfg: MusicScoutConfig, **query: Any) -> dict[str, Any]:
    """A page of albums (``libquery.albums``), each with its open wants."""
    res = libquery.albums(cfg, **query)
    _attach_wants(cfg, res["albums"])
    return res


def album_ids(cfg: MusicScoutConfig, *, cap: int, **filters: Any) -> dict[str, Any]:
    return libquery.album_ids(cfg, cap=cap, **filters)


def album_groups(cfg: MusicScoutConfig, *, by: str, limit: int, **filters: Any) -> dict[str, Any]:
    return libquery.album_groups(cfg, by=by, limit=limit, **filters)


def album(cfg: MusicScoutConfig, album_id: int) -> dict[str, Any] | None:
    """One album (``libquery.album``) with its open wants."""
    res = libquery.album(cfg, album_id)
    if res:
        _attach_wants(cfg, [res])
    return res


def _resolve_artist_filters(
    cfg: MusicScoutConfig,
    filt: str,
    **filters: Any,
) -> tuple[dict[str, Any], dict[str, str] | None, blocklist.BlocklistSnapshot | None]:
    """Resolve music-scout-side filters (`followed`/`blocked`) using normalized matching
    so filtered results match the displayed badges, returning any loaded state to reuse."""
    parts = [f.strip() for f in filt.split(",") if f.strip()]
    names_in: list[str] | None = None
    names_not_in: list[str] | None = None
    followed_map: dict[str, str] | None = None
    snap: blocklist.BlocklistSnapshot | None = None
    if any(f in _MUSIC_SCOUT_ARTIST_FLAGS for f in parts):
        with MusicScoutState(cfg.state_db) as st:
            followed_map = {r["name"].casefold(): r["mbid"] for r in st.artists.followed_artists()}
        snap = blocklist.snapshot(cfg)
        all_names = [
            a["name"]
            for a in libquery.artist_names(cfg, cap=50000)["artists"]
        ]
        matched_followed = [n for n in all_names if n.casefold() in followed_map]
        matched_blocked = [n for n in all_names if domain.blocklist_norm(n) in snap.keys]

        if "followed" in parts:
            names_in = matched_followed
        if "blocked" in parts:
            if names_in is None:
                names_in = matched_blocked
            else:
                bset = set(matched_blocked)
                names_in = [n for n in names_in if n in bset]
        excl: list[str] = []
        if "unfollowed" in parts:
            excl.extend(matched_followed)
        if "unblocked" in parts:
            excl.extend(matched_blocked)
        names_not_in = excl or None
        parts = [f for f in parts if f not in _MUSIC_SCOUT_ARTIST_FLAGS]
    resolved = {
        **filters,
        "filt": ",".join(parts),
        "names_in": names_in,
        "names_not_in": names_not_in,
    }
    return resolved, followed_map, snap


def _artist_filters(cfg: MusicScoutConfig, filt: str, **filters: Any) -> dict[str, Any]:
    resolved, _followed, _snap = _resolve_artist_filters(cfg, filt, **filters)
    return resolved


def artists(cfg: MusicScoutConfig, *, offset: int, limit: int, sort: str, filt: str = "",
            **filters: Any) -> dict[str, Any]:
    """A page of artists, each marked followed and blocked or not."""
    resolved, followed, snap = _resolve_artist_filters(cfg, filt, **filters)
    res = libquery.artists(cfg, offset=offset, limit=limit, sort=sort, **resolved)
    if not res["artists"]:
        return res
    if followed is None:
        with MusicScoutState(cfg.state_db) as st:
            followed = {r["name"].casefold(): r["mbid"] for r in st.artists.followed_artists()}
    if snap is not None:
        blocked = {r["name"] for r in res["artists"] if domain.blocklist_norm(r["name"]) in snap.keys}
    else:
        blocked = blocklist.blocked_set([r["name"] for r in res["artists"]], cfg)
    for r in res["artists"]:
        r["followed"] = r["name"].casefold() in followed
        r["followed_mbid"] = followed.get(r["name"].casefold(), "")
        r["blocked"] = r["name"] in blocked
    return res


def artist_names(cfg: MusicScoutConfig, *, cap: int, filt: str = "", **filters: Any) -> dict[str, Any]:
    return libquery.artist_names(cfg, cap=cap, **_artist_filters(cfg, filt, **filters))


def artist_groups(cfg: MusicScoutConfig, *, by: str, limit: int, filt: str = "",
                  **filters: Any) -> dict[str, Any]:
    return libquery.artist_groups(cfg, by=by, limit=limit, **_artist_filters(cfg, filt, **filters))


def artist(cfg: MusicScoutConfig, name: str) -> dict[str, Any] | None:
    """One artist's albums (``libquery.artist``) with their open wants, the
    artist's follow, open wants count and whether it is blocked."""
    res = libquery.artist(cfg, name)
    if not res:
        return None
    with MusicScoutState(cfg.state_db) as st:
        _attach_wants(cfg, res["albums"], state=st)
        f = next(
            (
                dict(r)
                for r in st.artists.followed_artists()
                if r["name"].casefold() == name.casefold()
            ),
            None,
        )
        res["open_wants"] = st.want_queries.open_wants_count_for_artists([name])
    res["followed"] = f
    res["blocked"] = blocklist.is_blocked(name, cfg)
    return res


def tracks(cfg: MusicScoutConfig, *, sort: str, offset: int, limit: int, **filters: Any) -> dict[str, Any]:
    return libquery.tracks(cfg, sort=sort, offset=offset, limit=limit, **filters)


def track_ids(cfg: MusicScoutConfig, *, cap: int, **filters: Any) -> dict[str, Any]:
    return libquery.track_ids(cfg, cap=cap, **filters)


def track_groups(cfg: MusicScoutConfig, *, by: str, limit: int, **filters: Any) -> dict[str, Any]:
    return libquery.track_groups(cfg, by=by, limit=limit, **filters)


def duplicates(
    cfg: MusicScoutConfig, *, q: str, scope: str, offset: int, limit: int, sort: str
) -> dict[str, Any]:
    return libquery.duplicates(cfg, q=q, scope=scope, offset=offset, limit=limit, sort=sort)


def junk(cfg: MusicScoutConfig) -> dict[str, Any]:
    return libquery.junk(cfg)


def track(cfg: MusicScoutConfig, track_id: int) -> dict[str, Any] | None:
    return libquery.track(cfg, track_id)


def genres_and_types(cfg: MusicScoutConfig, *, limit: int) -> dict[str, Any]:
    return {
        "genres": libquery.genres(cfg, limit),
        "types": libquery.albumtypes(cfg),
    }


__all__ = [
    "album",
    "album_groups",
    "album_ids",
    "albums",
    "artist",
    "artist_groups",
    "artist_names",
    "artists",
    "backend_info",
    "duplicates",
    "genres_and_types",
    "junk",
    "overview",
    "supports_mutations",
    "track",
    "track_groups",
    "track_ids",
    "tracks",
]
