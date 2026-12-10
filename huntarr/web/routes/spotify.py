"""Spotify: cache-first library management, sync control, auth hookup, playlist mirror."""
from __future__ import annotations

from huntarr import album_requests, spotify_creds, spotify_views
from huntarr import spotify as spotify_mod
from huntarr.album_requests import AlbumAsk
from huntarr.domain import spotify_want_key
from huntarr.web import common
from huntarr.web.context import Ctx
from huntarr.web.router import get, post

log = common.log


@get("/api/spotify/overview")
def overview(ctx: Ctx):
    from huntarr import spsync

    with common.state(ctx.cfg) as st:
        return ctx.json(200, spsync.overview(st, ctx.cfg))


@get("/api/spotify/playlists")
def playlists(ctx: Ctx):
    with common.state(ctx.cfg) as st:
        rows = [dict(r) for r in st.spotify.playlists()]
        per = st.sources.playlist_want_counts()
    for r in rows:
        r["wants"] = per.get(r["spotify_id"], {})
    return ctx.json(200, {"playlists": rows})


@get("/api/spotify/playlist_tracks")
def playlist_tracks(ctx: Ctx):
    pid = ctx.q("id")
    if not pid:
        return ctx.error(400, "id required")
    with common.state(ctx.cfg) as st:
        view = spotify_views.playlist_tracks(ctx.cfg, st, pid)
    if view is None:
        return ctx.error(404, "unknown playlist")
    return ctx.json(200, view)


@get("/api/spotify/saved_albums")
def saved_albums(ctx: Ctx):
    with common.state(ctx.cfg) as st:
        albums, total = spotify_views.saved_albums(
            ctx.cfg, st, ctx.q("q"), ctx.q("sort", "name"), ctx.qi("offset", 0, 0), ctx.q("filter")
        )
    return ctx.json(200, {"albums": albums, "total": total})


@get("/api/spotify/liked")
def liked(ctx: Ctx):
    with common.state(ctx.cfg) as st:
        tracks, total = spotify_views.liked(
            ctx.cfg, st, ctx.q("q"), ctx.qi("offset", 0, 0), ctx.q("filter")
        )
    return ctx.json(200, {"tracks": tracks, "total": total})


@get("/api/spotify/artists")
def sp_artists(ctx: Ctx):
    limit = ctx.qi("limit", 2000, 1, 5000)
    offset = ctx.qi("offset", 0, 0)
    with common.state(ctx.cfg) as st:
        rows, total = spotify_views.artists_page(ctx.cfg, st, ctx.q("q"), limit=limit, offset=offset)
        return ctx.json(200, {"artists": rows, "total": total})


@get("/api/spotify/album_tracks")
def album_tracks(ctx: Ctx):
    """Cached tracks of one Spotify album."""
    with common.state(ctx.cfg) as st:
        return ctx.json(200, {"tracks": spotify_views.album_tracks(st, ctx.q("id"))})


# ---- sync ----------------------------------------------------------------

@post("/api/spotify/sync")
def sync(ctx: Ctx):
    cfg = ctx.cfg
    if not cfg.spotify_configured:
        return ctx.error(400, "connect Spotify first")
    scope = ctx.b("scope") or "all"
    pid = ctx.b("id") or None
    if scope not in ("all", "playlists", "albums", "liked", "artists", "playlist"):
        return ctx.error(400, "bad scope")
    if scope == "playlist" and not pid:
        return ctx.error(400, "id required")

    from huntarr import spsync

    started, cooldown_s = spsync.start_ui_sync(
        cfg, scope, pid, ignore_cooldown=ctx.bb("ignore_cooldown"), reset=ctx.bb("reset")
    )
    if started is spsync.SyncStart.RESET_REFUSED:
        return ctx.error(409, "sync is currently running — wait before resetting")
    if started is spsync.SyncStart.RUNNING:
        return ctx.json(200, {"status": "running", "busy": True})
    if started is spsync.SyncStart.COOLDOWN:
        return ctx.json(200, {"status": "cooldown", "cooldown_s": cooldown_s})
    return ctx.json(200, {"status": "started", "scope": scope})


