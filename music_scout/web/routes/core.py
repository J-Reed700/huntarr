"""Status, pulse, transfers, pass history, events, art proxy, apply switch — thin HTTP adapter."""
from __future__ import annotations

import re

from music_scout.services import cover_art, system_status
from music_scout.web import common
from music_scout.web.context import Ctx
from music_scout.web.router import get, post

_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)


@get("/api/status")
def status(ctx: Ctx):
    from music_scout import __version__

    is_op = bool(ctx.user and ctx.user.can("operator"))
    return ctx.json(
        200,
        system_status.build_status(
            ctx.cfg,
            is_op=is_op,
            version=__version__,
            jobs_view=common.jobs(ctx.cfg),
        ),
    )


@get("/api/pulse")
def pulse(ctx: Ctx):
    """Everything the dashboard needs in one read."""
    is_op = bool(ctx.user and ctx.user.can("operator"))
    return ctx.json(
        200,
        system_status.build_pulse(
            ctx.cfg,
            is_op=is_op,
            jobs_view=common.jobs(ctx.cfg),
            oracle=common.library(ctx.cfg),
            album_summary_fn=common.owned_album_summary,
        ),
    )


@get("/api/transfers")
def transfers(ctx: Ctx):
    want_raw = ctx.q("raw") == "1"
    if want_raw and not (ctx.user and ctx.user.can("operator")):
        return ctx.error(403, "raw transfer data needs the operator role")
    return ctx.json(200, system_status.fetch_transfers(ctx.cfg, want_raw=want_raw))


@get("/api/pass_history")
def pass_history(ctx: Ctx):
    is_op = bool(ctx.user and ctx.user.can("operator"))
    rows = system_status.recent_passes(
        ctx.cfg, limit=ctx.qi("limit", 40, 1, 200), is_op=is_op
    )
    return ctx.json(200, {"passes": rows})


@get("/api/events")
def events(ctx: Ctx):
    return ctx.json(
        200,
        system_status.list_events(
            ctx.cfg,
            limit=ctx.qi("limit", 100, 1, 500),
            offset=ctx.qi("offset", 0, 0),
            kind=ctx.q("kind"),
        ),
    )


@get("/api/art/", prefix=True)
def art(ctx: Ctx):
    rgid = ctx.path.rsplit("/", 1)[1].lower()
    if not _UUID_RE.fullmatch(rgid):
        return ctx.error(400, "bad rgid")
    hit = cover_art.fetch_caa_art(ctx.cfg, rgid, client=common.ART_CLIENT)
    if hit is None:
        return ctx.error(404, "no art")
    raw_bytes, ctype = hit
    return ctx.send(200, raw_bytes, ctype, {"Cache-Control": "private, max-age=86400"})


@post("/api/pass")
@common.reports_pass_request
def run_pass(ctx: Ctx, ask_for_pass: common.PassAsker):
    """Run a pass now: plain -> ask the scheduler; with flags -> tracked job."""
    flags = []
    for f in (
        "skip-spotify",
        "skip-hunt",
        "skip-playlists",
        "skip-artists",
        "dry-run",
        "apply",
    ):
        if ctx.bb(f.replace("-", "_")) or ctx.bb(f):
            flags.append(f"--{f}")
    if "--dry-run" in flags and "--apply" in flags:
        return ctx.error(400, "cannot combine dry_run and apply")
    limit = ctx.bi("limit")
    if limit:
        flags += ["--limit", str(max(1, min(limit, 50)))]
    if ctx.bb("track") or flags:
        from music_scout.services.jobs.manager import PASS_EXCLUSIVE, music_scout_argv

        res = common.jobs(ctx.cfg).start_local(
            kind="music_scout",
            title="music-scout pass " + " ".join(flags),
            argv=music_scout_argv("pass", *flags),
            mode="run",
            exclusive=PASS_EXCLUSIVE,
        )
        if not res["ok"]:
            return ctx.json(409, {"error": res["error"], "detail": res["error"]})
        ask_for_pass.started()
        if res["job"].get("status") == "queued":
            return ctx.json(200, {"detail": "pass queued", "job": res["job"], "queued": True})
        return ctx.json(200, {"detail": "pass started", "job": res["job"]})
    if ask_for_pass() is common.PassRequest.FAILED:
        return ctx.error(503, "pass request could not be recorded")
    return ctx.json(200, {"detail": "pass requested (runs now or right after the current pass)"})


@post("/api/apply")
def set_apply(ctx: Ctx):
    if "apply" not in ctx.body:
        return ctx.error(400, "apply boolean required")
    return ctx.json(200, system_status.set_apply_mode(ctx.cfg, ctx.bb("apply")))


@get("/api/settings", role="operator")
def settings(ctx: Ctx):
    return ctx.json(200, system_status.build_settings(ctx.cfg))


@get("/api/services", role="operator")
def services(ctx: Ctx):
    """Container health of the pipeline neighbours (docker socket)."""
    return ctx.json(200, system_status.list_services(ctx.cfg))
