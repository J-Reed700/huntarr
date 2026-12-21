"""Removal plans: what a library removal would touch, before anything runs.

A plan is a read-only walk of musiclibrary.db (libquery) that tells the UI
exactly what a removal would remove, with a fingerprint the apply call must
echo back (no "the list changed under me" surprises). It also names the
wants a removal parks and the label its job and events carry, and the
preview adds what the UI shows beside it: the open wants and follows the
removal ends, and whether the beets container can run it now.

Layer 2.
"""
from __future__ import annotations

import sqlite3

from music_scout.core import domain
from music_scout.core.config import MusicScoutConfig
from music_scout.data import blocklist
from music_scout.data.library.libquery import facade as libquery
from music_scout.data.removal import helper as removal_helper
from music_scout.data.removal.library_remove import HUGE, Request, Targets, fingerprint
from music_scout.data.state import MusicScoutState

TYPED_CONFIRM_TRACKS = 30         # UI: ask to type the name above this

# What build reads of each track and album a removal touches.
_PLAN_ITEM_COLUMNS = ("album_id", "albumartist", "artist", "album", "length", "bitrate", "format")
_PLAN_ALBUM_COLUMNS = ("albumartist", "album", "year", "mb_releasegroupid", "artpath")


def build(cfg: MusicScoutConfig, artists: list[str], album_ids: list[int],
          item_ids: list[int], *, sample: int = 40) -> dict:
    """What a removal would touch. Pure read (mode=ro). Sizes are estimated
    from bitrate x length — a stat() per file over remote or FUSE storage would
    make a 2000-track artist plan take seconds; the job reports real bytes."""
    request = _removal_request(artists, album_ids, item_ids)
    targets = libquery.removal_targets(cfg, request.artists, request.album_ids, request.item_ids,
                                       item_columns=_PLAN_ITEM_COLUMNS, album_columns=_PLAN_ALBUM_COLUMNS)
    items, full = targets.items, targets.full
    rows = _album_rows(targets)
    artist_names = sorted({str(a["artist"]) for a in rows if a["artist"]} | set(request.artists),
                          key=str.casefold)
    return {
        "targets": request.to_record(),
        "artists": artist_names,
        "tracks": len(items), "album_rows": len(full), "partial_albums": len(targets.partial),
        "lossless": sum(map(_is_lossless, items.values())),
        "est_bytes": int(sum(map(_est_bytes, items.values()))),
        "albums": rows[:sample], "all_album_ids": sorted(full), "all_rgids": _release_groups(targets),
        "albums_total": len(rows),
        "fingerprint": fingerprint(targets),
        "too_many": len(items) > HUGE,
        "typed_confirm": bool(request.artists) or len(items) > TYPED_CONFIRM_TRACKS,
        "blocked": sorted(blocklist.blocked_set(artist_names, cfg), key=str.casefold),
        "empty": not items and not full,
    }


def _removal_request(artists: list[str], album_ids: list[int], item_ids: list[int]) -> Request:
    """A removal request as a plan keeps it: names trimmed, ids positive,
    each list without repeats and capped."""
    return Request([a for a in dict.fromkeys(a.strip() for a in artists) if a][:50],
                   sorted({int(a) for a in album_ids if int(a) > 0})[:2000],
                   sorted({int(i) for i in item_ids if int(i) > 0})[:HUGE + 1])


def _is_lossless(item: sqlite3.Row) -> bool:
    return (item["format"] or "").upper() in domain.LOSSLESS_FORMATS


def _est_bytes(item: sqlite3.Row) -> float:
    """A track's size from its length and bitrate (a typical one when beets has none)."""
    bitrate = item["bitrate"] or (900_000 if _is_lossless(item) else 256_000)
    return (item["length"] or 0) * bitrate / 8.0


