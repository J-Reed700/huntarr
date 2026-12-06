"""Spotify: cache-first library management, sync control, auth hookup, playlist mirror."""
from __future__ import annotations

import json
import tempfile
import threading
from pathlib import Path

from huntarr import blocklist, config as config_mod, spotify as spotify_mod
from huntarr.domain import OPEN_STATUSES, manual_key, norm_artist
from huntarr.http_client import HttpError, HttpSession, default_user_agent
from huntarr.web import common
from huntarr.web.router import get, post
from huntarr.web.context import Ctx

log = common.log
_SYNC_LOCK = threading.Lock()


def _want_key(album_id: str, artist: str, album: str) -> str:
    return album_id or manual_key(artist, album)


@get("/api/spotify/overview")
def overview(ctx: Ctx):
    from huntarr import spsync

    with common.state(ctx.cfg) as st:
        ov = spsync.overview(st, ctx.cfg)
        pls = st.playlists()
        ov["playlists"] = {
            "total": len(pls),
            "hunting": sum(1 for p in pls if p["hunt"]),
            "mirroring": sum(1 for p in pls if p["mirror"]),
        }
        ov["wants_from_spotify"] = st.spotify_want_counts()
    return ctx.json(200, ov)


@get("/api/spotify/playlists")
def playlists(ctx: Ctx):
    with common.state(ctx.cfg) as st:
        rows = [dict(r) for r in st.playlists()]
        per = st.playlist_want_counts()
    for r in rows:
        r["wants"] = per.get(r["spotify_id"], {})
    return ctx.json(200, {"playlists": rows})


@get("/api/spotify/playlist_tracks")
def playlist_tracks(ctx: Ctx):
    pid = ctx.q("id")
    if not pid:
        return ctx.error(400, "id required")
    with common.state(ctx.cfg) as st:
        meta = st.playlist_meta(pid)
        if not meta:
            return ctx.error(404, "unknown playlist")
        tracks = [dict(r) for r in st.sp_playlist_track_rows(pid)]
        wm = st.wants_status_map(
            [
                _want_key(t.get("album_id", ""), t["artist"], t["album"])
                for t in tracks
            ]
        )
    for t in tracks:
        k = _want_key(t.get("album_id", ""), t["artist"], t["album"])
        t["liked"] = bool(t.pop("liked_gen", 0))
        t["want_key"] = k
        t["want"] = wm.get(k)
    common.annotate_sp_owned(ctx.cfg, tracks)
    albums: dict[str, dict] = {}
    for t in tracks:
        k = t["want_key"]
        a = albums.setdefault(
            k,
            {
                "key": k,
                "want_key": k,
                "artist": t["artist"],
                "album": t["album"],
                "album_id": t.get("album_id", ""),
                "beets_album_id": t.get("beets_album_id"),
                "year": t.get("year"),
                "album_total": t.get("album_total"),
                "tracks": 0,
                "owned": t.get("owned", False),
                "have": t.get("have", 0),
                "expected": t.get("expected"),
                "want": t["want"],
            },
        )
        a["tracks"] += 1
    summary = {
        "tracks": len(tracks),
        "owned": sum(1 for t in tracks if t.get("owned")),
        "wanted": sum(
            1
            for t in tracks
            if (t["want"] or {}).get("status") in OPEN_STATUSES
        ),
        "albums": len(albums),
        "albums_owned": sum(1 for a in albums.values() if a.get("owned")),
        "albums_wanted": sum(
            1
            for a in albums.values()
            if (a["want"] or {}).get("status") in OPEN_STATUSES
        ),
    }
    return ctx.json(
        200,
        {
            "id": pid,
            "name": meta["name"],
            "track_count": meta["track_count"],
            "state": meta["tracks_state"],
            "synced_ts": meta["tracks_synced_ts"],
            "hunt": bool(meta["hunt"]),
            "mirror": bool(meta["mirror"]),
            "tracks": tracks,
            "albums": list(albums.values()),
            "summary": summary,
        },
    )


def _filter_rows(rows: list[dict], filt: str) -> list[dict]:
    if filt == "owned":
        return [r for r in rows if r.get("owned")]
    if filt == "missing":
        return [
            r
            for r in rows
            if not r.get("owned")
            and (r.get("want") or {}).get("status") not in OPEN_STATUSES
        ]
    if filt == "wanted":
        return [
            r
            for r in rows
            if (r.get("want") or {}).get("status") in OPEN_STATUSES
        ]
    if filt == "partial":
        return [r for r in rows if not r.get("owned") and (r.get("have") or 0) > 0]
    return rows


