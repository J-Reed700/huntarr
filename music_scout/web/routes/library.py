"""Library manager — thin HTTP adapter over ``library_catalogue``, ``cover_art``, and removal services."""
from __future__ import annotations

from music_scout.data import blocklist, blocklist_admin
from music_scout.data.library import catalogue as library_catalogue
from music_scout.data.removal import (
    helper as removal_helper,
)
from music_scout.data.removal import (
    plan as removal_plan,
)
from music_scout.data.removal import (
    runs as removal_runs,
)
from music_scout.data.removal.library_remove import HUGE
from music_scout.services import cover_art, seeding
from music_scout.services.beets import actions as beet_actions
from music_scout.services.beets import removal_saga
from music_scout.web import common
from music_scout.web.context import Ctx, Response
from music_scout.web.router import get, post

log = common.log


def _is_operator(ctx: Ctx) -> bool:
    return bool(ctx.user and ctx.user.can("operator"))


@get("/api/library/backend")
def backend_info(ctx: Ctx):
    return ctx.json(200, library_catalogue.backend_info(ctx.cfg))


@get("/api/library/overview")
def overview(ctx: Ctx):
    return ctx.json(200, library_catalogue.overview(ctx.cfg))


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
        library_catalogue.album_ids(
            ctx.cfg,
            cap=ctx.qi("cap", 5000, 1, 20000),
            **_album_filters(ctx),
        ),
    )


@get("/api/library/albums/groups")
def album_groups(ctx: Ctx):
    return ctx.json(
        200,
        library_catalogue.album_groups(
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
    sidecar, embedded = cover_art.library_album_art(ctx.cfg, ctx.qi("id"))
    if sidecar is not None:
        return ctx.file(sidecar, cache="private, max-age=86400")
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
        library_catalogue.tracks(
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
        library_catalogue.track_ids(
            ctx.cfg,
            cap=ctx.qi("cap", 5000, 1, 20000),
            **_track_filters(ctx),
        ),
    )


@get("/api/library/tracks/groups")
def track_groups(ctx: Ctx):
    return ctx.json(
        200,
        library_catalogue.track_groups(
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
        library_catalogue.duplicates(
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
    return ctx.json(200, library_catalogue.junk(ctx.cfg))


@get("/api/library/track")
def track(ctx: Ctx):
    res = library_catalogue.track(ctx.cfg, ctx.qi("id"))
    if not res:
        return ctx.error(404, "unknown track")
    return ctx.json(200, res)


@get("/api/library/genres")
def genres(ctx: Ctx):
    return ctx.json(
        200,
        library_catalogue.genres_and_types(
            ctx.cfg, limit=ctx.qi("limit", 200, 1, 2000)
        ),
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
    supported, backend_name = library_catalogue.supports_mutations(ctx.cfg)
    if not supported:
        return ctx.error(501, f"library backend '{backend_name}' does not support library removals")
    if not ctx.cfg.beets_console_available:
        return ctx.error(503, "docker socket not mounted")
    artists_t, album_ids_t, item_ids_t = _targets(ctx)
    if not (artists_t or album_ids_t or item_ids_t):
        return ctx.error(400, "artists, album_ids or item_ids required")
    plan = removal_saga.prepare_removal(ctx.cfg, artists_t, album_ids_t, item_ids_t)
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
    supported, backend_name = library_catalogue.supports_mutations(ctx.cfg)
    if not supported:
        return ctx.error(501, f"library backend '{backend_name}' does not support removal undo")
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