@post("/api/spotify/request")
@common.reports_pass_request
def request(ctx: Ctx, ask_for_pass: common.PassAsker):
    cfg = ctx.cfg
    items = ctx.body.get("items")
    if not isinstance(items, list) or not items or len(items) > 500:
        return ctx.error(400, "items: 1-500 required")
    asks: list[AlbumAsk] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        artist = str(it.get("artist", "")).strip()
        album = str(it.get("album", "")).strip()
        if not artist or not album:
            continue
        try:
            total = max(0, int(it.get("album_total") or it.get("total_tracks") or 0)) or None
        except (TypeError, ValueError):
            total = None
        try:
            year = max(0, int(it.get("year") or 0))
        except (TypeError, ValueError):
            year = 0
        key = spotify_want_key(str(it.get("album_id", "")).strip(), artist, album)
        asks.append(AlbumAsk(key, artist, album, year, total))
    with common.state(cfg) as st:
        tally = album_requests.request_albums(
            cfg,
            st,
            asks,
            source=album_requests.spotify_pick_source(ctx.b("source")),
            note="spotify pick via ui",
            force=ctx.bb("force"),
        )
    skipped_rows = [
        {"artist": ask.artist, "album": ask.album, "have": have.item_count, "expected": have.expected}
        for ask, have in tally.owned
    ]
    added = tally.added
    if added:
        ask_for_pass()
    log.info(
        "spotify pick: %d/%d album(s) requested, %d already owned",
        added,
        len(items),
        len(skipped_rows),
    )
    return ctx.json(
        200,
        {
            "added": added,
            "skipped_owned": len(skipped_rows),
            "skipped_blocked": tally.blocked,
            "skipped": skipped_rows[:20],
        },
    )


@post("/api/spotify/drop")
def sp_drop(ctx: Ctx):
    """Un-want by Spotify keys (album ids / manual keys)."""
    keys = ctx.body.get("keys")
    if not isinstance(keys, list) or not keys:
        return ctx.error(400, "keys required")
    n = 0
    with common.state(ctx.cfg) as st:
        for k in keys[:500]:
            wid = st.wants.want_id_by_key(str(k))
            if wid is not None and st.want_status.drop_want(wid, "dropped via spotify tab"):
                n += 1
    return ctx.json(200, {"dropped": n})


@post("/api/playlist_toggle")
@common.reports_pass_request
def playlist_toggle(ctx: Ctx, ask_for_pass: common.PassAsker):
    cfg = ctx.cfg
    pid, field, value = ctx.b("id"), ctx.b("field"), ctx.bb("value")
    if not pid or field not in ("hunt", "mirror"):
        return ctx.error(400, "id + field (hunt|mirror) required")
    from huntarr import spsync

    with common.state(cfg) as st:
        meta = st.spotify.playlist_meta(pid)
        toggled = spsync.toggle_playlist(cfg, st, pid, field, value)
    if toggled is None:
        return ctx.error(404, "unknown playlist")
    name, moved, added = toggled.name, toggled.moved, toggled.added
    sync_status: str | None = None
    mirror_started = False
    needs_track_sync = meta is not None and (
        meta["tracks_state"] != "ok" or not meta["tracks_synced_ts"]
    )
    if value and cfg.spotify_configured and needs_track_sync:
        started, _cool = spsync.start_ui_sync(cfg, "playlist", pid, reset=True)
        if started is spsync.SyncStart.STARTED:
            sync_status = "started"
        elif started in (spsync.SyncStart.RUNNING, spsync.SyncStart.RESET_REFUSED):
            sync_status = "running"
        elif started is spsync.SyncStart.COOLDOWN:
            sync_status = "cooldown"
    elif (
        field == "mirror"
        and value
        and not needs_track_sync
        and cfg.navidrome_user
        and cfg.sync_playlists
    ):
        from huntarr import playlist_sync

        try:
            mirror_started = playlist_sync.start_mirror_playlist(cfg, pid)
        except Exception as exc:                    # noqa: BLE001
            log.warning("on-demand playlist mirror trigger failed for %s: %s", pid, exc)
    if field == "hunt" and value:
        ask_for_pass()
    log.info(
        "playlist %r %s=%s (%d wants moved, %d new)",
        name,
        field,
        value,
        moved,
        added,
    )
    return ctx.json(
        200,
        {
            "name": name,
            "moved": moved,
            "added": added,
            "sync": sync_status,
            "sync_started": sync_status == "started",
            "mirror_started": mirror_started,
        },
    )


@post("/api/spotify/playlist_forget")
def playlist_forget(ctx: Ctx):
    """Remove a pasted/foreign playlist from huntarr's roster."""
    from huntarr import spsync

    with common.state(ctx.cfg) as st:
        forgotten = spsync.forget_playlist(st, ctx.b("id"))
    if forgotten is None:
        return ctx.error(404, "unknown playlist")
    name, n = forgotten
    return ctx.json(200, {"forgotten": name, "parked": n})


# ---- auth ----------------------------------------------------------------


