"""The want queue: list, request, add, drop, retry, candidates, grab."""
from __future__ import annotations

from huntarr import album_requests, domain, hunting, link_resolver
from huntarr.album_requests import AlbumAsk, LookupFailed, Outcome
from huntarr.web import common
from huntarr.web.router import get, post
from huntarr.web.context import Ctx

log = common.log
_MAX_ENQUEUE_FILES = 500


def _blocked(ctx: Ctx, artist: str):
    return ctx.error(409, f"artist {artist!r} is on the import blocklist")


def _lookup_failed(ctx: Ctx, exc: LookupFailed):
    return ctx.error(503, str(exc), retry=True) if exc.busy else ctx.error(502, str(exc))


@get("/api/wants")
def wants(ctx: Ctx):
    statuses = [s for s in (ctx.q("status") or "").split(",") if s]
    source = ctx.q("source")
    text = ctx.q("q")
    with common.state(ctx.cfg) as st:
        rows = st.wants_query(
            statuses=statuses,
            source=source,
            text=text,
            sort=ctx.q("sort", "updated"),
            limit=ctx.qi("limit", 100, 1, 1000),
            offset=ctx.qi("offset", 0, 0),
        )
        total = st.wants_count_filtered(statuses=statuses, source=source, text=text)
        sources = st.want_sources()
    return ctx.json(200, {"wants": rows, "total": total, "sources": sources})


@get("/api/want")
def want(ctx: Ctx):
    wid = ctx.qi("id")
    with common.state(ctx.cfg) as st:
        row = st.want_row(wid)
        if row is None:
            return ctx.error(404, "unknown want")
        attempts = [dict(r) for r in st.attempt_history(wid)]
        events = [dict(r) for r in st.want_events(row["artist"], row["album"], 30)]
    lib = common.library(ctx.cfg)
    owned = None
    if lib is not None:
        res = lib.lookup_owned(
            row["artist"],
            row["album"],
            rgid=row["ident_rgid"] or None,  # learned from any of its keys, as Want.rgid
            expected_tracks=row.get("track_count"),
            min_coverage=ctx.cfg.owned_coverage,
        )
        owned = {
            "owned": res.owned,
            "have": res.item_count,
            "expected": res.expected,
            "album_id": res.album_id,
        }
    return ctx.json(
        200,
        {"want": row, "attempts": attempts, "events": events, "owned": owned},
    )


@get("/api/attempts")
def attempts(ctx: Ctx):
    with common.state(ctx.cfg) as st:
        return ctx.json(
            200, {"attempts": [dict(r) for r in st.attempt_history(ctx.qi("id"))]}
        )


@post("/api/request")
@common.reports_pass_request
def request(ctx: Ctx, ask_for_pass: common.PassAsker):
    cfg = ctx.cfg
    rgid, artist, album = ctx.b("rgid"), ctx.b("artist"), ctx.b("album")
    year = max(0, ctx.bi("year"))
    if not rgid or not artist or not album:
        return ctx.error(400, "rgid, artist, album required")
    ask = AlbumAsk(domain.request_key(rgid), artist, album, year, rgid=rgid)
    with common.state(cfg) as st:
        res = album_requests.request_album(
            cfg, st, ask, source="request", note="via ui", force=ctx.bb("force")
        )
    if res.outcome is Outcome.BLOCKED:
        return _blocked(ctx, artist)
    if res.have:
        log.info(
            "request skipped (owned): %s — %s (%d/%d)",
            artist,
            album,
            res.have.item_count,
            res.have.expected,
        )
        return ctx.json(200, {"added": False, **common.owned_payload(res.have)})
    if res.added:
        outcome = ask_for_pass()
        log.info("request queued: %s — %s (pass request %s)", artist, album, outcome)
    return ctx.json(200, {"added": res.added})


@post("/api/request_artist")
@common.reports_pass_request
def request_artist(ctx: Ctx, ask_for_pass: common.PassAsker):
    cfg = ctx.cfg
    artist_id, name = ctx.b("id"), ctx.b("name")
    if not artist_id or not name:
        return ctx.error(400, "id and name required")
    raw_types = ctx.body.get("types")
    types = (
        {str(t).strip().lower() for t in raw_types if t}
        if isinstance(raw_types, list)
        else None
    )
    try:
        with common.state(cfg) as st:
            res = album_requests.request_discography(
                cfg, st, artist_id, name, types, force=ctx.bb("force")
            )
    except album_requests.ArtistBlocked:
        return _blocked(ctx, name)
    except LookupFailed as exc:
        return _lookup_failed(ctx, exc)
    if res.added:
        ask_for_pass()
    log.info(
        "artist request: %s -> %d queued, %d already owned", name, res.added, res.skipped_owned
    )
    return ctx.json(
        200, {"added": res.added, "total": res.total, "skipped_owned": res.skipped_owned}
    )


