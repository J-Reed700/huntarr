"""Discovery: MusicBrainz search, artist discographies, calendar, direct
Soulseek browse."""
from __future__ import annotations

import sqlite3
import time

import requests

from huntarr import db, domain, mb
from huntarr.web import common
from huntarr.web.router import get, post
from huntarr.web.context import Ctx

log = common.log
_MAX_ENQUEUE_FILES = 500


def _ics_escape(val: str) -> str:
    """Escape text per RFC 5545 §3.3.11."""
    return (
        (val or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", " ")
        .replace("\n", " ")
        .replace("\r", " ")
    )


@get("/api/search")
def search(ctx: Ctx):
    kind = ctx.q("kind", "album")
    q = ctx.q("q")
    if len(q) < 2:
        return ctx.error(400, "query too short")
    if kind not in ("album", "artist", "song"):
        return ctx.error(400, "bad kind")
    try:
        page = mb.search_page(kind, q, ctx.qi("offset", 0, 0), cfg=ctx.cfg)
        if kind != "artist":
            page["results"] = common.annotate_owned(ctx.cfg, page["results"])
        return ctx.json(200, page)
    except mb.MBUnavailable as exc:
        log.info("mb search deferred: %s", exc)
        return ctx.json(503, {"error": "MusicBrainz is busy", "retry": True})
    except (requests.RequestException, ValueError) as exc:
        return ctx.error(502, f"musicbrainz: {exc}")


@get("/api/artist_albums")
def artist_albums(ctx: Ctx):
    artist_id, name = ctx.q("id"), ctx.q("name")
    if not artist_id:
        return ctx.error(400, "id required")
    try:
        albums = mb.artist_release_groups(artist_id, cfg=ctx.cfg)
        for a in albums:
            a["artist"] = name
        albums = common.annotate_owned(ctx.cfg, albums)
        with common.state(ctx.cfg) as st:
            wm = st.wants_status_map([domain.request_key(a["rgid"]) for a in albums])
        for a in albums:
            a["want"] = wm.get(domain.request_key(a["rgid"]))
        return ctx.json(200, {"albums": albums})
    except mb.MBUnavailable:
        return ctx.json(503, {"error": "MusicBrainz is busy", "retry": True})
    except (requests.RequestException, ValueError) as exc:
        return ctx.error(502, f"musicbrainz: {exc}")


@get("/api/calendar")
def calendar(ctx: Ctx):
    with common.state(ctx.cfg) as st:
        since = time.strftime("%Y-%m-%d", time.localtime(time.time() - 120 * 86_400))
        rows = [dict(r) for r in st.calendar_rows(since, "9999")]
    today = time.strftime("%Y-%m-%d")
    upcoming = [r for r in rows if r["date"][:10] > today]
    recent = [r for r in rows if r["date"][:10] <= today][::-1]
    common.annotate_owned(ctx.cfg, upcoming)
    common.annotate_owned(ctx.cfg, recent)
    return ctx.json(200, {"upcoming": upcoming, "recent": recent})


def _unknown_day_note(mb_date: str) -> str:
    """" (2026, day unknown)" or " (Mar 2026, day unknown)" for a release
    dated only to its year or month; "" for a full date."""
    d = mb_date[:10]
    if len(d) == 4:
        return f" ({d}, day unknown)"
    if len(d) == 7:
        return f" ({time.strftime('%b %Y', time.strptime(d, '%Y-%m'))}, day unknown)"
    return ""


@get("/calendar.ics")
def calendar_ics(ctx: Ctx):
    today = time.strftime("%Y-%m-%d")
    with common.state(ctx.cfg) as st:
        rows = st.calendar_rows(today, "9999")
    ev = []
    for r in rows:
        # A year- or month-precision release whose period has begun is due
        # from today on, not on a first day already past.
        d = max(domain.period_start(r["date"]), today).replace("-", "")
        uid = _ics_escape(r["rgid"])
        summary = _ics_escape(f"{r['artist']} — {r['album']}{_unknown_day_note(r['date'])}")
        ev.append(
            f"BEGIN:VEVENT\r\nUID:{uid}@huntarr\r\nDTSTART;VALUE=DATE:{d}"
            f"\r\nSUMMARY:{summary}\r\nEND:VEVENT"
        )
    body = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//huntarr//releases//EN\r\n"
        + "\r\n".join(ev)
        + "\r\nEND:VCALENDAR\r\n"
    )
    return ctx.send(200, body.encode("utf-8"), "text/calendar; charset=utf-8")


