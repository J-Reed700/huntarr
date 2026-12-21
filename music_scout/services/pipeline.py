"""Music Scout pass orchestrator — release monitoring, playlist mirroring, and bounded pass execution.

Layer 4 — composes ``seeding``, ``reconcile``, and ``hunting`` and re-exports
their public entry points for backwards compatibility with CLI, Web UI, and tests.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from typing import Any

from music_scout.clients.prowlarr import ProwlarrClient
from music_scout.clients.slskd_client import SlskdClient, norm_dir
from music_scout.core import domain, storage
from music_scout.core.config import MusicScoutConfig
from music_scout.core.lock import LockBusy, hold, is_locked
from music_scout.core.pass_budget import (
    SYNC_MAX_REQUESTS,
    SYNC_MIN_BUDGET_S,
    PassBudget,
    plan_pass_budget,
)
from music_scout.core.ports import LibraryBackendError, LibraryOracle
from music_scout.data.library.library import open_library
from music_scout.data.state import MusicScoutState
from music_scout.infra import db
from music_scout.infra.http_client import default_user_agent, redact_text
from music_scout.infra.notify import Notifier
from music_scout.services import playlist_sync, spotify_service, spsync
from music_scout.services.hunting import hunt, search_texts_for_want, ytmusic_grab_wants
from music_scout.services.reconcile import reconcile
from music_scout.services.seeding import (
    apply_play_weights,
    auto_reseed,
    gap_rows,
    lossy_rows,
    seed_gaps,
    seed_upgrades,
)

log = logging.getLogger("music_scout.pipeline")

FAILURE_ALERT_AFTER = 3


_mirror_after_playlist_sync = spotify_service.mirror_after_playlist_sync
spsync.register_playlist_synced_hook(_mirror_after_playlist_sync)


def _date_minus_days(days: int) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86_400))


def _mb_release_after_follow(
    release_date: str,
    followed_date: str,
    today: str,
) -> tuple[bool, bool]:
    """Return ``(in_window, is_fresh_drop)`` honoring MB date precision."""
    d = (release_date or "").strip()
    if not d:
        return False, False
    if len(d) == 4 and d.isdigit():
        in_win = (d > followed_date[:4] or (d == followed_date[:4] and followed_date[5:10] == "01-01")) and d <= today[:4]
        return in_win, False
    if len(d) == 7:
        in_win = (d > followed_date[:7] or (d == followed_date[:7] and followed_date[8:10] == "01")) and d <= today[:7]
        return in_win, False
    d10 = d[:10]
    in_win = followed_date <= d10 <= today
    fresh = in_win and d10 >= _date_minus_days(3)
    return in_win, fresh


# Release types listed on the release calendar, whatever an artist's want types.
_CALENDAR_TYPES = frozenset({"album", "ep"})


def _handle_artist_release_group(
    cfg: MusicScoutConfig,
    state: MusicScoutState,
    lib: LibraryOracle | None,
    artist: Any,
    rg: dict[str, Any],
    *,
    want_types: set[str],
    followed_date: str,
    today: str,
) -> bool:
    """Process one release group for a followed artist; return True if a new want was added."""
    from music_scout.clients import mb

    if not rg.get("date"):
        return False
    rtype = (rg.get("type") or "album").lower()
    secondary = rg.get("secondary") or []

    if (
        rtype in _CALENDAR_TYPES
        and not secondary
        and domain.period_end(rg["date"]) >= _date_minus_days(90)
    ):
        state.artists.upsert_calendar(
            rg["rgid"],
            artist["mbid"],
            artist["name"],
            rg["album"],
            rg["date"],
            rtype,
        )

    if rtype not in want_types:
        return False
    if secondary:
        if "live" not in want_types:
            return False
        if not all(str(s).lower() == "live" for s in secondary):
            return False

    in_win, fresh = _mb_release_after_follow(rg["date"], followed_date, today)
    if not in_win:
        return False

    key = f"release:rg:{rg['rgid']}"
    if state.wants.has_want(key):
        return False

    if lib is not None and lib.already_have(
        artist["name"],
        rg["album"],
        rgid=rg["rgid"],
        min_coverage=cfg.owned_coverage,
    ) is not None:
        return False

    tcount = mb.rg_track_count(rg["rgid"], cfg=cfg)
    if lib is not None and tcount and lib.already_have(
        artist["name"],
        rg["album"],
        rgid=rg["rgid"],
        expected_tracks=tcount,
        min_coverage=cfg.owned_coverage,
    ) is not None:
        return False

    src = "drop" if (fresh and cfg.drop_window_hours) else f"release:{artist['name']}"
    new = state.wants.upsert_want(
        key,
        artist["name"],
        rg["album"],
        rg["year"],
        tcount,
        src,
        source_ref=artist["mbid"],
        cfg=cfg,
    )
    if src == "drop":
        # Also when the release joined an album already wanted under another key.
        wid = state.wants.want_id_by_key(key)
        if wid:
            state.hunt_queue.open_drop_window(wid, cfg.drop_window_hours * 3600)
    if new:
        state.events.log_event(
            "release",
            artist["name"],
            rg["album"],
            f"new {rtype} ({rg['date']})"
            + (" — STRIKE MODE, hunting now" if src == "drop" else " from followed artist — auto-wanted"),
        )
        log.info(
            "NEW RELEASE%s: %s — %s (%s)",
            " [DROP]" if src == "drop" else "",
            artist["name"],
            rg["album"],
            rg["date"],
        )
    return new


def watch_artists(
    cfg: MusicScoutConfig,
    state: MusicScoutState,
    lib: LibraryOracle | None,
    deadline: float,
) -> dict[str, int]:
    """Followed-artist new-release monitoring."""
    from music_scout.clients import mb

    stats = {"checked": 0, "new_wants": 0}
    due = state.artists.artists_due_check(
        int(time.time()) - cfg.artist_check_hours * 3600,
        limit=20,
    )
    for artist in due:
        if time.time() > deadline:
            break
        keys = artist.keys() if hasattr(artist, "keys") else []
        want_types = {
            t.strip().lower()
            for t in (artist["want_types"] if "want_types" in keys else "album,ep").split(",")
            if t.strip()
        }
        try:
            rgs = mb.artist_release_groups(artist["mbid"], want_types | _CALENDAR_TYPES, cfg=cfg)
        except Exception as exc:                       # noqa: BLE001
            log.warning("artist check failed for %s: %s", artist["name"], exc)
            continue

        followed_date = time.strftime("%Y-%m-%d", time.localtime(artist["followed_ts"]))
        today = time.strftime("%Y-%m-%d")

        hit_deadline = False
        for rg in rgs:
            if time.time() > deadline:
                hit_deadline = True
                break
            if _handle_artist_release_group(
                cfg,
                state,
                lib,
                artist,
                rg,
                want_types=want_types,
                followed_date=followed_date,
                today=today,
            ):
                stats["new_wants"] += 1
        if hit_deadline:
            break
        state.artists.mark_artist_checked(artist["mbid"])
        stats["checked"] += 1
    return stats


def mirror(
    cfg: MusicScoutConfig,
    spotify: Any,
    state: MusicScoutState,
    apply: bool,
    deadline: float,
    *,
    subsonic_factory: Callable[..., Any] | None = None,
) -> dict[str, int]:
    """Rebuild Navidrome playlists from Spotify cache."""
    allowed = {
        pid
        for pid, (_hunt, mirror_on) in state.spotify.playlist_flags().items()
        if mirror_on
    }
    make_subsonic = subsonic_factory or playlist_sync.SubsonicClient
    state_dir = getattr(cfg, "state_dir", None)
    lock_path = (state_dir / "mirror.lock") if state_dir else None
    with make_subsonic(
        cfg.navidrome_url, cfg.navidrome_user, cfg.navidrome_pass, cfg=cfg
    ) as subsonic:
        stats = playlist_sync.mirror_playlists(
            spotify,
            subsonic,
            state,
            exclude_re=cfg.playlist_exclude,
            prefix=cfg.playlist_prefix,
            lookup_cap=cfg.playlist_match_cap,
            apply=apply,
            deadline=deadline,
            allowed_ids=allowed,
            miss_retry_s=cfg.miss_retry_seconds,
            prioritize_unmirrored=True,
            lock_path=lock_path,
        )
    return {
        "playlists": stats.playlists,
        "tracks": stats.tracks_total,
        "matched": stats.tracks_matched,
        "lookups": stats.lookups,
    }


def _daily_backup(cfg: MusicScoutConfig) -> None:
    backups = cfg.state_dir / "backups"
    target = backups / f"music_scout_{datetime.now():%Y%m%d}.db"
    if target.exists() or not cfg.state_db.exists():
        return
    try:
        db.backup_sqlite(cfg.state_db, target)
        db.prune_backups(backups, keep_days=14)
        log.info("state backup written: %s", target.name)
    except (sqlite3.Error, OSError) as exc:
        log.warning("state backup failed: %s", exc)


def _write_heartbeat(cfg: MusicScoutConfig, status: str, extra: dict[str, Any]) -> None:
    payload = {"ts": int(time.time()), "status": status, **extra}
    try:
        domain.atomic_write_json(cfg.state_dir / "heartbeat.json", payload, indent=2)
    except OSError as exc:
        log.warning("heartbeat write failed: %s", exc)


def _section(summary: dict[str, Any], name: str) -> dict[str, Any]:
    """*summary*'s *name* entry when a step left a dict there, else empty."""
    value = summary.get(name)
    return value if isinstance(value, dict) else {}


