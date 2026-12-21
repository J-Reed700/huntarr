"""Followed artists (release watch) + canon coverage."""
from __future__ import annotations

import requests

from music_scout.clients import mb
from music_scout.services import artist_service
from music_scout.web import common
from music_scout.web.context import Ctx
from music_scout.web.router import get, post

log = common.log
_ALLOWED_WANT_TYPES = frozenset({"album", "ep", "single", "live"})


def _clean_want_types(raw: object) -> str:
    if raw is None:
        return "album,ep"
    cleaned = ",".join(
        t.strip() for t in str(raw).split(",") if t.strip() in _ALLOWED_WANT_TYPES
    )
    return cleaned or "album,ep"


@get("/api/artists")
def artists(ctx: Ctx):
    with common.state(ctx.cfg) as st:
        rows = [dict(r) for r in st.artists.followed_artists()]
        counts = st.want_queries.open_wants_by_artist()
    for r in rows:
        r["open_wants"] = counts.get(r["name"], 0)
        r["want_types"] = r.get("want_types") or "album,ep"
    return ctx.json(
        200, {"artists": rows, "check_hours": ctx.cfg.artist_check_hours}
    )


@post("/api/follow")
def follow(ctx: Ctx):
    artist_id, name = ctx.b("id"), ctx.b("name")
    if not artist_id or not name:
        return ctx.error(400, "id and name required")
    wt = _clean_want_types(ctx.body.get("want_types"))
    with common.state(ctx.cfg) as st:
        added = st.artists.follow_artist(artist_id, name)
        if added:
            st.events.log_event("follow", name, "", "via ui")
        st.artists.set_artist_option(artist_id, None, wt)
    log.info("following artist: %s (%s)", name, artist_id)
    return ctx.json(200, {"added": added, "want_types": wt})


@post("/api/follow_by_name")
def follow_by_name(ctx: Ctx):
    name = ctx.b("name")
    if not name:
        return ctx.error(400, "name required")
    try:
        hits = mb.search("artist", name, cfg=ctx.cfg)
    except (requests.RequestException, ValueError) as exc:
        return ctx.error(502, f"musicbrainz: {exc}")
    if not hits:
        return ctx.error(404, "no MusicBrainz artist match")
    hit = hits[0]
    with common.state(ctx.cfg) as st:
        added = st.artists.follow_artist(hit["id"], hit["name"])
        if added:
            st.events.log_event("follow", hit["name"], "", "from library via ui")
        row = st.artists.artist_by_mbid(hit["id"])
    return ctx.json(
        200,
        {
            "added": added,
            "id": hit["id"],
            "name": hit["name"],
            "want_types": (row["want_types"] if row else "album,ep") or "album,ep",
        },
    )


@post("/api/artist_option")
def artist_option(ctx: Ctx):
    mbid = ctx.b("mbid")
    if not mbid:
        return ctx.error(400, "mbid required")
    monitored = ctx.body.get("monitored")
    raw_wt = ctx.body.get("want_types")
    want_types = _clean_want_types(raw_wt) if raw_wt is not None else None
    with common.state(ctx.cfg) as st:
        ok = st.artists.set_artist_option(
            mbid,
            monitored if isinstance(monitored, bool) else None,
            want_types,
        )
        row = st.artists.artist_by_mbid(mbid)
    return ctx.json(
        200 if ok else 404,
        {
            "updated": ok,
            "want_types": (row["want_types"] if row else want_types or "album,ep"),
        },
    )


@post("/api/unfollow")
def unfollow(ctx: Ctx):
    with common.state(ctx.cfg) as st:
        removed = st.artists.unfollow_artist(ctx.b("id"))
    return ctx.json(200, {"removed": removed})


@post("/api/artist_check")
@common.reports_pass_request
def artist_check(ctx: Ctx, ask_for_pass: common.PassAsker):
    """Force a release check for one followed artist on the next pass."""
    mbid = ctx.b("mbid")
    with common.state(ctx.cfg) as st:
        ok = st.artists.reset_artist_check(mbid)
    if ok:
        ask_for_pass()
    return ctx.json(200 if ok else 404, {"queued": ok})


@get("/api/canon")
def canon(ctx: Ctx):
    name = ctx.q("name") or ""
    mbid = ctx.q("mbid") or ""
    if not name and not mbid:
        return ctx.error(400, "name or mbid required")
    allow_refresh = ctx.q("refresh") == "1" and bool(ctx.user and ctx.user.can("operator"))
    return ctx.json(
        200,
        artist_service.canon(
            ctx.cfg,
            name=name,
            mbid=mbid,
            allow_refresh=allow_refresh,
            lib=common.library(ctx.cfg),
        ),
    )
