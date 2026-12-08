"""Library manager — the beets DB as a browsable, actionable catalogue."""
from __future__ import annotations

import base64
import sqlite3
from pathlib import Path
from typing import Any

from huntarr import (
    beet_actions,
    blocklist,
    blocklist_admin,
    domain,
    libquery,
    library_catalogue,
    removal_helper,
    removal_plan,
    removal_runs,
    removal_saga,
    seeding,
)
from huntarr.helpers.library_remove import HUGE
from huntarr.ports import LibraryBackendError
from huntarr.web import common
from huntarr.web.context import Ctx, Response
from huntarr.web.router import get, post

log = common.log
_EMBEDDED_ART_MAX_BYTES = 5 * 1024 * 1024
_EMBEDDED_ART_TYPES = frozenset({"image/jpeg", "image/jpg", "image/png", "image/webp", "image/gif"})


def _sniff_image_type(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _extract_embedded_art_from_file(path: Path) -> tuple[bytes, str] | None:
    """Return ``(bytes, content_type)`` for embedded cover art in an audio file, or None."""
    try:
        import mutagen
        from mutagen.flac import Picture
    except ImportError:
        return None
    try:
        audio: Any = mutagen.File(str(path))
    except Exception:  # noqa: BLE001
        return None
    if audio is None:
        return None

    candidates: list[tuple[bytes, str]] = []
    # FLAC native PICTURE metadata blocks
    for pic in getattr(audio, "pictures", None) or ():
        data = bytes(getattr(pic, "data", b"") or b"")
        mime = str(getattr(pic, "mime", "") or "").lower()
        if data:
            candidates.append((data, mime))

    tags = getattr(audio, "tags", None)
    if tags is not None:
        # MP4 / M4A (AAC, ALAC): covr atom
        if "covr" in tags:
            for item in tags["covr"]:
                data = bytes(item)
                fmt = getattr(item, "imageformat", None)
                mime = "image/png" if fmt == 14 else "image/jpeg" if fmt == 13 else ""
                if data:
                    candidates.append((data, mime))
        # ID3 (MP3 / AIFF): APIC frames
        if hasattr(tags, "getall"):
            for frame in tags.getall("APIC"):
                data = bytes(getattr(frame, "data", b"") or b"")
                mime = str(getattr(frame, "mime", "") or "").lower()
                if data:
                    candidates.append((data, mime))
        # Vorbis / Opus: METADATA_BLOCK_PICTURE (base64-encoded FLAC Picture)
        for key in ("metadata_block_picture", "METADATA_BLOCK_PICTURE"):
            if key in tags:
                for raw in tags[key]:
                    try:
                        pic = Picture(base64.b64decode(raw))
                        if pic.data:
                            candidates.append((bytes(pic.data), str(pic.mime or "").lower()))
                    except Exception:  # noqa: BLE001
                        continue

    for data, mime in candidates:
        if not data or len(data) > _EMBEDDED_ART_MAX_BYTES:
            continue
        sniffed = _sniff_image_type(data)
        ctype = sniffed or (mime if mime in _EMBEDDED_ART_TYPES else "")
        if ctype in _EMBEDDED_ART_TYPES:
            return data, ("image/jpeg" if ctype == "image/jpg" else ctype)
    return None


def _embedded_album_art(ctx: Ctx, album_id: int) -> tuple[bytes, str] | None:
    try:
        paths = libquery.album_item_paths(ctx.cfg, album_id)
    except (LibraryBackendError, sqlite3.Error, OSError):
        return None
    for raw in paths[:3]:
        hp = domain.container_to_host_path(ctx.cfg, raw)
        if hp is None or not hp.is_file():
            continue
        hit = _extract_embedded_art_from_file(hp)
        if hit is not None:
            return hit
    return None


def _is_operator(ctx: Ctx) -> bool:
    return bool(ctx.user and ctx.user.can("operator"))


@get("/api/library/backend")
def backend_info(ctx: Ctx):
    caps = libquery.capabilities(ctx.cfg)
    return ctx.json(
        200,
        {
            "active": caps.to_dict(),
            "available": list(libquery.available_backends()),
        },
    )


@get("/api/library/overview")
def overview(ctx: Ctx):
    return ctx.json(200, libquery.overview(ctx.cfg))


def _album_filters(ctx: Ctx) -> dict:
    return dict(
        q=ctx.q("q"),
        artist=ctx.q("artist"),
        genre=ctx.q("genre"),
        label=ctx.q("label"),
        year=ctx.qi("year", 0) or None,
        decade=ctx.qi("decade", 0) or None,
        year_from=ctx.qi("year_from", 0) or None,
        year_to=ctx.qi("year_to", 0) or None,
        filt=ctx.q("filter"),
        fmt=ctx.q("fmt"),
        albumtype=ctx.q("type"),
        added=ctx.q("added"),
        letter=ctx.q("letter"),
        min_tracks=ctx.qi("min_tracks", 0) or None,
        max_tracks=ctx.qi("max_tracks", 0) or None,
    )


@get("/api/library/albums")
def albums(ctx: Ctx):
    return ctx.json(
        200,
        library_catalogue.albums(
            ctx.cfg,
            sort=ctx.q("sort", "added"),
            offset=ctx.qi("offset", 0, 0),
            limit=ctx.qi("limit", 60, 1, 500),
            **_album_filters(ctx),
        ),
    )


@get("/api/library/albums/ids")
def album_ids(ctx: Ctx):
    return ctx.json(
        200,
        libquery.album_ids(
            ctx.cfg,
            cap=ctx.qi("cap", 5000, 1, 20000),
            **_album_filters(ctx),
        ),
    )


@get("/api/library/albums/groups")
def album_groups(ctx: Ctx):
    return ctx.json(
        200,
        libquery.album_groups(
            ctx.cfg,
            by=ctx.q("by", "genre"),
            limit=ctx.qi("limit", 400, 1, 2000),
            **_album_filters(ctx),
        ),
    )


@get("/api/library/album")
def album(ctx: Ctx):
    res = library_catalogue.album(ctx.cfg, ctx.qi("id"))
    if not res:
        return ctx.error(404, "unknown album")
    res["jobs"] = (
        beet_actions.album_jobs(common.jobs(ctx.cfg), res["id"]) if _is_operator(ctx) else []
    )
    return ctx.json(200, res)


@get("/api/library/album_art")
def album_art(ctx: Ctx):
    aid = ctx.qi("id")
    p = libquery.album_art_path(ctx.cfg, aid)
    if p is not None:
        return ctx.file(p, cache="private, max-age=86400")
    embedded = _embedded_album_art(ctx, aid)
    if embedded is not None:
        data, ctype = embedded
        return Response(200, data, ctype, {"Cache-Control": "private, max-age=86400"})
    return ctx.error(404, "no art")


def _artist_filters(ctx: Ctx) -> dict:
    return dict(
        q=ctx.q("q"),
        letter=ctx.q("letter"),
        genre=ctx.q("genre"),
        decade=ctx.qi("decade", 0) or None,
        filt=ctx.q("filter"),
        added=ctx.q("added"),
        min_albums=ctx.qi("min_albums", 0) or None,
        max_albums=ctx.qi("max_albums", 0) or None,
    )


@get("/api/library/artists")
def artists(ctx: Ctx):
    return ctx.json(
        200,
        library_catalogue.artists(
            ctx.cfg,
            offset=ctx.qi("offset", 0, 0),
            limit=ctx.qi("limit", 100, 1, 500),
            sort=ctx.q("sort", "name"),
            **_artist_filters(ctx),
        ),
    )


@get("/api/library/artists/names")
def artist_names(ctx: Ctx):
    return ctx.json(
        200,
        library_catalogue.artist_names(
            ctx.cfg,
            cap=ctx.qi("cap", 5000, 1, 20000),
            **_artist_filters(ctx),
        ),
    )


@get("/api/library/artists/groups")
def artist_groups(ctx: Ctx):
    return ctx.json(
        200,
        library_catalogue.artist_groups(
            ctx.cfg,
            by=ctx.q("by", "genre"),
            limit=ctx.qi("limit", 400, 1, 2000),
            **_artist_filters(ctx),
        ),
    )


@get("/api/library/artist")
def artist(ctx: Ctx):
    name = ctx.q("name")
    if not name:
        return ctx.error(400, "name required")
    res = library_catalogue.artist(ctx.cfg, name)
    if not res:
        return ctx.error(404, "unknown artist")
    return ctx.json(200, res)


def _track_filters(ctx: Ctx) -> dict:
    return dict(
        q=ctx.q("q"),
        fmt=ctx.q("fmt"),
        genre=ctx.q("genre"),
        album_id=ctx.qi("album_id", 0) or None,
        artist=ctx.q("artist"),
        year=ctx.qi("year", 0) or None,
        decade=ctx.qi("decade", 0) or None,
        filt=ctx.q("filter"),
        added=ctx.q("added"),
        min_kbps=ctx.qi("min_kbps", 0) or None,
        max_kbps=ctx.qi("max_kbps", 0) or None,
    )


@get("/api/library/tracks")
def tracks(ctx: Ctx):
    return ctx.json(
        200,
        libquery.tracks(
            ctx.cfg,
            sort=ctx.q("sort", "added"),
            offset=ctx.qi("offset", 0, 0),
            limit=ctx.qi("limit", 100, 1, 500),
            **_track_filters(ctx),
        ),
    )


@get("/api/library/tracks/ids")
def track_ids(ctx: Ctx):
    return ctx.json(
        200,
        libquery.track_ids(
            ctx.cfg,
            cap=ctx.qi("cap", 5000, 1, 20000),
            **_track_filters(ctx),
        ),
    )


@get("/api/library/tracks/groups")
def track_groups(ctx: Ctx):
    return ctx.json(
        200,
        libquery.track_groups(
            ctx.cfg,
            by=ctx.q("by", "genre"),
            limit=ctx.qi("limit", 400, 1, 2000),
            **_track_filters(ctx),
        ),
    )


@get("/api/library/duplicates")
def duplicates(ctx: Ctx):
    return ctx.json(
        200,
        libquery.duplicates(
            ctx.cfg,
            q=ctx.q("q"),
            scope=ctx.q("scope", "all"),
            offset=ctx.qi("offset", 0, 0),
            limit=ctx.qi("limit", 60, 1, 300),
            sort=ctx.q("sort", "waste"),
        ),
    )


@get("/api/library/junk")
def junk(ctx: Ctx):
    return ctx.json(200, libquery.junk(ctx.cfg))


@get("/api/library/track")
def track(ctx: Ctx):
    res = libquery.track(ctx.cfg, ctx.qi("id"))
    if not res:
        return ctx.error(404, "unknown track")
    return ctx.json(200, res)


@get("/api/library/genres")
def genres(ctx: Ctx):
    return ctx.json(
        200,
        {
            "genres": libquery.genres(ctx.cfg, ctx.qi("limit", 200, 1, 2000)),
            "types": libquery.albumtypes(ctx.cfg),
        },
    )


# ---- actions ---------------------------------------------------------------

@post("/api/library/want")
@common.reports_pass_request
def want(ctx: Ctx, ask_for_pass: common.PassAsker):
    """Turn a library album into a want: complete (gapfill) or upgrade."""
    album_id = ctx.bi("album_id")
    kind = ctx.b("kind") or "gapfill"
    if not album_id or kind not in seeding.LIBRARY_WANT_KINDS:
        return ctx.error(400, "album_id + kind (gapfill|upgrade)")
    res = seeding.request_album(ctx.cfg, album_id, kind, ctx.bi("expected"))
    if res["added"]:
        ask_for_pass()
    return ctx.json(200, res)


@post("/api/library/beet")
def beet_action(ctx: Ctx):
    res = beet_actions.start_action(
        ctx.cfg,
        common.jobs(ctx.cfg),
        ctx.b("action"),
        album_id=ctx.bi("album_id"),
        item_id=ctx.bi("item_id"),
        artist=ctx.b("artist"),
        force=ctx.bb("force"),
        allow_all=ctx.bb("allow_all"),
        confirm_count=ctx.bi("confirm_count", -1),
    )
    return ctx.json(200 if res["ok"] else 409, res)


def _item_ids(ctx: Ctx) -> list[int] | None:
    """The integer ``item_ids`` of a non-empty list, else None."""
    raw = ctx.body.get("item_ids")
    if not (isinstance(raw, list) and raw):
        return None
    return [int(i) for i in raw if isinstance(i, int) and not isinstance(i, bool)][:500]


@post("/api/library/modify")
def modify(ctx: Ctx):
    """Guarded `beet modify`: enforces blast-radius count + confirm_count on apply."""
    res = beet_actions.start_modify(
        ctx.cfg,
        common.jobs(ctx.cfg),
        album_id=ctx.bi("album_id"),
        item_ids=_item_ids(ctx),
        query=ctx.b("query"),
        mods=ctx.body.get("mods"),
        album=ctx.bb("album"),
        no_move=ctx.bb("no_move"),
        no_write=ctx.bb("no_write"),
        apply=ctx.bb("apply"),
        allow_all=ctx.bb("allow_all"),
        confirm_count=ctx.bi("confirm_count", -1),
    )
    return ctx.json(200 if res["ok"] else 409, res)


# ---- removal (journaled, undoable) --------------------------------------------

def _targets(ctx: Ctx) -> tuple[list[str], list[int], list[int]]:
    return (
        ctx.blist("artists", str, 50),
        ctx.blist("album_ids", int, 2000),
        ctx.blist("item_ids", int, HUGE + 1),
    )


def _confirm_tracks(confirm: dict) -> int | None:
    """``confirm.tracks`` as an int (-1 when absent), or None when it is not one."""
    raw_tracks = confirm.get("tracks")
    if raw_tracks is None:
        return -1
    if isinstance(raw_tracks, bool) or not isinstance(raw_tracks, (int, str)):
        return None
    try:
        return int(raw_tracks)
    except ValueError:
        return None


@post("/api/library/remove/plan", audit=False)
def remove_plan(ctx: Ctx):
    artists_t, album_ids_t, item_ids_t = _targets(ctx)
    if not (artists_t or album_ids_t or item_ids_t):
        return ctx.error(400, "artists, album_ids or item_ids required")
    return ctx.json(200, removal_plan.preview(ctx.cfg, artists_t, album_ids_t, item_ids_t))


@post("/api/library/remove")
def remove(ctx: Ctx):
    caps = libquery.capabilities(ctx.cfg)
    if not caps.supports_mutations:
        return ctx.error(501, f"library backend '{caps.name}' does not support library removals")
    if not ctx.cfg.beets_console_available:
        return ctx.error(503, "docker socket not mounted")
    artists_t, album_ids_t, item_ids_t = _targets(ctx)
    if not (artists_t or album_ids_t or item_ids_t):
        return ctx.error(400, "artists, album_ids or item_ids required")
    plan = removal_saga.prepare_removal(ctx.cfg, artists_t, album_ids_t, item_ids_t)
    # confirm is read once the plan stands: an empty plan or unready storage answers first
    raw_confirm = ctx.body.get("confirm")
    if raw_confirm is not None and not isinstance(raw_confirm, dict):
        return ctx.error(400, "confirm must be an object")
    confirm = raw_confirm if isinstance(raw_confirm, dict) else {}
    confirm_tracks = _confirm_tracks(confirm)
    if confirm_tracks is None:
        return ctx.error(400, "confirm.tracks must be an integer")
    res = removal_saga.start_confirmed_removal(
        ctx.cfg,
        common.jobs(ctx.cfg),
        plan,
        confirm_fingerprint=confirm.get("fingerprint"),
        confirm_tracks=confirm_tracks,
        allow_huge=ctx.bb("allow_huge"),
        block=ctx.bb("block"),
        reason=ctx.b("reason"),
        requested_by=ctx.username,
        drop_wants=ctx.body.get("drop_wants", True) is not False,
        unfollow=ctx.body.get("unfollow", True) is not False,
    )
    if res["ok"]:
        verb = "queued" if res["job"].get("status") == "queued" else "started"
        log.info(
            "library removal %s by %s: %s", verb, ctx.username, res["job"]["title"]
        )
    return ctx.json(200 if res["ok"] else 409, res)


@get("/api/library/removals")
def removals(ctx: Ctx):
    return ctx.json(
        200,
        {
            "removals": removal_runs.removals(ctx.cfg, ctx.qi("limit", 60, 1, 200)),
            "root": str(removal_runs.prune_root(ctx.cfg)) if _is_operator(ctx) else "",
        },
    )


@get("/api/library/removal")
def removal(ctx: Ctx):
    res = removal_runs.removal(ctx.cfg, ctx.q("id"))
    if not res:
        return ctx.error(404, "unknown removal")
    res["jobs"] = (
        removal_saga.undo_jobs(common.jobs(ctx.cfg), res["id"]) if _is_operator(ctx) else []
    )
    return ctx.json(200, res)


@post("/api/library/removal/undo")
def removal_undo(ctx: Ctx):
    caps = libquery.capabilities(ctx.cfg)
    if not caps.supports_mutations:
        return ctx.error(501, f"library backend '{caps.name}' does not support removal undo")
    if not ctx.cfg.beets_console_available:
        return ctx.error(503, "docker socket not mounted")
    res = removal_saga.undo_removal(
        ctx.cfg, common.jobs(ctx.cfg), ctx.b("id"), ctx.username
    )
    return ctx.json(200 if res["ok"] else 409, res)


@get("/api/library/job_result", role="operator")
def job_result(ctx: Ctx):
    job = common.jobs(ctx.cfg).get(ctx.q("id"))
    if not job:
        return ctx.error(404, "unknown job")
    return ctx.json(200, {"job": job, "result": removal_helper.job_result(job)})


# ---- blocklist -------------------------------------------------------------------

@get("/api/library/blocklist")
def blocklist_get(ctx: Ctx):
    return ctx.json(200, blocklist_admin.view(ctx.cfg, ctx.q("q")))


@get("/api/library/blocklist/check")
def blocklist_check(ctx: Ctx):
    name = ctx.q("name")
    return ctx.json(
        200, {"name": name, "blocked": blocklist.is_blocked(name, ctx.cfg)}
    )


@post("/api/library/blocklist")
def blocklist_post(ctx: Ctx):
    add, remove_ = ctx.blist("add", str, 200), ctx.blist("remove", str, 200)
    if not (add or remove_):
        return ctx.error(400, "add or remove required")
    res = blocklist_admin.apply_edit(ctx.cfg, add=add, remove=remove_, by=ctx.username)
    return ctx.json(200 if res.get("ok") else 502, res)