@post("/api/spotify/spdc", audit=False)
@common.reports_pass_request
def spdc(ctx: Ctx, ask_for_pass: common.PassAsker):
    cfg = ctx.cfg
    sp_dc = ctx.b("sp_dc").strip('"')
    if not sp_dc:
        return ctx.error(400, "sp_dc required")
    try:
        name = spotify_mod.probe_sp_dc(sp_dc, cfg=cfg)
    except spotify_mod.SpotifyError as exc:
        return ctx.error(502, str(exc))

    spotify_creds.save_spotify_token(cfg, {"sp_dc": sp_dc})
    if ctx.user:
        ctx.record(ctx.user, "POST /api/spotify/spdc", f"user={name}")
    log.info("spotify connected via sp_dc cookie (user %s)", name)
    ask_for_pass()
    return ctx.json(200, {**cfg.spotify_readiness, "user": name})


@post("/api/spotify/creds")
def creds(ctx: Ctx):
    cid, secret = ctx.b("client_id"), ctx.b("client_secret")
    if not cid or not secret:
        return ctx.error(400, "client_id and client_secret required")
    spotify_creds.save_spotify_app(ctx.cfg, cid, secret)
    return ctx.json(200, {"saved": True})


@post("/api/spotify/creds/clear")
def clear_creds(ctx: Ctx):
    """Forget the app credentials saved in the UI; the env pair, if set,
    applies. Reports the Spotify readiness flags, as the refresh token goes
    with the app that obtained it."""
    spotify_creds.delete_spotify_app(ctx.cfg)
    return ctx.json(200, ctx.cfg.spotify_readiness)


@get("/api/spotify/auth_url", role="operator")
def auth_url(ctx: Ctx):
    cfg = ctx.cfg
    if not cfg.spotify_client_id:
        return ctx.error(400, "save client creds first")
    return ctx.json(
        200, {"url": spotify_mod.oauth_authorize_url(cfg.spotify_client_id)}
    )


@post("/api/spotify/exchange", audit=False)
@common.reports_pass_request
def exchange(ctx: Ctx, ask_for_pass: common.PassAsker):
    cfg = ctx.cfg
    code = spotify_mod.extract_oauth_code(ctx.b("url"))
    if not code:
        return ctx.error(400, "no ?code= in that URL")
    if not cfg.spotify_client_id or not cfg.spotify_client_secret:
        return ctx.error(400, "save client creds first")
    try:
        tok = spotify_mod.oauth_exchange_code(
            cfg.spotify_client_id,
            cfg.spotify_client_secret,
            code,
            cfg=cfg,
        )
    except spotify_mod.SpotifyError as exc:
        return ctx.error(502, f"spotify: {exc}")
    refresh_token = tok.get("refresh_token") if isinstance(tok, dict) else ""
    if not refresh_token:
        return ctx.error(502, "no refresh_token returned")
    spotify_creds.save_spotify_grant(cfg, refresh_token, cfg.spotify_client_id)
    if ctx.user:
        ctx.record(ctx.user, "POST /api/spotify/exchange", "oauth")
    ask_for_pass()
    return ctx.json(200, cfg.spotify_readiness)


@post("/api/spotify/disconnect")
def disconnect(ctx: Ctx):
    """Remove the sp_dc cookie and the OAuth refresh token (both flags)."""
    spotify_creds.delete_spotify_token(ctx.cfg)
    return ctx.json(200, ctx.cfg.spotify_readiness)


# ---- Navidrome playlists / radio ------------------------------------------

@post("/api/make_playlist")
def make_playlist(ctx: Ctx):
    cfg = ctx.cfg
    name = ctx.b("name")[:80]
    raw_tracks = ctx.body.get("tracks")
    if not name or not isinstance(raw_tracks, list) or not raw_tracks or len(raw_tracks) > 300:
        return ctx.error(400, "name + 1-300 tracks required")
    if not cfg.navidrome_user:
        return ctx.error(400, "Navidrome creds not set")
    pairs = [
        (str(t.get("artist", "")).strip(), str(t.get("title", "")).strip())
        for t in raw_tracks
        if isinstance(t, dict) and str(t.get("title", "")).strip()
    ]
    from huntarr.playlist_sync import create_navidrome_playlist

    res = create_navidrome_playlist(
        cfg, name, tracks=pairs, overwrite=ctx.bb("overwrite")
    )
    return ctx.json(
        200,
        {
            "ok": True,
            "name": res["name"],
            "matched": res["matched"],
            "total": len(raw_tracks),
        },
    )


@post("/api/radio")
def radio(ctx: Ctx):
    cfg = ctx.cfg
    title, artist = ctx.b("title"), ctx.b("artist")
    if not title or not artist:
        return ctx.error(400, "title + artist required")
    if not cfg.audiomuse_token:
        return ctx.error(400, "AudioMuse token not set")
    if not cfg.navidrome_user:
        return ctx.error(400, "Navidrome creds not set")
    from huntarr.playlist_sync import create_radio_playlist

    res = create_radio_playlist(cfg, title, artist)
    return ctx.json(200, {"name": res["name"], "tracks": res["matched"]})
