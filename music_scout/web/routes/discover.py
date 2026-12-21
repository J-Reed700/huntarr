"""Discovery: MusicBrainz search, artist discographies, calendar, direct
Soulseek browse."""
from __future__ import annotations

import time

import requests

from music_scout.clients import mb
from music_scout.core import domain
from music_scout.services import discover_service
from music_scout.services.discover_service import DiscoverConflictError
from music_scout.web import common
from music_scout.web.context import Ctx
from music_scout.web.router import get, post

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
            wm = st.want_queries.wants_status_map([domain.request_key(a["rgid"]) for a in albums])
        for a in albums:
            a["want"] = wm.get(domain.request_key(a["rgid"]))
        return ctx.json(200, {"albums": albums})
    except (requests.RequestException, ValueError) as exc:
        return ctx.error(502, f"musicbrainz: {exc}")


@get("/api/calendar")
def calendar(ctx: Ctx):
    with common.state(ctx.cfg) as st:
        since = time.strftime("%Y-%m-%d", time.localtime(time.time() - 120 * 86_400))
        rows = [dict(r) for r in st.artists.calendar_rows(since, "9999")]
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
        rows = st.artists.calendar_rows(today, "9999")
    ev = []
    for r in rows:
        # A year- or month-precision release whose period has begun is due
        # from today on, not on a first day already past.
        d = max(domain.period_start(r["date"]), today).replace("-", "")
        uid = _ics_escape(r["rgid"])
        summary = _ics_escape(f"{r['artist']} — {r['album']}{_unknown_day_note(r['date'])}")
        ev.append(
            f"BEGIN:VEVENT\r\nUID:{uid}@music-scout\r\nDTSTART;VALUE=DATE:{d}"
            f"\r\nSUMMARY:{summary}\r\nEND:VEVENT"
        )
    body = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//music-scout//releases//EN\r\n"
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
    from music_scout.clients.slskd_client import (
        SlskdClient,
        candidate_to_dict,
        rank_candidates,
    )

    with common.state(cfg) as st:
        banned = st.peers.banned_peers()
        rep = st.peers.peer_reputation()
    with SlskdClient(cfg.slskd_url, cfg.slskd_api_key, cfg=cfg) as slskd:
        responses = slskd.search(q, min(cfg.search_timeout, 30))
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
    try:
        res = discover_service.slskd_download(
            cfg, username=username, dir_=dir_, label=label, files=files
        )
    except DiscoverConflictError as exc:
        return ctx.error(409, str(exc))
    return ctx.json(200, res)
