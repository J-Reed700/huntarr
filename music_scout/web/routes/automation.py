"""Automation programs, tunables, peers (ban/unban/reputation), backups."""
from __future__ import annotations

from music_scout.core import ui_settings
from music_scout.services import backup_service
from music_scout.services.backup_service import BackupCooldownError, BackupFailedError
from music_scout.web import common
from music_scout.web.context import Ctx
from music_scout.web.router import get, post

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
    added = backup_service.ban_peer(ctx.cfg, ctx.b("username"), ctx.b("reason"))
    return ctx.json(200, {"banned": added})


@post("/api/unban")
def unban(ctx: Ctx):
    removed = backup_service.unban_peer(ctx.cfg, ctx.b("username"))
    return ctx.json(200, {"removed": removed})


# ---- backups ---------------------------------------------------------------

@get("/api/backups", role="operator")
def backups(ctx: Ctx):
    return ctx.json(200, backup_service.list_backups(ctx.cfg))


@post("/api/backups/music-scout")
def backup_music_scout(ctx: Ctx):
    try:
        name = backup_service.create_music_scout_backup(ctx.cfg)
    except BackupCooldownError as exc:
        return ctx.error(429, str(exc))
    except BackupFailedError as exc:
        return ctx.error(500, str(exc))
    return ctx.json(200, {"backup": name})
