"""Jobs: list, detail + live log tail, cancel, re-run, huntarr CLI launcher."""
from __future__ import annotations

from typing import NotRequired, TypedDict

from huntarr import beetsops, job_finalizers
from huntarr.dockerctl import DockerClient
from huntarr.jobs import PASS_EXCLUSIVE, Jobs, huntarr_args, huntarr_argv
from huntarr.web import common
from huntarr.web.context import Ctx
from huntarr.web.router import get, post


@get("/api/jobs", role="operator")
def jobs(ctx: Ctx):
    j = common.jobs(ctx.cfg)
    rows = j.list(
        limit=ctx.qi("limit", 60, 1, 400),
        kind=ctx.q("kind"),
        status=ctx.q("status"),
        offset=ctx.qi("offset", 0, 0),
    )
    running = [r for r in rows if r["status"] == "running"]
    for r in running:
        t = j.tail(r["id"], lines=30)
        r["progress"] = t["progress"] if t else None
    return ctx.json(200, {"jobs": rows, "running": j.running_count(), "queued": j.queued_count()})


# What a finished job can be started again as: a script or huntarr job here
# (rerun below), a beet command through the console's confirm. A library or
# album job is one removal or grab, not a command to repeat.
_RERUN_KINDS = frozenset({"script", "huntarr", "beet"})


@get("/api/jobs/tail", role="operator")
def tail(ctx: Ctx):
    res = common.jobs(ctx.cfg).tail(
        ctx.q("id"), lines=ctx.qi("lines", 200, 10, 4000)
    )
    if res is None:
        return ctx.error(404, "unknown job")
    res["job"]["rerun"] = res["job"]["kind"] in _RERUN_KINDS
    return ctx.json(200, res)


@post("/api/jobs/cancel")
def cancel(ctx: Ctx):
    res = Jobs(ctx.cfg, finalizers=job_finalizers.REGISTRY).cancel(
        ctx.b("id"), force=ctx.bb("force")
    )
    return ctx.json(200 if res["ok"] else 409, res)


@post("/api/jobs/rerun")
def rerun(ctx: Ctx):
    """Start a job again from what it recorded. ``apply`` turns a script's
    dry run into the real one. A huntarr CLI job runs again as it ran. A
    beet command goes back through the console, which asks to confirm what
    it touches, so it is not re-run here."""
    j = common.jobs(ctx.cfg)
    job = j.get(ctx.b("id"))
    if job is None:
        return ctx.error(404, "unknown job")
    if job["kind"] == "script":
        res = beetsops.rerun_script(
            ctx.cfg, DockerClient(ctx.cfg.docker_sock), j, job["meta"], apply=ctx.bb("apply")
        )
    elif job["kind"] == "huntarr":
        res = j.start_local(
            kind="huntarr", title=job["title"], argv=huntarr_argv(*huntarr_args(job["argv"])),
            mode=job["mode"], exclusive=job["meta"].get("exclusive"),
        )
    else:
        return ctx.error(409, f"a {job['kind']} job is not re-run here")
    return ctx.json(200 if res["ok"] else 409, res)


@post("/api/jobs/prune_logs")
def prune_logs(ctx: Ctx):
    return ctx.json(200, {"pruned": common.jobs(ctx.cfg).prune_logs()})


# ---- huntarr CLI launcher --------------------------------------------------

class _HuntarrCommand(TypedDict):
    title: str
    blurb: str
    flags: NotRequired[list[str]]                # the flags the UI may pass
    ints: NotRequired[dict[str, tuple[int, int]]]  # integer options and their bounds


_HUNTARR_CMDS: dict[str, _HuntarrCommand] = {
    "status": {
        "title": "huntarr status",
        "blurb": "Counts + open wants, as the CLI prints them.",
    },
    "pass": {
        "title": "huntarr pass",
        "blurb": "One full pass now (sync -> reconcile -> hunt -> mirror), tracked with a log.",
        "flags": [
            "--dry-run",
            "--apply",
            "--skip-spotify",
            "--skip-hunt",
            "--skip-playlists",
            "--skip-artists",
        ],
        "ints": {"--limit": (0, 50)},
    },
    "seed-gaps": {
        "title": "huntarr seed-gaps",
        "blurb": "Seed every partial album in beets as a gap-fill want.",
        "flags": ["--dry-run"],
        "ints": {
            "--seed-limit": (0, 5000),
            "--min-missing": (1, 50),
            "--min-expected": (1, 100),
            "--max-expected": (2, 500),
        },
    },
    "seed-upgrades": {
        "title": "huntarr seed-upgrades",
        "blurb": "Seed lossy-only albums as lowest-priority upgrade wants.",
        "flags": ["--dry-run"],
        "ints": {"--seed-limit": (0, 5000), "--min-tracks": (1, 50)},
    },
}


@get("/api/huntarr/commands", role="operator")
def huntarr_commands(ctx: Ctx):
    return ctx.json(
        200, {"commands": [{"name": k, **v} for k, v in _HUNTARR_CMDS.items()]}
    )


@post("/api/huntarr/run")
def huntarr_run(ctx: Ctx):
    name = ctx.b("command")
    spec = _HUNTARR_CMDS.get(name)
    if not spec:
        return ctx.error(400, "unknown huntarr command")
    raw_flags = ctx.body.get("flags")
    if raw_flags is not None and not isinstance(raw_flags, list):
        return ctx.error(400, "flags must be a list")
    raw_ints = ctx.body.get("ints")
    if raw_ints is not None and not isinstance(raw_ints, dict):
        return ctx.error(400, "ints must be an object")
    argv = [name]
    seen_flags: set[str] = set()
    for f in raw_flags or ():
        if f in spec.get("flags", []) and f not in seen_flags:
            seen_flags.add(f)
            argv.append(f)
    if "--dry-run" in seen_flags and "--apply" in seen_flags:
        return ctx.error(400, "cannot combine --dry-run and --apply")
    for k, v in (raw_ints or {}).items():
        lim = spec.get("ints", {}).get(k)
        if lim is None:
            continue
        if isinstance(v, bool) or not isinstance(v, (int, str)):
            return ctx.error(400, f"{k} must be an integer")
        try:
            iv = int(v)
        except ValueError:
            return ctx.error(400, f"{k} must be an integer")
        if iv < lim[0] or iv > lim[1]:
            return ctx.error(400, f"{k} must be between {lim[0]} and {lim[1]}")
        if iv:
            argv += [k, str(iv)]
    if ctx.bb("verbose"):
        argv.append("-v")
    res = common.jobs(ctx.cfg).start_local(
        kind="huntarr",
        title=" ".join(["huntarr", *argv]),
        argv=huntarr_argv(*argv),
        mode="dry-run" if "--dry-run" in argv else "run",
        exclusive=PASS_EXCLUSIVE if name == "pass" else None,
    )
    return ctx.json(200 if res["ok"] else 409, res)