@get("/api/spotify/saved_albums")
def saved_albums(ctx: Ctx):
    q, sort = ctx.q("q"), ctx.q("sort", "name")
    offset = ctx.qi("offset", 0, 0)
    filt = ctx.q("filter")
    with common.state(ctx.cfg) as st:
        if filt:
            rows, total = st.sp_saved_album_rows(q, sort, 5000, 0)
        else:
            rows, total = st.sp_saved_album_rows(q, sort, 100, offset)
        albums = [dict(r) for r in rows]
        wm = st.wants_status_map([a["album_id"] for a in albums])
    common.annotate_sp_owned(ctx.cfg, albums, album_key="name")
    for a in albums:
        a["want_key"] = a["album_id"]
        a["want"] = wm.get(a["album_id"])
    if filt:
        albums = _filter_rows(albums, filt)
        total = len(albums)
        albums = albums[offset : offset + 100]
    return ctx.json(200, {"albums": albums, "total": total})


@get("/api/spotify/liked")
def liked(ctx: Ctx):
    q = ctx.q("q")
    offset = ctx.qi("offset", 0, 0)
    filt = ctx.q("filter")
    with common.state(ctx.cfg) as st:
        if filt:
            rows, total = st.sp_liked_rows(q, 20000, 0)
        else:
            rows, total = st.sp_liked_rows(q, 100, offset)
        tracks = [dict(r) for r in rows]
        wm = st.wants_status_map(
            [
                _want_key(t.get("album_id", ""), t["artist"], t["album"])
                for t in tracks
            ]
        )
    for t in tracks:
        k = _want_key(t.get("album_id", ""), t["artist"], t["album"])
        t["liked"] = True
        t["want_key"] = k
        t["want"] = wm.get(k)
    common.annotate_sp_owned(ctx.cfg, tracks)
    if filt:
        tracks = _filter_rows(tracks, filt)
        total = len(tracks)
        tracks = tracks[offset : offset + 100]
    return ctx.json(200, {"tracks": tracks, "total": total})


@get("/api/spotify/artists")
def sp_artists(ctx: Ctx):
    q = ctx.q("q")
    with common.state(ctx.cfg) as st:
        rows = st.sp_artist_rows(q)
        followed = {
            norm_artist(r["name"]): r["mbid"] for r in st.followed_artists()
        }
    lib = common.library(ctx.cfg)
    out = []
    for r in rows:
        n = norm_artist(r["name"])
        out.append(
            {
                "artist_id": r["artist_id"],
                "name": r["name"],
                "genres": r["genres"],
                "huntarr_followed": n in followed,
                "huntarr_mbid": followed.get(n, ""),
            }
        )
    if lib is not None:
        counts = lib.artist_album_counts()
        for o in out:
            o["library_albums"] = counts.get(norm_artist(o["name"]), 0)
    return ctx.json(200, {"artists": out})


@get("/api/spotify/album_tracks")
def album_tracks(ctx: Ctx):
    """Cached tracks of one Spotify album."""
    aid = ctx.q("id")
    with common.state(ctx.cfg) as st:
        rows = [dict(r) for r in st.sp_album_track_rows(aid)]
    for t in rows:
        t["liked"] = bool(t.pop("liked_gen", 0))
    return ctx.json(200, {"tracks": rows})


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

    ignore_cd = ctx.bb("ignore_cooldown")
    reset = ctx.bb("reset")
    busy_msg = "sync is currently running — wait before resetting"

    # sp_sync.lock decides whether a sync is running. _SYNC_LOCK is held for
    # a UI worker's whole life so a second click cannot start another one
    # before the first has taken sp_sync.lock.
    if not _SYNC_LOCK.acquire(blocking=False):
        if reset:
            return ctx.error(409, busy_msg)
        return ctx.json(200, {"status": "running", "busy": True})
    started = False
    try:
        busy = spsync.is_sync_busy(cfg)
        if reset and busy:
            return ctx.error(409, busy_msg)
        with common.state(cfg) as st:
            cool = spsync.cooldown_remaining(st)
            if reset and spsync.get_job(st):
                st.set_meta(spsync.JOB_META, "")
        if cool > 0 and not ignore_cd:
            return ctx.json(200, {"status": "cooldown", "cooldown_s": cool})
        if busy:
            return ctx.json(200, {"status": "running", "busy": True})

        def _work() -> None:
            try:
                spsync.run_sync_job(
                    cfg,
                    scope,
                    pid,
                    budget_s=840,
                    max_requests=80,
                    ignore_cooldown=ignore_cd,
                )
            except Exception as exc:                    # noqa: BLE001
                log.warning("ui-triggered sync run failed: %s", exc)
            finally:
                _SYNC_LOCK.release()

        threading.Thread(target=_work, daemon=True, name="sp-sync").start()
        started = True
    finally:
        if not started:
            _SYNC_LOCK.release()
    return ctx.json(200, {"status": "started", "scope": scope})


