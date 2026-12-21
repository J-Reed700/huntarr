"""The beets console: thin HTTP adapter over ``beetsops`` and ``beetcmd``."""
from __future__ import annotations

import shlex

from music_scout.services.beets import cmd as beetcmd
from music_scout.services.beets import ops as beetsops
from music_scout.web import common
from music_scout.web.context import Ctx
from music_scout.web.router import get, post

# ---- pipeline ---------------------------------------------------------------

@get("/api/beets/pipeline", role="operator")
def pipeline(ctx: Ctx):
    return ctx.json(200, beetsops.pipeline_snapshot(ctx.cfg, common.jobs(ctx.cfg)))


@get("/api/beets/watcher", role="operator")
def watcher(ctx: Ctx):
    res = beetsops.watcher_view(ctx.cfg, ttl=5)
    if res is None:
        return ctx.error(503, "docker socket not mounted")
    return ctx.json(200, res)


@post("/api/beets/watcher/restart")
def watcher_restart(ctx: Ctx):
    res = beetsops.restart_watcher_cmd(ctx.cfg)
    if res is None:
        return ctx.error(503, "docker socket not mounted")
    return ctx.json(200 if res["ok"] else 502, res)


@get("/api/beets/config", role="operator")
def config(ctx: Ctx):
    res = beetsops.watcher_config_view(ctx.cfg)
    if res is None:
        return ctx.error(503, "docker socket not mounted")
    return ctx.json(200, res)


@get("/api/beets/sources", role="operator")
def sources(ctx: Ctx):
    res = beetsops.refresh_source_dirs(ctx.cfg, per_source=ctx.qi("n", 60, 1, 500))
    if res is None:
        return ctx.error(503, "docker socket not mounted")
    return ctx.json(200, res)


@get("/api/beets/source_dir", role="operator")
def source_dir(ctx: Ctx):
    res = beetsops.source_dir_view(ctx.cfg, ctx.q("source"), ctx.q("dir"))
    if res is None:
        return ctx.error(404, "unknown source/dir")
    return ctx.json(200, res)


@post("/api/beets/import")
def import_dir(ctx: Ctx):
    res = beetsops.import_dir_cmd(
        ctx.cfg, common.jobs(ctx.cfg), ctx.b("source"), ctx.b("dir")
    )
    if res is None:
        return ctx.error(503, "docker socket not mounted")
    return ctx.json(200 if res["ok"] else 409, res)


@post("/api/beets/smart_merge")
def smart_merge(ctx: Ctx):
    res = beetsops.smart_merge_cmd(
        ctx.cfg, common.jobs(ctx.cfg), ctx.b("source"), ctx.b("dir"), ctx.bb("apply")
    )
    return ctx.json(200 if res["ok"] else 409, res)


@post("/api/beets/rescan")
def rescan(ctx: Ctx):
    res = beetsops.trigger_rescan_cmd(ctx.cfg, ctx.b("app") or "all")
    if res is None:
        return ctx.error(503, "docker socket not mounted")
    return ctx.json(200 if res["ok"] else 502, res)


@post("/api/beets/maintenance")
def maintenance(ctx: Ctx):
    res = beetsops.start_maintenance_cmd(common.jobs(ctx.cfg))
    return ctx.json(200 if res["ok"] else 409, res)


# ---- quarantine ------------------------------------------------------------

@get("/api/beets/quarantine", role="operator")
def quarantine(ctx: Ctx):
    return ctx.json(
        200, beetsops.quarantine_view(ctx.cfg, refresh=ctx.q("refresh") == "1")
    )


@get("/api/beets/quarantine/entries", role="operator")
def quarantine_entries(ctx: Ctx):
    res = beetsops.quarantine_entries(
        ctx.cfg,
        ctx.q("bucket"),
        ctx.q("reason"),
        ctx.qi("offset", 0, 0),
        ctx.qi("limit", 100, 1, 500),
        ctx.q("q"),
    )
    if res is None:
        return ctx.error(404, "unknown bucket/reason")
    return ctx.json(200, res)


@get("/api/beets/quarantine/entry", role="operator")
def quarantine_entry(ctx: Ctx):
    res = beetsops.quarantine_entry(
        ctx.cfg, ctx.q("bucket"), ctx.q("reason"), ctx.q("name")
    )
    if res is None:
        return ctx.error(404, "unknown entry")
    return ctx.json(200, res)


# ---- logs ----------------------------------------------------------------

@get("/api/beets/logs", role="operator")
def logs(ctx: Ctx):
    name = ctx.q("name")
    if not name:
        return ctx.json(200, {"sources": list(beetsops.log_sources(ctx.cfg))})
    text = beetsops.read_log_view(ctx.cfg, name, ctx.qi("lines", 200, 10, 2000))
    if text is None:
        return ctx.error(404, "unknown log")
    return ctx.json(200, {"name": name, "text": text})


@get("/api/beets/report", role="operator")
def report(ctx: Ctx):
    text = beetsops.read_report(
        ctx.cfg, ctx.q("name"), ctx.qi("lines", 400, 10, 5000)
    )
    if text is None:
        return ctx.error(404, "unknown report")
    return ctx.json(200, {"name": ctx.q("name"), "text": text})


