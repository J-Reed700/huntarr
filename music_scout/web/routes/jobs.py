"""Jobs: list, detail + live log tail, cancel, re-run, music-scout CLI launcher."""
from __future__ import annotations

from typing import NotRequired, TypedDict

from music_scout.services.beets import ops as beetsops
from music_scout.services.jobs import finalizers as job_finalizers
from music_scout.services.jobs.manager import (
    PASS_EXCLUSIVE,
    Jobs,
    music_scout_args,
    music_scout_argv,
)
from music_scout.web import common
from music_scout.web.context import Ctx
from music_scout.web.router import get, post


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


# What a finished job can be started again as: a script or music_scout job here
# (rerun below), a beet command through the console's confirm. A library or
# album job is one removal or grab, not a command to repeat.
_RERUN_KINDS = frozenset({"script", "music_scout", "beet"})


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
    dry run into the real one. A music-scout CLI job runs again as it ran. A
    beet command goes back through the console, which asks to confirm what
    it touches, so it is not re-run here."""
    j = common.jobs(ctx.cfg)
    job = j.get(ctx.b("id"))
    if job is None:
        return ctx.error(404, "unknown job")
    if job["kind"] == "script":
        res = beetsops.rerun_script(
            ctx.cfg, None, j, job["meta"], apply=ctx.bb("apply")
        )
    elif job["kind"] == "music_scout":
        res = j.start_local(
            kind="music_scout", title=job["title"], argv=music_scout_argv(*music_scout_args(job["argv"])),
            mode=job["mode"], exclusive=job["meta"].get("exclusive"),
        )
    else:
        return ctx.error(409, f"a {job['kind']} job is not re-run here")
    return ctx.json(200 if res["ok"] else 409, res)


@post("/api/jobs/prune_logs")
def prune_logs(ctx: Ctx):
    return ctx.json(200, {"pruned": common.jobs(ctx.cfg).prune_logs()})


# ---- music-scout CLI launcher ----------------------------------------------

class _MusicScoutCommand(TypedDict):
    title: str
    blurb: str
    flags: NotRequired[list[str]]                # the flags the UI may pass
    ints: NotRequired[dict[str, tuple[int, int]]]  # integer options and their bounds


_MUSIC_SCOUT_CMDS: dict[str, _MusicScoutCommand] = {
    "status": {
        "title": "music-scout status",
        "blurb": "Counts + open wants, as the CLI prints them.",
    },
    "pass": {
        "title": "music-scout pass",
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
        "title": "music-scout seed-gaps",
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
        "title": "music-scout seed-upgrades",
        "blurb": "Seed lossy-only albums as lowest-priority upgrade wants.",
        "flags": ["--dry-run"],
        "ints": {"--seed-limit": (0, 5000), "--min-tracks": (1, 50)},
    },
}


@get("/api/music-scout/commands", role="operator")
def music_scout_commands(ctx: Ctx):
    return ctx.json(
        200, {"commands": [{"name": k, **v} for k, v in _MUSIC_SCOUT_CMDS.items()]}
    )


@post("/api/music-scout/run")
def music_scout_run(ctx: Ctx):
    name = ctx.b("command")
    spec = _MUSIC_SCOUT_CMDS.get(name)
    if not spec:
        return ctx.error(400, "unknown music-scout command")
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
        kind="music_scout",
        title=" ".join(["music-scout", *argv]),
        argv=music_scout_argv(*argv),
        mode="dry-run" if "--dry-run" in argv else "run",
        exclusive=PASS_EXCLUSIVE if name == "pass" else None,
    )
    return ctx.json(200 if res["ok"] else 409, res)