@post("/api/spotify/request")
@common.reports_pass_request
def request(ctx: Ctx, ask_for_pass: common.PassAsker):
    cfg = ctx.cfg
    items = ctx.body.get("items")
    if not isinstance(items, list) or not items or len(items) > 500:
        return ctx.error(400, "items: 1-500 required")
    force = ctx.bb("force")
    source = ctx.b("source") or "request"
    if source.startswith("playlist:"):
        # A pick from a playlist view is the user's request; the playlist itself wants
        # only what its sync links by id.
        source = "request:" + source.removeprefix("playlist:")
    elif source not in ("saved_albums", "liked"):
        source = "request"
    skipped_rows: list[dict] = []
    added = blocked = 0
    with common.state(cfg) as st:
        for it in items:
            if not isinstance(it, dict):
                continue
            artist = str(it.get("artist", "")).strip()
            album = str(it.get("album", "")).strip()
            if not artist or not album:
                continue
            if blocklist.is_blocked(artist, cfg):
                blocked += 1
                continue
            key = _want_key(str(it.get("album_id", "")).strip(), artist, album)
            try:
                total = max(0, int(it.get("album_total") or it.get("total_tracks") or 0)) or None
            except (TypeError, ValueError):
                total = None
            try:
                year = max(0, int(it.get("year") or 0))
            except (TypeError, ValueError):
                year = 0
            if not force:
                have = common.already_have(cfg, artist, album, total=total)
                if have:
                    skipped_rows.append(
                        {
                            "artist": artist,
                            "album": album,
                            "have": have.item_count,
                            "expected": have.expected,
                        }
                    )
                    continue
            if st.upsert_want(key, artist, album, year, total, source, resurrect=True, cfg=cfg):
                added += 1
                st.log_event("request", artist, album, "spotify pick via ui")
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
            "skipped_blocked": blocked,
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
            wid = st.want_id_by_key(str(k))
            if wid is not None and st.set_status(
                wid, "skipped", "dropped via spotify tab", from_statuses=OPEN_STATUSES
            ):
                n += 1
    return ctx.json(200, {"dropped": n})


@post("/api/playlist_toggle")
@common.reports_pass_request
def playlist_toggle(ctx: Ctx, ask_for_pass: common.PassAsker):
    cfg = ctx.cfg
    pid, field, value = ctx.b("id"), ctx.b("field"), ctx.bb("value")
    if not pid or field not in ("hunt", "mirror"):
        return ctx.error(400, "id + field (hunt|mirror) required")
    with common.state(cfg) as st:
        # ``moved``: wants already linked to the playlist that hunt on queues (or hunt
        # off idles); ``added``: albums its sync then queues (new, or newly linked).
        with st.transaction():
            before = st.queued_count("playlist", pid)
            name = st.set_playlist_flag(pid, field, value)
            moved = abs(st.queued_count("playlist", pid) - before)
        if name is None:
            return ctx.error(404, "unknown playlist")
        added = 0
        if field == "hunt" and value:
            from huntarr import spsync

            added = spsync.ingest_playlist_wants(cfg, st, pid, name)
            st.log_event(
                "automation",
                detail=(
                    f"hunt ON for playlist {name!r}: {added} new want(s),"
                    f" {moved} back in the queue"
                ),
            )
            ask_for_pass()
    log.info(
        "playlist %r %s=%s (%d wants moved, %d new)",
        name,
        field,
        value,
        moved,
        added,
    )
    return ctx.json(200, {"name": name, "moved": moved, "added": added})


@post("/api/spotify/playlist_forget")
def playlist_forget(ctx: Ctx):
    """Remove a pasted/foreign playlist from huntarr's roster."""
    pid = ctx.b("id")
    with common.state(ctx.cfg) as st:
        meta = st.playlist_meta(pid)
        if not meta:
            return ctx.error(404, "unknown playlist")
        name = meta["name"]
        with st.transaction():
            before = st.queued_count("playlist", pid)
            st.sp_delete_playlist(pid)
            n = before - st.queued_count("playlist", pid)
        st.log_event(
            "automation", detail=f"playlist {name!r} forgotten via ui ({n} wants idle)"
        )
    return ctx.json(200, {"forgotten": name, "parked": n})