def _album_rows(targets: Targets) -> list[dict]:
    """A plan's row per album the removal touches (0: tracks with no album),
    by artist, year and title: the tracks it loses and their estimated
    bytes, whether it goes whole, and if not how many tracks beets has."""
    rows: dict[int, dict] = {}
    for item in targets.items.values():
        aid = item["album_id"] or 0
        if aid not in rows:
            total = targets.counts.get(aid) if aid in targets.partial else None
            rows[aid] = _album_row(targets, aid, item["albumartist"] or item["artist"], item["album"], total)
        rows[aid]["tracks"] += 1
        rows[aid]["bytes"] += _est_bytes(item)
    for aid in targets.full:
        if aid not in rows and aid in targets.albums:
            album = targets.albums[aid]
            rows[aid] = _album_row(targets, aid, album["albumartist"], album["album"], 0)
    ordered = sorted(rows.values(), key=lambda a: (str(a["artist"] or "").casefold(),
                                                    a["year"] or 0, str(a["album"] or "").casefold()))
    for a in ordered:
        a["bytes"] = int(a["bytes"])
    return ordered


def _album_row(targets: Targets, aid: int, artist: str | None, name: str | None, total: int | None) -> dict:
    album = targets.albums.get(aid)
    return {"album_id": aid, "artist": artist or "", "album": name,
            "year": album["year"] if album else None,
            "rgid": album["mb_releasegroupid"] if album else None,
            "has_art": bool(album["artpath"]) if album else None,
            "tracks": 0, "bytes": 0.0, "full": aid in targets.full, "total": total}


def _release_groups(targets: Targets) -> list[str]:
    """The release groups of the albums a removal empties."""
    albums = [targets.albums[aid] for aid in targets.full if aid in targets.albums]
    return sorted({str(a["mb_releasegroupid"]) for a in albums if a["mb_releasegroupid"]})


def park_keys(plan: dict, *, backend: str = "beets") -> list[str]:
    """Canonical want keys associated with the full albums in a removal plan."""
    all_album_ids = plan.get("all_album_ids")
    if all_album_ids is None:
        all_album_ids = [
            a["album_id"] for a in plan.get("albums", []) if a.get("full") and a.get("album_id")
        ]
    keys = [
        domain.library_want_key(k, backend, aid)
        for aid in all_album_ids
        if aid
        for k in ("gapfill", "upgrade")
    ]
    keys += [f"recovery:a{aid}" for aid in all_album_ids if aid]
    all_rgids = plan.get("all_rgids")
    if all_rgids is None:
        all_rgids = [
            a["rgid"] for a in plan.get("albums", []) if a.get("full") and a.get("rgid")
        ]
    for rgid in all_rgids:
        if rgid:
            keys.append(domain.request_key(rgid))
            keys.append(f"release:rg:{rgid}")
    return keys


def label(plan: dict) -> str:
    """The name a removal's job and events carry."""
    names = Request.from_record(plan["targets"]).artists
    if names:
        return names[0] if len(names) == 1 else f"{names[0]} +{len(names) - 1} artists"
    if plan["albums"]:
        a = plan["albums"][0]
        head = f"{a['artist']} — {a['album']}"
        if len(plan["albums"]) > 1 or plan["albums_total"] > 1:
            head += f" +{plan['albums_total'] - 1} albums"
        return head if plan["album_rows"] else f"{plan['tracks']} tracks ({head})"
    return f"{plan['tracks']} tracks"


def preview(cfg: MusicScoutConfig, artists: list[str], album_ids: list[int],
            item_ids: list[int]) -> dict:
    """A plan as the UI previews it: with the open wants it would park, the
    followed artists it names, and the preflight when beets can be reached."""
    plan = build(cfg, artists, album_ids, item_ids)
    with MusicScoutState(cfg.state_db) as st:
        names = Request.from_record(plan["targets"]).artists
        keys = park_keys(plan)
        plan["open_wants"] = len(st.want_queries.wants_for_artists_and_keys(names, keys))
        low = {n.casefold() for n in names}
        plan["followed"] = [
            r["name"]
            for r in st.artists.followed_artists()
            if r["name"].casefold() in low
        ]
    plan["console"] = cfg.beets_console_available
    plan["preflight"] = (
        removal_helper.preflight(cfg, need_bytes=plan.get("est_bytes", 0))
        if plan["console"]
        else None
    )
    return plan


__all__ = ["TYPED_CONFIRM_TRACKS", "build", "label", "park_keys", "preview"]
