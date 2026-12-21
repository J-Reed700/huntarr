"""YouTube Music Tier-3 fallback routes: auth cookies, Premium probe, search, and grab jobs."""
from __future__ import annotations

from music_scout.clients.ytmusic import account as ytmusic_account
from music_scout.clients.ytmusic import cookies as ytmusic_cookies
from music_scout.clients.ytmusic import search as yt_search
from music_scout.services import ytmusic_service
from music_scout.services.ytmusic_service import (
    YTMusicPreconditionError,
    YTMusicValidationError,
)
from music_scout.web import common
from music_scout.web.context import Ctx
from music_scout.web.router import get, post

log = common.log


@get("/api/ytmusic/status", role="operator")
def ytmusic_status(ctx: Ctx):
    return ctx.json(200, ytmusic_account.status_summary(ctx.cfg))


@post("/api/ytmusic/cookies")
def ytmusic_save_cookies(ctx: Ctx):
    raw = ctx.b("cookies")
    if not raw:
        return ctx.error(400, "paste your cookies.txt export or music.youtube.com Cookie header")
    try:
        stat = ytmusic_cookies.save_cookies(
            ctx.cfg.ytmusic_cookies_file,
            raw,
            probe_cache=ytmusic_account.probe_cache_path(ctx.cfg),
        )
    except ValueError as exc:
        return ctx.error(400, str(exc))
    except OSError as exc:
        log.warning("saving YouTube cookies failed: %s", exc)
        return ctx.error(500, f"could not save cookies: {exc}")
    log.info("YouTube Music cookies saved (%d entries) by %s", stat["cookie_count"], ctx.username)
    return ctx.json(200, {"ok": True, "cookies": stat})


@post("/api/ytmusic/disconnect")
def ytmusic_disconnect(ctx: Ctx):
    ytmusic_cookies.delete_cookies(
        ctx.cfg.ytmusic_cookies_file,
        probe_cache=ytmusic_account.probe_cache_path(ctx.cfg),
    )
    log.info("YouTube Music cookies removed by %s", ctx.username)
    return ctx.json(200, {"ok": True})


@post("/api/ytmusic/test")
def ytmusic_test(ctx: Ctx):
    return ctx.json(200, ytmusic_account.probe_account(ctx.cfg))


@post("/api/ytmusic/search")
def ytmusic_search(ctx: Ctx):
    want_id = ctx.bi("id")
    artist = ctx.b("artist")
    album = ctx.b("album")
    year = ctx.bi("year") or None
    tracks = ctx.bi("tracks") or None
    if want_id:
        with common.state(ctx.cfg) as st:
            want = st.wants.get_want(want_id)
        if not want:
            return ctx.error(404, "want not found")
        if want.lossless_only:
            return ctx.error(400, "lossless upgrade wants cannot use lossy YouTube Music")
        artist = artist or want.artist
        album = album or want.album
        year = year or want.year
        tracks = tracks or want.track_count or None
    if not artist or not album:
        return ctx.error(400, "artist and album (or want id) required")
    cands = yt_search.search_albums(
        ctx.cfg,
        artist,
        album,
        year=year,
        expected_tracks=tracks,
        limit=8,
    )
    return ctx.json(
        200,
        {
            "query": f"{artist} — {album}",
            "configured": ctx.cfg.ytmusic_configured,
            "candidates": [c.to_dict() for c in cands],
        },
    )


@post("/api/ytmusic/grab")
def ytmusic_grab(ctx: Ctx):
    ids = ctx.blist("ids", int, limit=50)
    single_id = ctx.bi("id")
    if single_id and single_id not in ids:
        ids.insert(0, single_id)
    try:
        res, status = ytmusic_service.ytmusic_grab(
            ctx.cfg,
            ids=ids,
            playlist_id=ctx.b("playlist_id"),
            jobs_runner=common.jobs(ctx.cfg),
        )
    except YTMusicPreconditionError as exc:
        return ctx.error(exc.status, str(exc))
    except YTMusicValidationError as exc:
        return ctx.error(400, str(exc))
    return ctx.json(status, res)
