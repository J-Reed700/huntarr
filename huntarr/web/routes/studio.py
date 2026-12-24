"""Library Studio HTTP routes (Layer 5): thin parse -> service -> answer."""
from __future__ import annotations

from huntarr import libquery, rematch_service, studio_service
from huntarr.web import common
from huntarr.web.context import Ctx
from huntarr.web.router import get, post


@get("/api/studio/health")
def studio_health(ctx: Ctx):
    return ctx.json(200, libquery.studio_health(ctx.cfg))


@get("/api/studio/profiles")
def studio_profiles(ctx: Ctx):
    return ctx.json(200, studio_service.profiles_catalog(ctx.cfg))


@get("/api/studio/editions")
def studio_editions(ctx: Ctx):
    return ctx.json(
        200,
        libquery.duplicate_release_groups(
            ctx.cfg,
            q=ctx.q("q"),
            offset=ctx.qi("offset", 0, 0, 50_000),
            limit=ctx.qi("limit", 40, 1, 100),
        ),
    )


@get("/api/studio/artists")
def studio_artists(ctx: Ctx):
    kind = ctx.q("kind", "all")
    if kind not in ("all", "case", "collab"):
        kind = "all"
    return ctx.json(
        200,
        libquery.artist_hygiene(
            ctx.cfg,
            kind=kind,
            limit=ctx.qi("limit", 100, 1, 500),
        ),
    )


@get("/api/studio/genres")
def studio_genres(ctx: Ctx):
    return ctx.json(
        200,
        libquery.genre_hygiene(ctx.cfg, limit=ctx.qi("limit", 100, 1, 500)),
    )


@get("/api/studio/organize/preview", role="operator")
def studio_organize_preview(ctx: Ctx):
    include_move = ctx.q("move_preview", "1") not in ("0", "false", "no")
    res = studio_service.preview_organize(
        ctx.cfg,
        query=ctx.q("q"),
        limit=ctx.qi("limit", 120, 1, 500),
        include_move_preview=include_move,
    )
    return ctx.json(200, res)


@post("/api/studio/organize/apply")
def studio_organize_apply(ctx: Ctx):
    res = studio_service.apply_organize(
        ctx.cfg,
        common.jobs(ctx.cfg),
        query=ctx.b("query"),
        mbsync=ctx.bb("mbsync", False),
        move=ctx.bb("move", True),
        write=ctx.bb("write", True),
        sweep_empty=ctx.bb("sweep_empty", True),
    )
    return ctx.json(200 if res.get("ok") else 409, res)


@post("/api/studio/pipeline")
def studio_pipeline(ctx: Ctx):
    raw_stages = ctx.body.get("stages")
    stages = [str(s) for s in raw_stages] if isinstance(raw_stages, list) else None
    try:
        min_conf = float(ctx.body.get("min_confidence", 0.90))
    except (TypeError, ValueError):
        return ctx.error(400, "min_confidence must be a number")
    res = studio_service.start_pipeline(
        ctx.cfg,
        common.jobs(ctx.cfg),
        profile=ctx.b("profile"),
        stages=stages,
        apply=ctx.bb("apply", False),
        limit=ctx.bi("limit", 0),
        min_confidence=min_conf,
    )
    return ctx.json(200 if res.get("ok") else 409, res)


@post("/api/studio/consolidate_rg")
def studio_consolidate_rg(ctx: Ctx):
    res = studio_service.consolidate_rg(
        ctx.cfg,
        common.jobs(ctx.cfg),
        rgid=ctx.b("rgid"),
        keep_album_id=ctx.bi("keep_album_id", 0),
        apply=ctx.bb("apply", False),
    )
    return ctx.json(200 if res.get("ok") else 409, res)


@post("/api/studio/rematch/preview")
def studio_rematch_preview(ctx: Ctx):
    res = rematch_service.preview_album_rematch(
        ctx.cfg,
        None,
        ctx.bi("album_id", 0),
        query_override=ctx.b("query"),
        use_acoustid=ctx.bb("use_acoustid", True),
    )
    return ctx.json(200, res)


@post("/api/studio/rematch/apply")
def studio_rematch_apply(ctx: Ctx):
    res = rematch_service.apply_album_rematch(
        ctx.cfg,
        common.jobs(ctx.cfg),
        album_id=ctx.bi("album_id", 0),
        release_id=ctx.b("release_id"),
    )
    return ctx.json(200 if res.get("ok") else 409, res)


@get("/api/studio/runs", role="operator")
def studio_runs(ctx: Ctx):
    return ctx.json(
        200,
        studio_service.list_runs(ctx.cfg, limit=ctx.qi("limit", 50, 1, 200)),
    )


@post("/api/studio/runs/rollback")
def studio_runs_rollback(ctx: Ctx):
    res = studio_service.rollback_run(
        ctx.cfg,
        common.jobs(ctx.cfg),
        ctx.b("run_id"),
        apply=ctx.bb("apply", False),
    )
    return ctx.json(200 if res.get("ok") else 409, res)