def _grab_target_label(
    slskd_grabs: int, prowlarr_grabs: int, ytmusic_grabs: int = 0
) -> str:
    parts: list[str] = []
    if slskd_grabs:
        parts.append("slskd")
    if prowlarr_grabs:
        parts.append("Prowlarr")
    if ytmusic_grabs:
        parts.append("YouTube Music")
    return " + ".join(parts) if parts else "slskd"


def _pass_lock(cfg: MusicScoutConfig) -> Path:
    return cfg.state_dir / "music_scout.lock"


def is_pass_busy(cfg: MusicScoutConfig) -> bool:
    """True while another process holds the pass lock, so a pass started now
    would exit 3 at once."""
    return is_locked(_pass_lock(cfg))


def _open_library_safe(
    cfg: MusicScoutConfig,
    opener: Callable[[MusicScoutConfig], LibraryOracle],
) -> LibraryOracle | None:
    try:
        return opener(cfg)
    except (LibraryBackendError, sqlite3.Error, OSError) as exc:
        log.warning("library backend unavailable (%s)", exc)
        return None


def _prune_slskd_grabbed(state: MusicScoutState, slskd_cm: Any) -> dict[str, Any] | None:
    try:
        active_dirs = {
            (user, norm_dir(d))
            for user, d in state.want_queries.grabbed_dir_pairs()
        }
        pruned = slskd_cm.prune_completed(active_dirs=active_dirs)
        if isinstance(pruned, dict) and (pruned.get("searches") or pruned.get("transfers")):
            return pruned
    except Exception as exc:  # noqa: BLE001
        log.debug("slskd periodic cleanup skipped: %s", exc)
    return None