# ---- scripts --------------------------------------------------------------

@get("/api/beets/scripts", role="operator")
def scripts(ctx: Ctx):
    return ctx.json(200, beetsops.script_catalogue(common.jobs(ctx.cfg), ctx.cfg))


@post("/api/beets/scripts/run")
def scripts_run(ctx: Ctx):
    if not ctx.cfg.beets_console_available:
        return ctx.error(503, "docker socket not mounted")
    extra = ctx.body.get("args")
    res = beetsops.start_script(
        common.jobs(ctx.cfg),
        ctx.b("id"),
        apply=ctx.bb("apply"),
        date=ctx.b("date") or None,
        limit=ctx.bi("limit") or None,
        extra=extra if isinstance(extra, list) else None,
    )
    return ctx.json(200 if res["ok"] else 409, res)


# ---- the beet command desk --------------------------------------------------

@get("/api/beets/commands", role="operator")
def commands(ctx: Ctx):
    return ctx.json(
        200,
        {
            "commands": beetcmd.catalogue(),
            "soft_max": beetcmd.SOFT_MAX,
            "wrapper": " ".join(beetcmd.beet_argv(ctx.cfg)),
        },
    )


def _build(ctx: Ctx, apply: bool, for_preview: bool = False) -> list[str]:
    roots = beetcmd.allowed_roots(ctx.cfg)
    raw = ctx.b("raw")
    if raw:
        return beetcmd.build_raw(
            raw, apply=apply, for_preview=for_preview, allowed_roots=roots
        )
    opts = ctx.body.get("options") if isinstance(ctx.body.get("options"), dict) else {}
    pos = ctx.body.get("positional") if isinstance(ctx.body.get("positional"), list) else []
    return beetcmd.build(
        ctx.b("command"),
        query=ctx.b("query"),
        options=opts,
        positional=pos,
        apply=apply,
        for_preview=for_preview,
        allowed_roots=roots,
    )


@post("/api/beets/preview")
def preview(ctx: Ctx):
    """Blast radius for a command: what `beet ls` matches its query."""
    if not ctx.cfg.beets_console_available:
        return ctx.error(503, "docker socket not mounted")
    try:
        argv = _build(ctx, apply=False, for_preview=True)
    except (beetcmd.PolicyError, ValueError) as exc:
        return ctx.error(400, str(exc))
    cmd, qtoks, album = beetcmd.query_of(argv)
    if cmd is None:
        return ctx.error(400, "unknown command")
    out = {
        "argv": argv,
        "command": shlex.join(argv),
        "cls": cmd.cls,
        "query": qtoks,
        "album": album,
        "count": None,
        "sample": [],
        "needs_confirm": False,
    }
    if cmd.query == "none":
        return ctx.json(200, out)
    count, sample, rc = beetsops.count_matches_cmd(ctx.cfg, qtoks, album)
    out["count"] = count
    out["sample"] = sample
    out["exit_code"] = rc
    out["needs_confirm"] = beetcmd.needs_confirm(cmd, qtoks, count, argv)
    out["too_many"] = count > beetcmd.HARD_MAX
    if rc not in (0, None):
        out["error"] = f"beet list exited {rc}"
    return ctx.json(200, out)


@post("/api/beets/run")
def run(ctx: Ctx):
    """Run a beet command as a job (or attached when quick=true for read cmds)."""
    cfg = ctx.cfg
    if not cfg.beets_console_available:
        return ctx.error(503, "docker socket not mounted")
    apply = ctx.bb("apply")
    try:
        argv = _build(ctx, apply=apply)
    except (beetcmd.PolicyError, ValueError) as exc:
        return ctx.error(400, str(exc))
    cmd, qtoks, _album = beetcmd.query_of(argv)
    if cmd is None:
        return ctx.error(400, "unknown command")
    if cmd.cls == "mutate" and apply:
        beetsops.guard_mutation_cmd(
            cfg,
            argv,
            allow_all=ctx.bb("allow_all"),
            confirm_count=ctx.bi("confirm_count", -1),
        )
    if ctx.bb("quick") and cmd.quick:
        res = beetsops.quick_beet_cmd(cfg, argv)
        return ctx.json(200, {"quick": True, "argv": argv, **res})
    mode = "apply" if apply else ("dry-run" if cmd.cls == "mutate" else "run")
    title = f"beet {shlex.join(argv)}"
    res = common.jobs(cfg).start_beets(
        kind="beet",
        title=title[:120],
        argv=beetcmd.beet_argv(cfg) + argv,
        mode=mode,
        meta={"cmd": cmd.name, "query": " ".join(qtoks), "cls": cmd.cls},
        exclusive=(beetcmd.LIBRARY_MUTATE if apply else f"beet:{cmd.name}:{' '.join(qtoks)}")
        if cmd.cls == "mutate" else None,
    )
    if res["ok"] and cmd.cls == "mutate" and apply:
        with common.state(cfg) as st:
            st.events.log_event(
                "automation", detail=f"beet {shlex.join(argv)} started via console"
            )
    return ctx.json(200 if res["ok"] else 409, res)


@get("/api/beets/db_stats", role="operator")
def db_stats(ctx: Ctx):
    return ctx.json(200, beetsops.db_stats(ctx.cfg))
