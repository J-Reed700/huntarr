"""Recovery — library <-> disk reconciliation, and re-requesting what is gone."""
from __future__ import annotations

from music_scout.core import storage
from music_scout.services import recovery
from music_scout.web import common
from music_scout.web.context import Ctx
from music_scout.web.router import get, post

_MAX_REQUEUE = 5000


def _filters(ctx: Ctx) -> dict:
    return dict(
        q=ctx.q("q"),
        sort=ctx.q("sort", "artist"),
        artist=ctx.q("artist"),
        fmt=ctx.q("fmt"),
        album_id=ctx.qi("album_id", 0, 0),
    )


@get("/api/recovery", role="operator")
def list_missing(ctx: Ctx):
    return ctx.json(
        200,
        recovery.query(
            ctx.cfg,
            offset=ctx.qi("offset", 0, 0),
            limit=ctx.qi("limit", 100, 1, 500),
            refresh=ctx.q("refresh") == "1",
            **_filters(ctx),
        ),
    )


@get("/api/recovery/keys", role="operator")
def missing_keys(ctx: Ctx):
    return ctx.json(200, recovery.keys(ctx.cfg, **_filters(ctx)))


def _parse_int_field(raw: object, error_msg: str) -> tuple[int | None, str | None]:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw, None
    if isinstance(raw, str):
        try:
            return int(raw), None
        except ValueError:
            return None, error_msg
    return None, error_msg


def _parse_requeue_ids(ctx: Ctx) -> tuple[list[int] | None, str | None]:
    body = ctx.body or {}
    if body.get("all"):
        raw_aid = body.get("album_id")
        if raw_aid is None or raw_aid == "":
            aid = 0
        else:
            parsed_aid, err = _parse_int_field(raw_aid, "album_id must be an integer")
            if err is not None or parsed_aid is None:
                return None, err or "album_id must be an integer"
            aid = parsed_aid
        ids = recovery.keys(
            ctx.cfg,
            q=str(body.get("q") or ""),
            artist=str(body.get("artist") or ""),
            fmt=str(body.get("fmt") or ""),
            album_id=aid,
        )["item_ids"]
    else:
        raw_ids = body.get("item_ids")
        if raw_ids is not None and not isinstance(raw_ids, list):
            return None, "item_ids must be a list"
        ids = []
        for item in raw_ids or ():
            val, err = _parse_int_field(item, "item_ids must contain integers")
            if err is not None or val is None:
                return None, err or "item_ids must contain integers"
            ids.append(val)
    if not ids:
        return None, "nothing selected"
    if len(ids) > _MAX_REQUEUE:
        return (
            None,
            f"{len(ids):,} tracks selected — the cap is {_MAX_REQUEUE:,} per request",
        )
    return ids, None


@post("/api/recovery/requeue")
@common.reports_pass_request
def requeue(ctx: Ctx, ask_for_pass: common.PassAsker):
    """Re-request the chosen missing tracks with operator priority (-50)."""
    ids, err = _parse_requeue_ids(ctx)
    if err is not None or ids is None:
        return ctx.error(400, err or "nothing selected")
    payload = recovery.requeue_missing(
        ctx.cfg,
        ids,
        storage_summary=storage.summary,
        state_factory=common.state,
    )
    if payload.get("queued"):
        ask_for_pass()
    return ctx.json(200, payload)
