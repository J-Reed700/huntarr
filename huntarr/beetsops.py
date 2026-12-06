"""beets operations facade — re-exports watcher, quarantine, and script-runner modules.

Layer 4 — preserves full backwards compatibility for existing callers and tests.
"""
from __future__ import annotations

from huntarr.beets_quarantine import (
    quarantine_entries,
    quarantine_entry,
    quarantine_root,
    quarantine_tree,
)
from huntarr.beets_scripts import (
    SCRIPTS,
    _exec_argv,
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
from huntarr.beets_watcher import (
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
from huntarr.ttl_cache import TTLCache as _Cache

__all__ = [
    "SCRIPTS",
    "_Cache",
    "_exec_argv",
    "cache",
    "count_matches",
    "guard_mutation",
    "import_dir",
    "load_schedule",
    "log_sources",
    "maintenance_reports",
    "maintenance_status",
    "newest_log",
    "parse_sources",
    "quarantine_entries",
    "quarantine_entry",
    "quarantine_root",
    "quarantine_tree",
    "read_log",
    "read_report",
    "rerun_script",
    "resolve_source_dir",
    "restart_watcher",
    "script_catalogue",
    "smart_merge",
    "source_dir_files",
    "source_dirs",
    "start_script",
    "trigger_rescan",
    "watcher_config",
    "watcher_log",
    "watcher_status",
]
