"""beets operations facade — watcher, quarantine, scripts, and route services.

Layer 4 — preserves full backwards compatibility for existing callers and tests.
"""
from __future__ import annotations

import os
from typing import Any

from music_scout.core.config import MusicScoutConfig
from music_scout.data.state import MusicScoutState
from music_scout.infra.dockerctl import DockerClient
from music_scout.services.beets import cmd as beetcmd
from music_scout.services.beets.quarantine import (
    quarantine_entries,
    quarantine_entry,
    quarantine_root,
    quarantine_tree,
)
from music_scout.services.beets.scripts import (
    SCRIPTS,
    count_matches,
    guard_mutation,
    import_dir,
    load_schedule,
    rerun_script,
    script_catalogue,
    smart_merge,
    start_script,
    trigger_rescan,
)
from music_scout.services.beets.watcher import (
    cache,
    log_sources,
    maintenance_reports,
    maintenance_status,
    newest_log,
    parse_sources,
    read_log,
    read_report,
    resolve_source_dir,
    restart_watcher,
    source_dir_files,
    source_dirs,
    watcher_config,
    watcher_log,
    watcher_status,
)


def _docker(cfg: MusicScoutConfig) -> DockerClient:
    return DockerClient(cfg.docker_sock)


def pipeline_snapshot(cfg: MusicScoutConfig, jobs_view: Any) -> dict[str, Any]:
    d = _docker(cfg)
    return {
        "console": d.available,
        "watcher": watcher_status(cfg, d) if d.available else None,
        "sources": source_dirs(cfg, d)["sources"] if d.available else [],
        "maintenance": maintenance_status(cfg),
        "quarantine": quarantine_tree(cfg),
        "schedule": load_schedule(cfg),
        "reports": maintenance_reports(cfg),
        "jobs": jobs_view.list(limit=8),
    }


def watcher_view(cfg: MusicScoutConfig, *, ttl: int = 5) -> dict[str, Any] | None:
    d = _docker(cfg)
    if not d.available:
        return None
    return watcher_status(cfg, d, ttl=ttl)


def restart_watcher_cmd(cfg: MusicScoutConfig) -> dict[str, Any] | None:
    d = _docker(cfg)
    if not d.available:
        return None
    res = restart_watcher(cfg, d)
    if res.get("ok"):
        with MusicScoutState(cfg.state_db) as st:
            st.events.log_event("automation", detail="beets watcher bounced via ui")
    return res


def watcher_config_view(cfg: MusicScoutConfig) -> dict[str, Any] | None:
    d = _docker(cfg)
    if not d.available:
        return None
    return watcher_config(cfg, d)


def refresh_source_dirs(cfg: MusicScoutConfig, *, per_source: int) -> dict[str, Any] | None:
    d = _docker(cfg)
    if not d.available:
        return None
    cache.drop(f"source_dirs:{int(per_source)}")
    return source_dirs(cfg, d, ttl=0, per_source=per_source)


def source_dir_view(cfg: MusicScoutConfig, source: str, dir_name: str) -> dict[str, Any] | None:
    return source_dir_files(cfg, _docker(cfg), source, dir_name)


def import_dir_cmd(
    cfg: MusicScoutConfig, jobs_view: Any, source: str, dir_name: str
) -> dict[str, Any] | None:
    d = _docker(cfg)
    if not d.available:
        return None
    return import_dir(cfg, d, jobs_view, source, dir_name)


def smart_merge_cmd(
    cfg: MusicScoutConfig, jobs_view: Any, source: str, dir_name: str, apply: bool
) -> dict[str, Any]:
    return smart_merge(cfg, _docker(cfg), jobs_view, source, dir_name, apply)


def trigger_rescan_cmd(cfg: MusicScoutConfig, app: str) -> dict[str, Any] | None:
    d = _docker(cfg)
    if not d.available:
        return None
    return trigger_rescan(cfg, d, app)


def start_maintenance_cmd(jobs_view: Any) -> dict[str, Any]:
    res = start_script(jobs_view, "maintenance")
    cache.drop("maintenance_status")
    return res


def quarantine_view(cfg: MusicScoutConfig, *, refresh: bool = False) -> dict[str, Any]:
    if refresh:
        cache.drop("quarantine_tree")
    return quarantine_tree(cfg, force=refresh)


def read_log_view(cfg: MusicScoutConfig, name: str, lines: int) -> str | None:
    return read_log(cfg, _docker(cfg), name, lines)


def count_matches_cmd(
    cfg: MusicScoutConfig, qtoks: list[str], album: bool
) -> tuple[int, list[list[str]], int | None]:
    return count_matches(cfg, _docker(cfg), qtoks, album)


def guard_mutation_cmd(
    cfg: MusicScoutConfig, argv: list[str], *, allow_all: bool, confirm_count: int
) -> None:
    guard_mutation(cfg, _docker(cfg), argv, allow_all=allow_all, confirm_count=confirm_count)


def quick_beet_cmd(cfg: MusicScoutConfig, argv: list[str], timeout: int = 45) -> dict[str, Any]:
    res = _docker(cfg).exec_run(
        cfg.beets_container,
        beetcmd.beet_argv(cfg) + argv,
        user=cfg.beets_exec_user,
        timeout=timeout,
    )
    out = res["output"]
    if len(out) > 200_000:
        out = out[:200_000] + "\n… (truncated)"
    return {"exit_code": res["exit_code"], "output": out}


def db_stats(cfg: MusicScoutConfig) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for suffix, key in (("", "db"), ("-wal", "wal"), ("-shm", "shm")):
        p = str(cfg.beets_db) + suffix
        try:
            out[key] = os.path.getsize(p)
        except OSError:
            out[key] = None
    try:
        out["import_log"] = os.path.getsize(cfg.beets_db.parent / "import.log")
        out["import_log_mtime"] = os.path.getmtime(cfg.beets_db.parent / "import.log")
    except OSError:
        pass
    return out


__all__ = [
    "SCRIPTS",
    "cache",
    "count_matches",
    "count_matches_cmd",
    "db_stats",
    "guard_mutation",
    "guard_mutation_cmd",
    "import_dir",
    "import_dir_cmd",
    "load_schedule",
    "log_sources",
    "maintenance_reports",
    "maintenance_status",
    "newest_log",
    "parse_sources",
    "pipeline_snapshot",
    "quarantine_entries",
    "quarantine_entry",
    "quarantine_root",
    "quarantine_tree",
    "quarantine_view",
    "quick_beet_cmd",
    "read_log",
    "read_log_view",
    "read_report",
    "refresh_source_dirs",
    "rerun_script",
    "resolve_source_dir",
    "restart_watcher",
    "restart_watcher_cmd",
    "script_catalogue",
    "smart_merge",
    "smart_merge_cmd",
    "source_dir_files",
    "source_dir_view",
    "source_dirs",
    "start_maintenance_cmd",
    "start_script",
    "trigger_rescan",
    "trigger_rescan_cmd",
    "watcher_config",
    "watcher_config_view",
    "watcher_log",
    "watcher_status",
    "watcher_view",
]
