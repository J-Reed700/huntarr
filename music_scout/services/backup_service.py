"""Backup and automation seeding domain service (Layer 4)."""
from __future__ import annotations

import contextlib
import logging
import secrets
import sqlite3
import threading
import time
from typing import Any

from music_scout.core import domain
from music_scout.core.config import MusicScoutConfig
from music_scout.core.ports import LibraryBackendError
from music_scout.core.refusal import Refusal, Refused
from music_scout.data.library.libquery import facade as libquery
from music_scout.data.state import MusicScoutState
from music_scout.infra import db
from music_scout.services import seeding

log = logging.getLogger(__name__)

PROGRAM_ACTIONS = frozenset({"seed", "pause", "resume", "clear"})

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


def _library_db_size(cfg: MusicScoutConfig) -> int | None:
    try:
        return libquery.db_size_bytes(cfg)
    except (LibraryBackendError, OSError):
        return None


def list_backups(cfg: MusicScoutConfig) -> dict[str, Any]:
    """List Music Scout & beets backups along with current DB sizes."""
    out: dict[str, Any] = {"music_scout": [], "beets": []}
    for key, d in (
        ("music_scout", cfg.state_dir / "backups"),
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


def create_music_scout_backup(cfg: MusicScoutConfig) -> str:
    """Create a manual SQLite backup of Music Scout's state DB with cooldown gating."""
    global _LAST_BACKUP_MONO
    d = cfg.state_dir / "backups"
    target = d / f"music_scout.db.{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}.manual"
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
    cfg: MusicScoutConfig,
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


def seed_program(cfg: MusicScoutConfig, st: MusicScoutState, prog: str, limit: int) -> int:
    """Seed one automation program (``gapfill`` or ``upgrade``) via UI request."""
    if prog == "gapfill":
        new = seeding.seed_gaps(cfg, st, limit=limit, apply=True)
    else:
        new = seeding.seed_upgrades(cfg, st, limit=limit, apply=True)
    st.events.set_meta("last_reseed", str(time.time()))
    st.events.log_event("automation", detail=f"{prog} seeded: {new} new wants via ui")
    return new


def automation_overview(cfg: MusicScoutConfig, *, force_counts: bool = False) -> dict[str, Any]:
    """Assemble ``/api/automation`` program status, tunables, and readonly settings."""
    with MusicScoutState(cfg.state_db) as st:
        sc = st.sources.source_counts()
        paused = {kind: st.sources.program_paused(kind) for kind in domain.PROGRAM_KINDS}
        followed = len(st.artists.followed_artists())
        pl_hunting = sum(1 for p in st.spotify.playlists() if p["hunt"])
        last_reseed = st.events.get_meta("last_reseed", "0")
    upgrade_candidates, gap_candidates = candidate_counts(
        cfg,
        need_upgrade=("upgrade" not in sc or force_counts),
        need_gapfill=("gapfill" not in sc or force_counts),
    )
    try:
        last_reseed_f = float(last_reseed)
    except ValueError:
        last_reseed_f = 0.0
    return {
        "programs": {
            "spotify_sync": {
                "sync_ready": cfg.spotify_configured,
                "want_sources": list(cfg.want_sources),
            },
            "prowlarr": {
                "configured": cfg.prowlarr_configured,
                "enabled": cfg.prowlarr_fallback,
                "after_misses": cfg.prowlarr_after_misses,
            },
            "ytmusic": {
                "configured": cfg.ytmusic_configured,
                "enabled": cfg.ytmusic_fallback,
                "after_misses": cfg.ytmusic_after_misses,
                "max_per_pass": cfg.ytmusic_max_per_pass,
                "drop_dir": str(cfg.ytmusic_drop_dir) if cfg.ytmusic_drop_dir else "",
            },
            "gapfill": sc.get("gapfill", {}),
            "gapfill_candidates": gap_candidates,
            "gapfill_paused": paused["gapfill"],
            "upgrade": sc.get("upgrade", {}),
            "upgrade_candidates": upgrade_candidates,
            "upgrade_paused": paused["upgrade"],
            "release_watch": {
                "followed": followed,
                "check_hours": cfg.artist_check_hours,
            },
            "playlist_hunts": pl_hunting,
            "sources": sc,
            "last_reseed_age_days": (
                round((time.time() - last_reseed_f) / 86_400, 1)
                if last_reseed_f
                else None
            ),
        },
        "settings": {
            "prowlarr_after_misses": cfg.prowlarr_after_misses,
            "prowlarr_fallback": cfg.prowlarr_fallback,
            "ytmusic_fallback": cfg.ytmusic_fallback,
            "ytmusic_after_misses": cfg.ytmusic_after_misses,
            "ytmusic_max_per_pass": cfg.ytmusic_max_per_pass,
            "interval": cfg.interval,
            "max_grabs_per_pass": cfg.max_grabs_per_pass,
            "min_bitrate": cfg.min_bitrate,
            "max_attempts": cfg.max_attempts,
            "search_miss_cap": cfg.search_miss_cap,
            "prefer_lossless": cfg.prefer_lossless,
        },
        "readonly": {
            "owned_coverage": cfg.owned_coverage,
            "search_timeout": cfg.search_timeout,
            "pass_deadline": cfg.pass_deadline,
            "grab_stale_seconds": cfg.grab_stale_seconds,
            "peer_ban_strikes": cfg.peer_ban_strikes,
            "min_candidate_ratio": cfg.min_candidate_ratio,
            "max_candidate_ratio": cfg.max_candidate_ratio,
            "playlist_prefix": cfg.playlist_prefix,
            "playlist_exclude": cfg.playlist_exclude,
        },
        "limits": {
            k: v for k, v in MusicScoutConfig.UI_TUNABLE.items() if v is not None
        },
        "apply": cfg.apply,
    }


def run_program_action(
    cfg: MusicScoutConfig,
    prog: str,
    action: str,
    *,
    limit: int = 0,
) -> dict[str, int]:
    """Execute a ``pause``/``resume``/``clear``/``seed`` action on an automation program."""
    if prog not in domain.PROGRAM_KINDS or action not in PROGRAM_ACTIONS:
        raise Refused(
            Refusal.INVALID,
            "program (gapfill|upgrade) + action (seed|pause|resume|clear)",
        )
    with MusicScoutState(cfg.state_db) as st:
        if action == "pause":
            n = st.sources.pause_program(prog)
            st.events.log_event("automation", detail=f"{prog} paused ({n} wants idle)")
            return {"paused": n}
        if action == "resume":
            n = st.sources.resume_program(prog)
            st.events.log_event("automation", detail=f"{prog} resumed ({n} wants back)")
            return {"resumed": n}
        if action == "clear":
            # Clearing ends the program: its links go, and so does a pause, so the next
            # seed starts it afresh.
            with st.transaction():
                n = st.sources.clear_source(prog)
                st.sources.resume_program(prog)
            st.events.log_event(
                "automation", detail=f"{prog} CLEARED via ui ({n} wants skipped)"
            )
            return {"cleared": n}
        return {"seeded": seed_program(cfg, st, prog, max(0, limit))}


def list_peers(cfg: MusicScoutConfig) -> dict[str, Any]:
    """Return banned peers and top 200 peer reputation stats."""
    with MusicScoutState(cfg.state_db) as st:
        banned = [dict(r) for r in st.peers.banned_peer_rows()]
        stats = [dict(r) for r in st.peers.peer_stat_rows()]
        rep = st.peers.peer_reputation()
    bset = {b["username"] for b in banned}
    for s in stats:
        s["reputation"] = round(rep.get(s["username"], 0.0), 3)
        s["banned"] = s["username"] in bset
    stats.sort(key=lambda s: (-s["grabs"], s["username"]))
    return {"banned": banned, "stats": stats[:200], "strikes": cfg.peer_ban_strikes}


def ban_peer(cfg: MusicScoutConfig, username: str, reason: str = "") -> bool:
    """Ban a Soulseek peer by username; raises ``Refused(INVALID)`` if blank."""
    user = username.strip()
    if not user:
        raise Refused(Refusal.INVALID, "username required")
    with MusicScoutState(cfg.state_db) as st:
        return st.peers.ban_peer(user, reason or "via ui")


def unban_peer(cfg: MusicScoutConfig, username: str) -> bool:
    """Remove a Soulseek peer from the banlist."""
    with MusicScoutState(cfg.state_db) as st:
        return st.peers.unban_peer(username.strip())


__all__ = [
    "PROGRAM_ACTIONS",
    "BackupCooldownError",
    "BackupFailedError",
    "automation_overview",
    "ban_peer",
    "candidate_counts",
    "create_music_scout_backup",
    "list_backups",
    "list_peers",
    "run_program_action",
    "seed_program",
    "unban_peer",
]
