"""Huntarr pass orchestrator — release monitoring, playlist mirroring, and bounded pass execution.

Layer 4 — composes ``seeding``, ``reconcile``, and ``hunting`` and re-exports
their public entry points for backwards compatibility with CLI, Web UI, and tests.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from typing import Any

from huntarr import db, domain, storage
from huntarr.config import HuntarrConfig
from huntarr.http_client import default_user_agent, redact_text
from huntarr.hunting import (
    hunt,
    search_texts_for_want,
    ytmusic_grab_wants,
)
from huntarr.library import open_library
from huntarr.lock import LockBusy, hold, is_locked
from huntarr.notify import Notifier
from huntarr.ports import LibraryBackendError, LibraryOracle
from huntarr.prowlarr import ProwlarrClient
from huntarr.reconcile import reconcile
from huntarr.seeding import (
    apply_play_weights,
    auto_reseed,
    gap_rows,
    lossy_rows,
    seed_gaps,
    seed_upgrades,
)
from huntarr.slskd_client import SlskdClient
from huntarr.state import HuntarrState

log = logging.getLogger("huntarr.pipeline")

FAILURE_ALERT_AFTER = 3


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


def watch_artists(
    cfg: HuntarrConfig,
    state: HuntarrState,
    lib: LibraryOracle | None,
    deadline: float,
) -> dict[str, int]:
    """Followed-artist new-release monitoring."""
    from huntarr import mb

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
            if not rg.get("date"):
                continue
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
                continue
            if secondary:
                if "live" not in want_types:
                    continue
                if not all(str(s).lower() == "live" for s in secondary):
                    continue

            in_win, fresh = _mb_release_after_follow(rg["date"], followed_date, today)
            if not in_win:
                continue

            key = f"release:rg:{rg['rgid']}"
            if state.wants.has_want(key):
                continue

            if lib is not None and lib.already_have(
                artist["name"],
                rg["album"],
                rgid=rg["rgid"],
                min_coverage=cfg.owned_coverage,
            ) is not None:
                continue

            tcount = mb.rg_track_count(rg["rgid"], cfg=cfg)

            if lib is not None and tcount and lib.already_have(
                artist["name"],
                rg["album"],
                rgid=rg["rgid"],
                expected_tracks=tcount,
                min_coverage=cfg.owned_coverage,
            ) is not None:
                continue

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
                stats["new_wants"] += 1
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
        if hit_deadline:
            break
        state.artists.mark_artist_checked(artist["mbid"])
        stats["checked"] += 1
    return stats


def mirror(
    cfg: HuntarrConfig,
    spotify: Any,
    state: HuntarrState,
    apply: bool,
    deadline: float,
) -> dict[str, int]:
    """Rebuild Navidrome playlists from Spotify cache."""
    from huntarr.playlist_sync import SubsonicClient, mirror_playlists

    allowed = {
        pid
        for pid, (_hunt, mirror_on) in state.spotify.playlist_flags().items()
        if mirror_on
    }
    with SubsonicClient(cfg.navidrome_url, cfg.navidrome_user, cfg.navidrome_pass, cfg=cfg) as subsonic:
        stats = mirror_playlists(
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
        )
    return {
        "playlists": stats.playlists,
        "tracks": stats.tracks_total,
        "matched": stats.tracks_matched,
        "lookups": stats.lookups,
    }


def _daily_backup(cfg: HuntarrConfig) -> None:
    backups = cfg.state_dir / "backups"
    target = backups / f"huntarr_{datetime.now():%Y%m%d}.db"
    if target.exists() or not cfg.state_db.exists():
        return
    try:
        db.backup_sqlite(cfg.state_db, target)
        db.prune_backups(backups, keep_days=14)
        log.info("state backup written: %s", target.name)
    except (sqlite3.Error, OSError) as exc:
        log.warning("state backup failed: %s", exc)


def _write_heartbeat(cfg: HuntarrConfig, status: str, extra: dict[str, Any]) -> None:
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


def _pass_lock(cfg: HuntarrConfig) -> Path:
    return cfg.state_dir / "huntarr.lock"


def is_pass_busy(cfg: HuntarrConfig) -> bool:
    """True while another process holds the pass lock, so a pass started now
    would exit 3 at once."""
    return is_locked(_pass_lock(cfg))


def run_pass(
    cfg: HuntarrConfig,
    apply: bool | None = None,
    limit: int | None = None,
    verbose: bool = False,
    *,
    skip_spotify: bool = False,
    skip_hunt: bool = False,
    skip_playlists: bool = False,
    skip_artists: bool = False,
) -> int:
    """Execute one full bounded Huntarr pass under ``huntarr.lock``."""
    del verbose  # logging level configured by caller (CLI/test)
    eff_apply = cfg.apply if apply is None else bool(apply)
    eff_limit = limit if (limit is not None and limit > 0) else cfg.max_grabs_per_pass
    started_ts = time.time()
    deadline = started_ts + cfg.pass_deadline

    try:
        with hold(_pass_lock(cfg)):
            try:
                _daily_backup(cfg)
                notifier = Notifier(cfg.webhook_url, cfg.notify_min_interval, cfg.state_dir,
                                    user_agent=default_user_agent(cfg))
                summary: dict[str, Any] = {"apply": eff_apply}
                log.info("=== huntarr pass start (apply=%s) ===", eff_apply)

                summary["storage"] = storage.summary(cfg)
                if not summary["storage"]["ok"]:
                    log.warning("storage degraded: %s", summary["storage"]["error"])

                with HuntarrState(cfg.state_db) as state:
                    lib: LibraryOracle | None = None
                    try:
                        lib = open_library(cfg)
                    except (LibraryBackendError, sqlite3.Error, OSError) as exc:
                        log.warning("library backend unavailable (%s)", exc)

                    with ExitStack() as stack:
                        slskd_cm = (
                            stack.enter_context(SlskdClient(cfg.slskd_url, cfg.slskd_api_key, cfg=cfg))
                            if cfg.slskd_configured
                            else None
                        )
                        prowlarr_cm = (
                            stack.enter_context(
                                ProwlarrClient(cfg.prowlarr_url, cfg.prowlarr_api_key, cfg=cfg)
                            )
                            if cfg.prowlarr_configured and cfg.prowlarr_fallback
                            else None
                        )

                        if lib is not None:
                            summary["reconcile"] = reconcile(
                                cfg, state, lib, slskd_cm, notifier=notifier
                            )
                            if slskd_cm is not None and eff_apply:
                                try:
                                    from huntarr.slskd_client import norm_dir

                                    active_dirs = {
                                        (
                                            str(r["grabbed_username"] or ""),
                                            norm_dir(str(r["grabbed_dir"] or "")),
                                        )
                                        for r in state.want_queries.wants_query(
                                            statuses=["grabbed"],
                                            source="",
                                            text="",
                                            sort="updated",
                                            limit=2000,
                                            offset=0,
                                        )
                                    }
                                    pruned = slskd_cm.prune_completed(active_dirs=active_dirs)
                                    if isinstance(pruned, dict) and (
                                        pruned.get("searches") or pruned.get("transfers")
                                    ):
                                        summary["slskd_pruned"] = pruned
                                except Exception as exc:  # noqa: BLE001
                                    log.debug("slskd periodic cleanup skipped: %s", exc)
                        else:
                            summary["reconcile"] = {"error": "beets db unavailable"}

                        apply_play_weights(cfg, state)

                        need_sync = not skip_spotify and cfg.spotify_configured
                        need_artists = not skip_artists
                        need_mirror = (
                            not skip_playlists
                            and cfg.spotify_configured
                            and cfg.sync_playlists
                            and bool(cfg.navidrome_user)
                        )
                        mirror_reserve = (
                            min(60.0, max(30.0, cfg.pass_deadline * 0.15))
                            if need_mirror
                            else 0.0
                        )
                        if any((need_sync, need_artists, need_mirror)):
                            base_reserve = (
                                min(240.0, max(60.0, cfg.pass_deadline * 0.20))
                                if cfg.pass_deadline >= 120
                                else cfg.pass_deadline * 0.35
                            )
                            if need_sync and need_mirror and cfg.pass_deadline >= 120:
                                tail_reserve = min(
                                    cfg.pass_deadline * 0.45,
                                    max(base_reserve, 60.0 + mirror_reserve),
                                )
                            else:
                                tail_reserve = base_reserve
                            hunt_deadline = max(time.time(), deadline - tail_reserve)
                        else:
                            hunt_deadline = deadline

                        if lib is None:
                            # Reconcile is what marks owned wants as owned, so
                            # hunting without it would grab what is already in
                            # the library.
                            log.warning("beets db unavailable — hunt skipped")
                        elif not skip_hunt and slskd_cm is not None:
                            hunt_stats = hunt(
                                cfg,
                                state,
                                slskd_cm,
                                prowlarr_cm,
                                eff_apply,
                                eff_limit,
                                hunt_deadline,
                            )
                            hunt_summary: dict[str, int | str] = dict(hunt_stats)
                            if hunt_stats.get("transport_error", 0) >= 3:
                                hunt_summary["error"] = "slskd unreachable"
                            summary["hunt"] = hunt_summary
                        elif not cfg.slskd_configured:
                            log.warning("slskd not configured — hunt skipped")

                    if not skip_spotify and cfg.spotify_configured and time.time() < deadline:
                        from huntarr import spsync

                        cool = spsync.cooldown_remaining(state)
                        if cool > 0:
                            summary["sync"] = {"status": "cooldown", "cooldown_min": cool // 60}
                        else:
                            job = spsync.get_job(state)
                            active = job is not None and job.get("status") in (
                                "running",
                                "partial",
                                "error",
                            )
                            if active or spsync.needs_sync(state):
                                step_mirror_reserve = (
                                    min(mirror_reserve, max(0.0, deadline - time.time()) * 0.35)
                                    if need_mirror
                                    else 0.0
                                )
                                budget = min(
                                    600.0,
                                    max(0.0, deadline - step_mirror_reserve - time.time()),
                                )
                                if budget >= 60:
                                    job = spsync.run_sync_job(
                                        cfg, budget_s=budget, max_requests=40
                                    )
                                    summary["sync"] = spsync.job_summary(job)
                                else:
                                    summary["sync"] = {"status": "deferred — deadline near"}
                            else:
                                summary["sync"] = {
                                    "status": "fresh",
                                    "requests": (job or {}).get("requests", 0),
                                }
                    elif not cfg.spotify_configured:
                        summary["sync"] = "unconfigured"

                    if not skip_artists and time.time() < deadline:
                        artists_deadline = (
                            max(time.time(), deadline - mirror_reserve)
                            if need_mirror
                            else deadline
                        )
                        summary["artists"] = watch_artists(cfg, state, lib, artists_deadline)

                    if (
                        not skip_playlists
                        and cfg.spotify_configured
                        and cfg.sync_playlists
                        and cfg.navidrome_user
                        and time.time() < deadline
                    ):
                        from huntarr import spsync

                        try:
                            summary["mirror"] = mirror(
                                cfg,
                                spsync.CachedSpotify(state, prefix=cfg.playlist_prefix),
                                state,
                                eff_apply,
                                deadline,
                            )
                        except Exception as exc:           # noqa: BLE001
                            msg = redact_text(str(exc))
                            log.error("playlist mirror failed: %s", msg)
                            summary["mirror"] = {"error": msg}

                    reseeded = auto_reseed(cfg, state)
                    if reseeded:
                        summary["reseed"] = reseeded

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
                            f"huntarr: {new_wants} new want(s), {total_grabs} grabbed -> {target}",
                            tags=["huntarr"],
                        )
                    hard_fail = (
                        not summary["storage"]["ok"]
                        or lib is None
                        or int(hunt_s.get("transport_error") or 0) >= 3
                    )
                    return 1 if hard_fail else 0
            except Exception as exc:
                log.exception("pass crashed (apply=%s): %s", eff_apply, exc)
                error = redact_text(str(exc))
                _write_heartbeat(cfg, "crashed", {"apply": eff_apply, "error": error})
                try:
                    with HuntarrState(cfg.state_db) as st:
                        st.events.record_pass(
                            int(started_ts),
                            time.time() - started_ts,
                            eff_apply,
                            False,
                            json.dumps({"apply": eff_apply, "error": error[:300]}),
                        )
                except Exception as rec_exc:              # noqa: BLE001
                    log.warning("failed to record crashed pass: %s", rec_exc)
                return 1
    except LockBusy:
        log.info("another huntarr pass is running — exiting cleanly")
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