def _phase_reconcile_and_hunt(
    cfg: MusicScoutConfig,
    state: MusicScoutState,
    lib: LibraryOracle | None,
    notifier: Notifier,
    budget: PassBudget,
    eff_apply: bool,
    eff_limit: int,
    skip_hunt: bool,
    make_slskd: Callable[..., Any],
    make_prowlarr: Callable[..., Any],
    summary: dict[str, Any],
) -> None:
    with ExitStack() as stack:
        slskd_cm = (
            stack.enter_context(make_slskd(cfg.slskd_url, cfg.slskd_api_key, cfg=cfg))
            if cfg.slskd_configured
            else None
        )
        prowlarr_cm = (
            stack.enter_context(make_prowlarr(cfg.prowlarr_url, cfg.prowlarr_api_key, cfg=cfg))
            if cfg.prowlarr_configured and cfg.prowlarr_fallback
            else None
        )

        if lib is not None:
            summary["reconcile"] = reconcile(cfg, state, lib, slskd_cm, notifier=notifier)
            if slskd_cm is not None and eff_apply:
                pruned = _prune_slskd_grabbed(state, slskd_cm)
                if pruned is not None:
                    summary["slskd_pruned"] = pruned
        else:
            summary["reconcile"] = {"error": "beets db unavailable"}

        apply_play_weights(cfg, state)

        if lib is None:
            # Reconcile marks owned wants as owned; hunting without it would
            # re-request items already present in the library.
            log.warning("beets db unavailable — hunt skipped")
        elif not skip_hunt and slskd_cm is not None:
            hunt_stats = hunt(
                cfg,
                state,
                slskd_cm,
                prowlarr_cm,
                eff_apply,
                eff_limit,
                budget.hunt_deadline,
            )
            hunt_summary: dict[str, int | str] = dict(hunt_stats)
            if hunt_stats.get("transport_error", 0) >= 3:
                hunt_summary["error"] = "slskd unreachable"
            summary["hunt"] = hunt_summary
        elif not cfg.slskd_configured:
            log.warning("slskd not configured — hunt skipped")