# ---- auth ----------------------------------------------------------------


@post("/api/spotify/spdc", audit=False)
@common.reports_pass_request
def spdc(ctx: Ctx, ask_for_pass: common.PassAsker):
    cfg = ctx.cfg
    sp_dc = ctx.b("sp_dc").strip('"')
    if not sp_dc:
        return ctx.error(400, "sp_dc required")
    from huntarr.spotify import SpotifyClient, SpotifyError

    name = "?"
    with tempfile.TemporaryDirectory() as td:
        probe_file = Path(td) / "probe_token.json"
        config_mod.save_spotify_token(probe_file, {"sp_dc": sp_dc})
        try:
            with SpotifyClient("", "", probe_file, proxy=cfg.spotify_proxy) as probe:
                probe.get_access_token(force_refresh=True)
                try:
                    me = probe.me()
                    name = me.get("display_name") or me.get("id") or "?"
                except SpotifyError:
                    name = "(profile rate-limited — cookie is valid)"
        except SpotifyError as exc:
            return ctx.error(502, str(exc))

    config_mod.save_spotify_token(cfg, {"sp_dc": sp_dc})
    if ctx.user:
        with ctx.auth() as a:
            a.audit.record(ctx.user, "POST /api/spotify/spdc", f"user={name}", "", ctx.ip)
    log.info("spotify connected via sp_dc cookie (user %s)", name)
    ask_for_pass()
    return ctx.json(200, {**cfg.spotify_readiness, "user": name})


@post("/api/spotify/creds")
def creds(ctx: Ctx):
    cid, secret = ctx.b("client_id"), ctx.b("client_secret")
    if not cid or not secret:
        return ctx.error(400, "client_id and client_secret required")
    config_mod.save_spotify_app(ctx.cfg, cid, secret)
    return ctx.json(200, {"saved": True})


@post("/api/spotify/creds/clear")
def clear_creds(ctx: Ctx):
    """Forget the app credentials saved in the UI; the env pair, if set,
    applies. Reports the Spotify readiness flags, as the refresh token goes
    with the app that obtained it."""
    config_mod.delete_spotify_app(ctx.cfg)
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
            proxy=cfg.spotify_proxy,
        )
    except spotify_mod.SpotifyError as exc:
        return ctx.error(502, f"spotify: {exc}")
    refresh_token = tok.get("refresh_token") if isinstance(tok, dict) else ""
    if not refresh_token:
        return ctx.error(502, "no refresh_token returned")
    config_mod.save_spotify_grant(cfg, refresh_token, cfg.spotify_client_id)
    if ctx.user:
        with ctx.auth() as a:
            a.audit.record(ctx.user, "POST /api/spotify/exchange", "oauth", "", ctx.ip)
    ask_for_pass()
    return ctx.json(200, cfg.spotify_readiness)


@post("/api/spotify/disconnect")
def disconnect(ctx: Ctx):
    """Remove the sp_dc cookie and the OAuth refresh token (both flags)."""
    config_mod.delete_spotify_token(ctx.cfg)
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
    if not res.get("ok"):
        return ctx.error(int(res.get("status", 502)), res.get("error", "navidrome error"))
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
    try:
        with HttpSession(timeout=25, user_agent=default_user_agent(cfg)) as http:
            similar = http.get_json(
                f"{cfg.audiomuse_url}/api/similar_tracks",
                params={"title": title, "artist": artist, "n": 40},
                headers={"Authorization": f"Bearer {cfg.audiomuse_token}"},
            )
    except HttpError as exc:
        if exc.status and exc.status >= 400:
            return ctx.error(502, f"AudioMuse: {exc.status} — track may not be analyzed yet")
        return ctx.error(502, f"AudioMuse: {exc}")
    ids = [
        str(s["item_id"])
        for s in (similar if isinstance(similar, list) else [])
        if isinstance(s, dict) and s.get("item_id")
    ]
    if not ids:
        return ctx.error(502, "no sonic neighbors yet — analysis still running")
    from huntarr.playlist_sync import create_navidrome_playlist

    name = f"Radio · {title[:40]}"
    res = create_navidrome_playlist(cfg, name, song_ids=ids, overwrite=True)
    if not res.get("ok"):
        return ctx.error(int(res.get("status", 502)), res.get("error", "navidrome error"))
    return ctx.json(200, {"name": res["name"], "tracks": res["matched"]})
