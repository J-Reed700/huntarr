"""Automation programs, tunables, peers (ban/unban/reputation), backups."""
from __future__ import annotations

from huntarr import backup_service, ui_settings
from huntarr.backup_service import BackupCooldownError, BackupFailedError
from huntarr.web import common
from huntarr.web.context import Ctx
from huntarr.web.router import get, post

log = common.log


@get("/api/automation", role="operator")
def automation(ctx: Ctx):
    return ctx.json(
        200,
        backup_service.automation_overview(ctx.cfg, force_counts=(ctx.q("count") == "1")),
    )


@post("/api/automation/settings")
def settings(ctx: Ctx):
    updates = ctx.body if isinstance(ctx.body, dict) else {}
    applied = ui_settings.save_tunables(ctx.cfg, updates)
    if not applied:
        return ctx.error(400, "no valid settings in body")
    log.info("automation settings updated via ui: %s", applied)
    return ctx.json(200, {"applied": applied})


@post("/api/automation/program")
def program(ctx: Ctx):
    res = backup_service.run_program_action(
        ctx.cfg,
        ctx.b("program"),
        ctx.b("action"),
        limit=max(0, ctx.bi("limit", 0)),
    )
    return ctx.json(200, res)


# ---- peers -----------------------------------------------------------------

@get("/api/peers", role="operator")
def peers(ctx: Ctx):
    return ctx.json(200, backup_service.list_peers(ctx.cfg))


@post("/api/ban")
def ban(ctx: Ctx):
    username = ctx.b("username")
    if not username:
        return ctx.error(400, "username required")
    with common.state(ctx.cfg) as st:
        added = st.peers.ban_peer(username, ctx.b("reason") or "via ui")
    return ctx.json(200, {"banned": added})


@post("/api/unban")
def unban(ctx: Ctx):
    with common.state(ctx.cfg) as st:
        removed = st.peers.unban_peer(ctx.b("username"))
    return ctx.json(200, {"removed": removed})


# ---- backups ---------------------------------------------------------------

@get("/api/backups", role="operator")
def backups(ctx: Ctx):
    return ctx.json(200, backup_service.list_backups(ctx.cfg))


@post("/api/backups/huntarr")
def backup_huntarr(ctx: Ctx):
    try:
        name = backup_service.create_huntarr_backup(ctx.cfg)
    except BackupCooldownError as exc:
        return ctx.error(429, str(exc))
    except BackupFailedError as exc:
        return ctx.error(500, str(exc))
    return ctx.json(200, {"backup": name})