@post("/api/request_bulk")
@common.reports_pass_request
def request_bulk(ctx: Ctx, ask_for_pass: common.PassAsker):
    cfg = ctx.cfg
    items = ctx.body.get("items")
    if not isinstance(items, list) or not items or len(items) > 200:
        return ctx.error(400, "items: 1-200 required")
    asks: list[AlbumAsk] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        rgid = str(it.get("rgid", "")).strip()
        artist = str(it.get("artist", "")).strip()
        album = str(it.get("album", "")).strip()
        if not rgid or not artist or not album:
            continue
        try:
            year = max(0, int(it.get("year") or 0))
        except (TypeError, ValueError):
            year = 0
        asks.append(AlbumAsk(domain.request_key(rgid), artist, album, year, rgid=rgid))
    with common.state(cfg) as st:
        tally = album_requests.request_albums(
            cfg, st, asks, source="request", note="bulk via ui", force=ctx.bb("force")
        )
    if tally.added:
        ask_for_pass()
    return ctx.json(
        200,
        {"added": tally.added, "skipped_owned": len(tally.owned), "skipped_blocked": tally.blocked},
    )


@post("/api/add")
@common.reports_pass_request
def add(ctx: Ctx, ask_for_pass: common.PassAsker):
    cfg = ctx.cfg
    artist, album = ctx.b("artist"), ctx.b("album")
    if not artist or not album:
        return ctx.error(400, "artist and album required")
    year = ctx.bi("year")
    tracks = ctx.bi("tracks")
    if year < 0 or tracks < 0:
        return ctx.error(400, "year and tracks must be non-negative")
    ask = AlbumAsk(domain.manual_key(artist, album), artist, album, year, tracks or None)
    with common.state(cfg) as st:
        res = album_requests.request_album(
            cfg, st, ask, source="manual", note="manual add via ui", force=ctx.bb("force")
        )
    if res.outcome is Outcome.BLOCKED:
        return _blocked(ctx, artist)
    if res.have:
        return ctx.json(200, {"added": False, **common.owned_payload(res.have)})
    if res.added:
        ask_for_pass()
    return ctx.json(200, {"added": res.added})


@post("/api/drop")
def drop(ctx: Ctx):
    want_id = ctx.body.get("id")
    ids = ctx.body.get("ids")
    if isinstance(ids, list):
        ids = [int(i) for i in ids if isinstance(i, int) and not isinstance(i, bool)][:500]
    elif isinstance(want_id, int) and not isinstance(want_id, bool):
        ids = [want_id]
    else:
        return ctx.error(400, "id or ids required")
    with common.state(ctx.cfg) as st, st.transaction():
        n = sum(st.drop_want(i, "dropped via ui") for i in ids)
    return ctx.json(200, {"dropped": n})


@post("/api/drop_source")
def drop_source(ctx: Ctx):
    """Clear a source (``kind:name``, or a bare kind for all of it): it no longer wants
    any album, and open wants no other source wants are skipped."""
    src = ctx.b("source")
    if not src:
        return ctx.error(400, "source required")
    with common.state(ctx.cfg) as st:
        n = st.clear_source(src)
        st.log_event(
            "automation", detail=f"source {src!r} CLEARED via ui: {n} wants skipped"
        )
    log.info("drop_source via ui: %r -> %d wants skipped", src, n)
    return ctx.json(200, {"dropped": n, "source": src})


@post("/api/retry")
@common.reports_pass_request
def retry(ctx: Ctx, ask_for_pass: common.PassAsker):
    want_id = ctx.body.get("id")
    ids = ctx.body.get("ids")
    if isinstance(ids, list):
        ids = [int(i) for i in ids if isinstance(i, int) and not isinstance(i, bool)][:200]
    elif isinstance(want_id, int) and not isinstance(want_id, bool):
        ids = [want_id]
    else:
        return ctx.error(400, "id required")
    n = 0
    with common.state(ctx.cfg) as st:
        for i in ids:
            n += 1 if st.retry_now(i) else 0
    if n:
        ask_for_pass()
    return ctx.json(200 if n else 404, {"retried": n})


@post("/api/want/priority")
def priority(ctx: Ctx):
    want_id = ctx.body.get("id")
    prio = ctx.bi("priority", 0)
    if not isinstance(want_id, int) or isinstance(want_id, bool):
        return ctx.error(400, "id required")
    clamped = domain.clamp_priority(prio)
    with common.state(ctx.cfg) as st:
        if not st.set_priority_by_id(want_id, clamped):
            return ctx.error(404, "unknown want")
    return ctx.json(200, {"priority": clamped})


