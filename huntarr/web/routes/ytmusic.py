"""YouTube Music Tier-3 fallback routes: auth cookies, Premium probe, search, and grab jobs."""
from __future__ import annotations

import re

from huntarr import ytdlp, ytmusic_account, ytmusic_cookies
from huntarr import ytmusic_search as yt_search
from huntarr.jobs import huntarr_argv
from huntarr.web import common
from huntarr.web.context import Ctx
from huntarr.web.router import get, post
from huntarr.ytmusic_errors import YtMusicError

log = common.log
_PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")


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
    try:
        res = ytmusic_account.probe_account(ctx.cfg)
    except YtMusicError as exc:
        return ctx.error(502, str(exc))
    return ctx.json(200, res)


@post("/api/ytmusic/search")
def ytmusic_search(ctx: Ctx):
    want_id = ctx.bi("id")
    artist = ctx.b("artist")
    album = ctx.b("album")
    year = ctx.bi("year") or None
    tracks = ctx.bi("tracks") or None
    if want_id:
        with common.state(ctx.cfg) as st:
            want = st.get_want(want_id)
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
    try:
        cands = yt_search.search_albums(
            ctx.cfg,
            artist,
            album,
            year=year,
            expected_tracks=tracks,
            limit=8,
        )
    except YtMusicError as exc:
        return ctx.error(502, str(exc))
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
    cfg = ctx.cfg
    if not cfg.ytmusic_configured:
        return ctx.error(
            409,
            "HUNTARR_YTMUSIC_DROP_DIR is not configured or not mounted in this container",
        )
    if not ytdlp.ytdlp_available():
        return ctx.error(503, "yt-dlp is not available in this container")

    ids = ctx.blist("ids", int, limit=50)
    single_id = ctx.bi("id")
    if single_id and single_id not in ids:
        ids.insert(0, single_id)
    ids = [i for i in ids if i > 0]
    if not ids:
        return ctx.error(400, "want id or ids[] required")

    playlist_id = ctx.b("playlist_id")
    if playlist_id:
        if len(ids) > 1:
            return ctx.error(400, "playlist_id can only be passed for a single want")
        if not _PLAYLIST_ID_RE.match(playlist_id):
            return ctx.error(400, "invalid playlist_id")

    # Refuse lossless upgrades upfront so the job isn't wasted
    with common.state(cfg) as st:
        valid_ids: list[int] = []
        skipped_upgrades = 0
        for wid in ids:
            want = st.get_want(wid)
            if not want:
                continue
            if want.lossless_only:
                skipped_upgrades += 1
                continue
            valid_ids.append(wid)
    if not valid_ids:
        msg = (
            "lossless upgrade wants cannot use YouTube Music"
            if skipped_upgrades
            else "no matching wants found"
        )
        return ctx.error(400, msg)

    argv = ["yt-grab", *[str(i) for i in valid_ids]]
    if playlist_id:
        argv += ["--playlist-id", playlist_id]
    title = (
        f"YouTube Music grab · want #{valid_ids[0]}"
        if len(valid_ids) == 1
        else f"YouTube Music grab · {len(valid_ids)} wants"
    )
    res = common.jobs(cfg).start_local(
        kind="huntarr",
        title=title,
        argv=huntarr_argv(*argv),
        mode="run",
        exclusive="ytmusic-grab",
    )
    if res.get("ok"):
        res["queued"] = len(valid_ids)
        res["skipped_upgrades"] = skipped_upgrades
    return ctx.json(200 if res["ok"] else 409, res)