def _phase_spotify_sync(
    cfg: MusicScoutConfig,
    state: MusicScoutState,
    budget: PassBudget,
) -> dict[str, Any]:
    cool = spsync.cooldown_remaining(state)
    if cool > 0:
        return {"status": "cooldown", "cooldown_min": cool // 60}
    job = spsync.get_job(state)
    active = job is not None and job.get("status") in ("running", "partial", "error")
    if not (active or spsync.needs_sync(state)):
        return {"status": "fresh", "requests": (job or {}).get("requests", 0)}
    step_budget = budget.sync_budget_s(time.time())
    if step_budget < SYNC_MIN_BUDGET_S:
        return {"status": "deferred — deadline near"}
    job = spsync.run_sync_job(cfg, budget_s=step_budget, max_requests=SYNC_MAX_REQUESTS)
    return spsync.job_summary(job)


def _phase_mirror_playlists(
    cfg: MusicScoutConfig,
    state: MusicScoutState,
    eff_apply: bool,
    budget: PassBudget,
    subsonic_factory: Callable[..., Any] | None,
) -> dict[str, Any]:
    try:
        extra = {"subsonic_factory": subsonic_factory} if subsonic_factory is not None else {}
        return mirror(cfg, spsync.CachedSpotify(state), state, eff_apply, budget.deadline, **extra)
    except Exception as exc:  # noqa: BLE001
        msg = redact_text(str(exc))
        log.error("playlist mirror failed: %s", msg)
        return {"error": msg}


def _finish_pass(
    cfg: MusicScoutConfig,
    state: MusicScoutState,
    notifier: Notifier,
    summary: dict[str, Any],
    lib_available: bool,
    started_ts: float,
    eff_apply: bool,
) -> int:
    summary["counts"] = state.want_queries.counts()
    log.info("=== pass done: %s ===", json.dumps(summary, default=str))
    degraded = any(
        isinstance(v, dict) and ("error" in v or v.get("ok") is False)
        for v in summary.values()
    )
    _write_heartbeat(cfg, "degraded" if degraded else "ok", summary)
    state.events.record_pass(
        int(started_ts),
        time.time() - started_ts,
        eff_apply,
        not degraded,
        json.dumps(summary, default=str),
    )

    hunt_s = _section(summary, "hunt")
    slskd_grabs = int(hunt_s.get("grabbed") or 0)
    prowlarr_grabs = int(hunt_s.get("prowlarr") or 0)
    ytmusic_grabs = int(hunt_s.get("ytmusic") or 0)
    total_grabs = slskd_grabs + prowlarr_grabs + ytmusic_grabs
    if eff_apply and total_grabs > 0:
        target = _grab_target_label(slskd_grabs, prowlarr_grabs, ytmusic_grabs)
        sync_s = _section(summary, "sync")
        new_wants = int(sync_s.get("new") or 0)
        notifier.send(
            f"music-scout: {new_wants} new want(s), {total_grabs} grabbed -> {target}",
            tags=["music-scout"],
        )
    hard_fail = (
        not summary["storage"]["ok"]
        or not lib_available
        or int(hunt_s.get("transport_error") or 0) >= 3
    )
    return 1 if hard_fail else 0


def _record_crash(
    cfg: MusicScoutConfig,
    started_ts: float,
    eff_apply: bool,
    exc: Exception,
    make_state: Callable[[Path], MusicScoutState],
) -> int:
    log.exception("pass crashed (apply=%s): %s", eff_apply, exc)
    error = redact_text(str(exc))
    _write_heartbeat(cfg, "crashed", {"apply": eff_apply, "error": error})
    try:
        with make_state(cfg.state_db) as st:
            st.events.record_pass(
                int(started_ts),
                time.time() - started_ts,
                eff_apply,
                False,
                json.dumps({"apply": eff_apply, "error": error[:300]}),
            )
    except Exception as rec_exc:  # noqa: BLE001
        log.warning("failed to record crashed pass: %s", rec_exc)
    return 1


def run_pass(
    cfg: MusicScoutConfig,
    apply: bool | None = None,
    limit: int | None = None,
    verbose: bool = False,
    *,
    skip_spotify: bool = False,
    skip_hunt: bool = False,
    skip_playlists: bool = False,
    skip_artists: bool = False,
    state_factory: Callable[[Path], MusicScoutState] | None = None,
    library_opener: Callable[[MusicScoutConfig], LibraryOracle] | None = None,
    slskd_factory: Callable[..., Any] | None = None,
    prowlarr_factory: Callable[..., Any] | None = None,
    subsonic_factory: Callable[..., Any] | None = None,
) -> int:
    """Execute one full bounded Music Scout pass under ``music_scout.lock``."""
    del verbose  # logging level configured by caller (CLI/test)
    eff_apply = cfg.apply if apply is None else bool(apply)
    eff_limit = limit if (limit is not None and limit > 0) else cfg.max_grabs_per_pass
    started_ts = time.time()
    make_state = state_factory or MusicScoutState
    open_lib = library_opener or open_library
    make_slskd = slskd_factory or SlskdClient
    make_prowlarr = prowlarr_factory or ProwlarrClient

    try:
        with hold(_pass_lock(cfg)):
            try:
                _daily_backup(cfg)
                notifier = Notifier(
                    cfg.webhook_url,
                    cfg.notify_min_interval,
                    cfg.state_dir,
                    user_agent=default_user_agent(cfg),
                )
                summary: dict[str, Any] = {"apply": eff_apply}
                log.info("=== music-scout pass start (apply=%s) ===", eff_apply)

                summary["storage"] = storage.summary(cfg)
                if not summary["storage"]["ok"]:
                    log.warning("storage degraded: %s", summary["storage"]["error"])

                need_sync = not skip_spotify and cfg.spotify_configured
                need_mirror = (
                    not skip_playlists
                    and cfg.spotify_configured
                    and cfg.sync_playlists
                    and bool(cfg.navidrome_user)
                )
                budget = plan_pass_budget(
                    started_ts=started_ts,
                    pass_deadline_s=cfg.pass_deadline,
                    need_sync=need_sync,
                    need_artists=not skip_artists,
                    need_mirror=need_mirror,
                )

                with make_state(cfg.state_db) as state:
                    lib = _open_library_safe(cfg, open_lib)
                    _phase_reconcile_and_hunt(
                        cfg, state, lib, notifier, budget, eff_apply, eff_limit,
                        skip_hunt, make_slskd, make_prowlarr, summary,
                    )
                    if need_sync and time.time() < budget.deadline:
                        summary["sync"] = _phase_spotify_sync(cfg, state, budget)
                    elif not cfg.spotify_configured:
                        summary["sync"] = "unconfigured"

                    if not skip_artists and time.time() < budget.deadline:
                        summary["artists"] = watch_artists(
                            cfg, state, lib, budget.artists_deadline(time.time())
                        )
                    if need_mirror and time.time() < budget.deadline:
                        summary["mirror"] = _phase_mirror_playlists(
                            cfg, state, eff_apply, budget, subsonic_factory
                        )

                    reseeded = auto_reseed(cfg, state)
                    if reseeded:
                        summary["reseed"] = reseeded
                    return _finish_pass(
                        cfg, state, notifier, summary, lib is not None, started_ts, eff_apply
                    )
            except Exception as exc:  # noqa: BLE001
                return _record_crash(cfg, started_ts, eff_apply, exc, make_state)
    except LockBusy:
        log.info("another music-scout pass is running — exiting cleanly")
        return 3


__all__ = [
    "FAILURE_ALERT_AFTER",
    "apply_play_weights",
    "auto_reseed",
    "gap_rows",
    "hunt",
    "is_pass_busy",
    "lossy_rows",
    "mirror",
    "reconcile",
    "run_pass",
    "search_texts_for_want",
    "seed_gaps",
    "seed_upgrades",
    "watch_artists",
    "ytmusic_grab_wants",
]