@post("/api/want/edit")
def edit(ctx: Ctx):
    """Correct a want's artist/album/track_count."""
    want_id = ctx.body.get("id")
    if not isinstance(want_id, int) or isinstance(want_id, bool):
        return ctx.error(400, "id required")
    kwargs: dict = {}
    if ctx.b("artist"):
        kwargs["artist"] = ctx.b("artist")
    if ctx.b("album"):
        kwargs["album"] = ctx.b("album")
    if "track_count" in ctx.body:
        tc = ctx.bi("track_count")
        if tc < 0:
            return ctx.error(400, "track_count must be non-negative")
        kwargs["track_count"] = tc or None
    if "year" in ctx.body:
        yr = ctx.bi("year")
        if yr < 0:
            return ctx.error(400, "year must be non-negative")
        kwargs["year"] = yr
    if not kwargs:
        return ctx.error(400, "nothing to change")
    with common.state(ctx.cfg) as st:
        if not st.update_want_fields(want_id, **kwargs):
            return ctx.error(404, "unknown want")
    return ctx.json(200, {"updated": True})


@post("/api/candidates")
def candidates(ctx: Ctx):
    cfg = ctx.cfg
    want_id = ctx.body.get("id")
    if not isinstance(want_id, int) or isinstance(want_id, bool):
        return ctx.error(400, "id required")
    if not cfg.slskd_configured:
        return ctx.error(400, "slskd not configured")
    from huntarr.slskd_client import candidate_to_dict

    with common.state(cfg) as st:
        found = hunting.search_on_demand(cfg, st, want_id, ctx.b("text") or None)
    if found is None:
        return ctx.error(404, "unknown want")
    search = found.search
    if search.transport_error is not None:
        return ctx.error(502, f"slskd: {search.transport_error}")
    if not search.candidates and search.rejected is not None:
        return ctx.error(502, f"slskd: {search.rejected}")
    out = [candidate_to_dict(c, max_files=80, tried=found.tried) for c in search.candidates[:30]]
    return ctx.json(200, {"candidates": out, "query": search.query})


def _grab_refused(ctx: Ctx, exc: hunting.GrabRefused):
    if exc.refusal is hunting.GrabRefusal.UNKNOWN_WANT:
        return ctx.error(404, "unknown want")
    if exc.refusal is hunting.GrabRefusal.NEEDS_LOSSLESS:
        return ctx.error(400, "a lossless upgrade takes only a lossless copy")
    if exc.refusal is hunting.GrabRefusal.ALREADY_GRABBED and exc.want is not None:
        return ctx.error(
            409, f"already grabbed from {exc.want.grabbed_username} — Retry to release it first"
        )
    return ctx.error(409, "want changed meanwhile — reload and try again")


@post("/api/grab")
def grab(ctx: Ctx):
    cfg = ctx.cfg
    if not cfg.slskd_configured:
        return ctx.error(400, "slskd not configured")
    want_id = ctx.body.get("id")
    username, dir_ = ctx.b("username"), ctx.b("dir")
    files = ctx.body.get("files")
    if (
        not isinstance(want_id, int)
        or isinstance(want_id, bool)
        or not username
        or not isinstance(files, list)
        or not files
        or len(files) > _MAX_ENQUEUE_FILES
        or not all(isinstance(f, dict) and f.get("filename") for f in files)
    ):
        return ctx.error(400, f"id, username, and 1-{_MAX_ENQUEUE_FILES} files required")
    from huntarr.slskd_client import SlskdError

    try:
        with common.state(cfg) as st:
            hunting.grab_on_demand(cfg, st, want_id, username, dir_, files)
    except hunting.GrabRefused as exc:
        return _grab_refused(ctx, exc)
    except SlskdError as exc:
        return ctx.error(502, f"slskd: {exc}")
    log.info("manual grab via ui: want %d from %s", want_id, username)
    return ctx.json(200, {"grabbed": True})


@post("/api/resolve_url")
@common.reports_pass_request
def resolve_url(ctx: Ctx, ask_for_pass: common.PassAsker):
    cfg = ctx.cfg
    try:
        res = link_resolver.resolve(cfg, ctx.b("url"))
    except LookupFailed as exc:
        return _lookup_failed(ctx, exc)
    except album_requests.ArtistBlocked as exc:
        return _blocked(ctx, str(exc))
    except link_resolver.SpotifyNotConnected:
        return ctx.error(400, "connect Spotify to resolve Spotify links")
    except link_resolver.Unrecognized:
        return ctx.error(
            400,
            "unrecognized URL — MusicBrainz release-group/artist and"
            " Spotify album/track/playlist links are supported",
        )
    if res.album is not None:
        return ctx.json(200, {"kind": "album", "album": common.annotate_owned(cfg, [res.album])[0]})
    if res.artist is not None:
        return ctx.json(200, {"kind": "artist", "artist": res.artist})
    if res.kind == "queued":
        ask_for_pass()
    return ctx.json(200, {"kind": res.kind, "detail": res.detail})