@post("/api/slskd_search")
def slskd_search(ctx: Ctx):
    cfg = ctx.cfg
    q = ctx.b("q")
    if len(q) < 2:
        return ctx.error(400, "query too short")
    if not cfg.slskd_configured:
        return ctx.error(400, "slskd not configured")
    from huntarr.slskd_client import SlskdClient, SlskdError, candidate_to_dict, rank_candidates

    with common.state(cfg) as st:
        banned = st.banned_peers()
        rep = st.peer_reputation()
    try:
        with SlskdClient(cfg.slskd_url, cfg.slskd_api_key, cfg=cfg) as slskd:
            responses = slskd.search(q, min(cfg.search_timeout, 30))
    except SlskdError as exc:
        return ctx.error(502, f"slskd: {exc}")
    ranked = rank_candidates(
        responses,
        None,
        0.1,
        10.0,
        cfg.prefer_lossless,
        set(),
        min_bitrate=cfg.min_bitrate,
        banned=banned,
        min_files=1,
        reputation=rep,
    )
    out = [candidate_to_dict(c, max_files=120) for c in ranked[:60]]
    return ctx.json(200, {"candidates": out})


@post("/api/slskd_download")
def slskd_download(ctx: Ctx):
    cfg = ctx.cfg
    if not cfg.slskd_configured:
        return ctx.error(400, "slskd not configured")
    username, dir_, label = ctx.b("username"), ctx.b("dir"), ctx.b("label")
    files = ctx.body.get("files")
    if (
        not username
        or not isinstance(files, list)
        or not files
        or len(files) > _MAX_ENQUEUE_FILES
        or not all(isinstance(f, dict) and f.get("filename") for f in files)
    ):
        return ctx.error(400, f"username + 1-{_MAX_ENQUEUE_FILES} files required")
    from huntarr.slskd_client import SlskdClient, SlskdError

    def enqueue() -> None:
        with SlskdClient(cfg.slskd_url, cfg.slskd_api_key, cfg=cfg) as slskd:
            slskd.enqueue(username, files)

    leaf = domain.dir_leaf(dir_) or "download"
    key = domain.browse_key(username, leaf)
    with common.state(cfg) as st:
        # Tracked as a want claimed before the enqueue, so a grab already in flight is
        # never overwritten and a refused enqueue hands the want back (DATA-8).
        with st.transaction():
            st.upsert_want(key, label or username, leaf, 0, len(files), "browse", cfg=cfg)
            w = st.want_by_key(key)
            if w is not None and w.status == "grabbed":
                return ctx.error(409, f"already grabbed from {w.grabbed_username} — Retry to release it first")
            if w is not None and not st.claim_grab(w.id, username, dir_, from_statuses=(w.status,)):
                return ctx.error(409, "want changed meanwhile — reload and try again")
        try:
            if w is None:  # a blocked artist: downloaded as asked, but not tracked
                enqueue()
            else:
                with st.claim_held(w.id, username, dir_, to_status=w.status):
                    enqueue()
        except SlskdError as exc:
            return ctx.error(502, f"slskd: {exc}")
        if w is not None:
            st.record_grab(w.id, username, dir_)
        try:
            st.record_peer_grab(username)
        except sqlite3.OperationalError as exc:
            # Sent already: a busy DB loses only the count. The retryable 503 it would
            # answer re-sends a blocked artist's download, which no claim tracks.
            if not db.is_busy(exc):
                raise
            log.warning("browse download from %s sent; peer grab not counted: %s", username, exc)
    log.info("browse download: %s from %s (%d files)", leaf, username, len(files))
    return ctx.json(200, {"queued": len(files)})
