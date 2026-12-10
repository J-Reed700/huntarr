"""Backup and automation seeding domain service (Layer 4)."""
from __future__ import annotations

import contextlib
import logging
import secrets
import sqlite3
import threading
import time
from typing import Any

from huntarr import db, libquery, library_catalogue, seeding
from huntarr.config import HuntarrConfig
from huntarr.ports import LibraryBackendError
from huntarr.state import HuntarrState

log = logging.getLogger(__name__)

_BACKUP_LOCK = threading.Lock()
_LAST_BACKUP_MONO = 0.0
_BACKUP_COOLDOWN_S = 15.0


class BackupCooldownError(Exception):
    """Raised when a manual backup is requested within the cooldown window."""

    def __init__(self, retry_after_s: int) -> None:
        self.retry_after_s = retry_after_s
        super().__init__(f"backup recently created — wait {retry_after_s}s")


class BackupFailedError(Exception):
    """Raised when SQLite backup creation fails."""


def _library_db_size(cfg: HuntarrConfig) -> int | None:
    fn = getattr(library_catalogue, "db_size_bytes", None) or libquery.db_size_bytes
    try:
        return fn(cfg)
    except (LibraryBackendError, OSError):
        return None


def list_backups(cfg: HuntarrConfig) -> dict[str, Any]:
    """List huntarr & beets backups along with current DB sizes."""
    out: dict[str, Any] = {"huntarr": [], "beets": []}
    for key, d in (
        ("huntarr", cfg.state_dir / "backups"),
        ("beets", cfg.beets_automation_dir / "backups"),
    ):
        try:
            rows: list[dict[str, Any]] = []
            for p in d.iterdir():
                if p.is_file():
                    st = p.stat()
                    rows.append(
                        {"name": p.name, "size": st.st_size, "mtime": st.st_mtime}
                    )
            rows.sort(key=lambda r: r["mtime"], reverse=True)
            out[key] = rows[:30]
        except OSError:
            out[key] = []
    with contextlib.suppress(OSError):
        out["state_db_size"] = cfg.state_db.stat().st_size
    lib_size = _library_db_size(cfg)
    if lib_size is not None:
        out["beets_db_size"] = lib_size
        out["library_db_size"] = lib_size
    return out


def create_huntarr_backup(cfg: HuntarrConfig) -> str:
    """Create a manual SQLite backup of huntarr's state DB with cooldown gating."""
    global _LAST_BACKUP_MONO
    d = cfg.state_dir / "backups"
    target = d / f"huntarr.db.{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}.manual"
    with _BACKUP_LOCK:
        now = time.monotonic()
        if _LAST_BACKUP_MONO and (now - _LAST_BACKUP_MONO) < _BACKUP_COOLDOWN_S:
            rem = int(_BACKUP_COOLDOWN_S - (now - _LAST_BACKUP_MONO)) + 1
            raise BackupCooldownError(rem)
        try:
            d.mkdir(parents=True, exist_ok=True)
            db.backup_sqlite(cfg.state_db, target)
            db.prune_backups(d, keep_days=14)
        except (sqlite3.Error, OSError) as exc:
            log.warning("manual backup failed: %s", exc)
            raise BackupFailedError(f"backup failed: {exc}") from exc
        _LAST_BACKUP_MONO = time.monotonic()
    return target.name


def candidate_counts(
    cfg: HuntarrConfig,
    *,
    need_upgrade: bool,
    need_gapfill: bool,
) -> tuple[int | None, int | None]:
    """Safely inspect candidate counts for upgrade and gapfill programs."""
    upgrade_candidates: int | None = None
    gap_candidates: int | None = None
    if need_upgrade:
        try:
            upgrade_candidates = len(seeding.lossy_rows(cfg))
        except (LibraryBackendError, sqlite3.Error, OSError) as exc:
            log.debug("upgrade candidate count failed: %s", exc)
    if need_gapfill:
        try:
            gap_candidates = len(seeding.gap_rows(cfg))
        except (LibraryBackendError, sqlite3.Error, OSError) as exc:
            log.debug("gapfill candidate count failed: %s", exc)
    return upgrade_candidates, gap_candidates


def seed_program(cfg: HuntarrConfig, st: HuntarrState, prog: str, limit: int) -> int:
    """Seed one automation program (``gapfill`` or ``upgrade``) via UI request."""
    if prog == "gapfill":
        new = seeding.seed_gaps(cfg, st, limit=limit, apply=True)
    else:
        new = seeding.seed_upgrades(cfg, st, limit=limit, apply=True)
    st.events.set_meta("last_reseed", str(time.time()))
    st.events.log_event("automation", detail=f"{prog} seeded: {new} new wants via ui")
    return new


__all__ = [
    "BackupCooldownError",
    "BackupFailedError",
    "candidate_counts",
    "create_huntarr_backup",
    "list_backups",
    "seed_program",
]
