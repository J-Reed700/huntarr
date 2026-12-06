"""Want reconciliation against the beets library, slskd transfers, and quarantine.

Layer 4 — advances open wants to ``done``, ``wanted`` (with backoff), or ``exhausted``.
"""
from __future__ import annotations

import errno
import logging
import os
import re
import sqlite3
import time

from huntarr import domain, libquery
from huntarr.config import HuntarrConfig
from huntarr.notify import Notifier
from huntarr.ports import LibraryBackendError, LibraryOracle, TransferClient
from huntarr.slskd_client import SlskdError, norm_dir
from huntarr.state import HuntarrState, Want

log = logging.getLogger("huntarr.pipeline")


def _backoff(cfg: HuntarrConfig, attempts: int) -> int:
    idx = min(max(attempts - 1, 0), len(cfg.backoff_seconds) - 1)
    return cfg.backoff_seconds[idx]


def _quarantine_index(cfg: HuntarrConfig) -> dict[str, str]:
    """Walk ``cfg.quarantine_dir`` lazily only when a stale grab needs attribution."""
    roots = (
        "music",
        "duplicates",
        "not_wanted",
        "blocked_artist",
        "recovery",
        "superseded",
        "library_prune",
    )
    max_dirs = 60
    max_entries = 200_000
    datish = re.compile(r"\d{4}-?\d{2}-?\d{2}")
    out: dict[str, str] = {}

    def record(name: str, label: str) -> bool:
        out.setdefault(name, label)
        return len(out) < max_entries

    for cat in roots:
        root = cfg.quarantine_dir / cat
        try:
            if not root.is_dir():
                continue
        except OSError as exc:
            log.warning("quarantine root %s unreadable (%s) — continuing", root, exc)
            continue
        try:
            kids = [d for d in root.iterdir() if d.is_dir()]
            kids.sort(key=lambda d: (bool(datish.match(d.name)), d.name), reverse=True)
            for date_dir in kids[:max_dirs]:
                stamp = date_dir.name
                for entry in date_dir.iterdir():
                    if not entry.is_dir():
                        if not record(entry.name, f"{cat} ({stamp})"):
                            return out
                        continue
                    nested = False
                    if cat == "music":
                        try:
                            for leaf in entry.iterdir():
                                nested = True
                                if not record(leaf.name, f"{cat}/{entry.name} ({stamp})"):
                                    return out
                        except OSError:
                            pass
                    if not nested:
                        if not record(entry.name, f"{cat} ({stamp})"):
                            return out
        except OSError as exc:
            log.debug("quarantine walk failed for %s: %s", cat, exc)
    log.info("quarantine index: %d entries across %d category roots", len(out), len(roots))
    return out


def _recovery_files_present(
    cfg: HuntarrConfig,
    album_id: int,
    expected_tracks: int | None,
) -> bool:
    """Verify every beets track for *album_id* exists on disk before allowing a
    ``source == 'recovery'`` want to be marked ``done``."""
    try:
        paths = libquery.album_item_paths(cfg, album_id)
    except (LibraryBackendError, sqlite3.Error, OSError):
        return False

    if not paths:
        return False
    present = 0
    for raw_path in paths:
        host_p = domain.container_to_host_path(cfg, raw_path)
        if host_p is None:
            continue
        try:
            os.stat(host_p)
            present += 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            if exc.errno in (errno.ENOTCONN, errno.EIO, errno.EACCES):
                log.warning("recovery disk verify blocked (%s) on %s", exc, host_p)
                return False
            continue
    exp = expected_tracks or len(paths)
    if exp <= 0:
        return False
    return present >= len(paths) and (present / exp) >= cfg.owned_coverage


def _is_fast_fail(dl: dict | None, expected_tracks: int | None, min_coverage: float) -> bool:
    if not dl or dl.get("active", 0) > 0:
        return False
    errored = int(dl.get("errored") or 0)
    if errored <= 0:
        return False
    succeeded = int(dl.get("succeeded") or 0)
    if succeeded == 0:
        return True
    exp = expected_tracks or int(dl.get("total") or 1)
    min_needed = max(1, int(exp * min_coverage))
    return succeeded < min_needed


def _parse_backend_album_key(key: str, prefix: str) -> tuple[str, int] | None:
    """Parse ``<prefix>:<backend>:<album_id>`` (e.g. ``upgrade:beets:42``)."""
    parts = (key or "").split(":")
    if len(parts) != 3 or parts[0] != prefix or not parts[1]:
        return None
    try:
        return parts[1].strip().lower(), int(parts[2])
    except ValueError:
        return None


def _active_backend_name(cfg: HuntarrConfig) -> str:
    raw = getattr(cfg, "library_backend", "beets")
    return raw.strip().lower() if isinstance(raw, str) and raw.strip() else "beets"


def reconcile(
    cfg: HuntarrConfig,
    state: HuntarrState,
    lib: LibraryOracle,
    slskd: TransferClient | None,
    now: float | None = None,
    *,
    notifier: Notifier | None = None,
) -> dict[str, int]:
    """Check every open want against beets + slskd transfers; advance state."""
    stats = {
        "done": 0,
        "reverted": 0,
        "exhausted": 0,
        "failed_fast": 0,
        "quarantined": 0,
    }
    now_ts = time.time() if now is None else float(now)

    dl_states: dict[tuple[str, str], dict] | None = None
    if slskd is not None:
        try:
            dl_states = slskd.download_states()
        except SlskdError as exc:
            log.warning("transfer snapshot unavailable: %s", exc)

    qindex: dict[str, str] | None = None

    def get_qindex() -> dict[str, str]:
        nonlocal qindex
        if qindex is None:
            qindex = _quarantine_index(cfg)
        return qindex

    def abandon(want: Want) -> None:
        if slskd is None or not want.grabbed_username or not want.grabbed_dir:
            return
        if domain.is_external_grab(want.grabbed_username):
            return
        try:
            n = slskd.cancel_dir(want.grabbed_username, want.grabbed_dir)
            if n:
                log.info(
                    "cancelled %d orphaned transfer(s) from %s for %s — %s",
                    n,
                    want.grabbed_username,
                    want.artist,
                    want.album,
                )
        except SlskdError as exc:
            log.debug("orphan cancel failed: %s", exc)

    def fail_grab(want: Want, *, fast: bool, q_reason: str | None = None) -> None:
        if fast:
            state.log_event(
                "download_failed",
                want.artist,
                want.album,
                f"peer {want.grabbed_username}: transfer errored",
            )
            if want.grabbed_username and not domain.is_external_grab(want.grabbed_username):
                state.record_peer_outcome(want.grabbed_username, False)
        elif q_reason:
            stats["quarantined"] += 1
            state.log_event("import_failed", want.artist, want.album, q_reason)
        elif want.grabbed_username and not domain.is_external_grab(want.grabbed_username):
            state.record_peer_outcome(want.grabbed_username, False)

        abandon(want)
        if want.attempts >= cfg.max_attempts:
            why = (
                "last download failed outright"
                if fast
                else (f"quarantined by beets: {q_reason}" if q_reason else "never landed")
            )
            state.set_status(want.id, "exhausted", f"{want.attempts} attempts, {why}")
            stats["exhausted"] += 1
        elif fast:
            state.revert_to_wanted(want.id, 0)
            stats["failed_fast"] += 1
        else:
            state.revert_to_wanted(want.id, _backoff(cfg, want.attempts))
            stats["reverted"] += 1

    def reconcile_grab_or_misses(
        want: Want, miss_reason: str, *, log_unfindable: bool = False
    ) -> None:
        if (
            want.status == "grabbed"
            and dl_states is not None
            and not domain.is_external_grab(want.grabbed_username)
        ):
            dl = dl_states.get((want.grabbed_username or "", norm_dir(want.grabbed_dir or "")))
            if _is_fast_fail(dl, want.track_count, cfg.owned_coverage):
                fail_grab(want, fast=True)
                return
        if (
            want.status == "grabbed"
            and want.grabbed_ts
            and now_ts - want.grabbed_ts > cfg.grab_stale_seconds
        ):
            leaf = domain.dir_leaf(want.grabbed_dir or "")
            q_reason = get_qindex().get(leaf) if leaf else None
            fail_grab(want, fast=False, q_reason=q_reason)
            return
        if want.status == "wanted" and want.search_misses >= cfg.search_miss_cap:
            state.set_status(want.id, "exhausted", miss_reason)
            stats["exhausted"] += 1
            if log_unfindable:
                log.warning(
                    "UNFINDABLE %s — %s (%d misses)",
                    want.artist,
                    want.album,
                    want.search_misses,
                )

    active_backend = _active_backend_name(cfg)

    for want in state.all_open():
        # --- Upgrade wants ---------------------------------------------------
        if want.source == "upgrade" and want.spotify_album_id.startswith("upgrade:"):
            parsed_up = _parse_backend_album_key(want.spotify_album_id, "upgrade")
            if parsed_up is None:
                state.set_status(want.id, "exhausted", "invalid upgrade album key")
                stats["exhausted"] += 1
                continue

            key_backend, album_id = parsed_up
            if key_backend == active_backend:
                ac = lib.album_coverage(album_id, want.track_count, cfg.owned_coverage)
                if ac is None:
                    state.set_status(
                        want.id,
                        "done",
                        f"{active_backend} album {album_id} removed or merged",
                    )
                    stats["done"] += 1
                    continue
                target_aid: int | None = album_id
                expected_cnt = want.track_count or ac.expected or 1
            else:
                # Cross-backend upgrade want (e.g. seeded under beets, now running
                # navidrome): never index the active backend by another backend's ID.
                looked = lib.lookup_owned(
                    want.artist,
                    want.album,
                    expected_tracks=want.track_count,
                    min_coverage=cfg.owned_coverage,
                )
                target_aid = looked.album_id
                expected_cnt = want.track_count or looked.expected or 1

            lossless = lib.lossless_count(target_aid) if target_aid is not None else 0
            target = max(1, int(expected_cnt * cfg.owned_coverage))
            if target_aid is not None and lossless >= target:
                state.set_status(want.id, "done", f"upgraded: {lossless} lossless tracks")
                if want.status == "grabbed" and want.grabbed_username:
                    state.record_peer_outcome(want.grabbed_username, True)
                stats["done"] += 1
                log.info("UPGRADED %s — %s (%d lossless tracks)", want.artist, want.album, lossless)
                continue

            reconcile_grab_or_misses(
                want, f"no lossless copy found in {want.search_misses} searches"
            )
            continue

        # --- Gap-fill wants --------------------------------------------------
        if want.source == "gapfill" and want.spotify_album_id.startswith("gapfill:"):
            parsed_gap = _parse_backend_album_key(want.spotify_album_id, "gapfill")
            if parsed_gap is not None and parsed_gap[0] == active_backend:
                aid = parsed_gap[1]
                ac = lib.album_coverage(aid, want.track_count, cfg.owned_coverage)
                if ac is None:
                    state.set_status(
                        want.id,
                        "done",
                        f"{active_backend} album {aid} removed or merged",
                    )
                    stats["done"] += 1
                    continue
                if ac.owned:
                    state.set_status(
                        want.id,
                        "done",
                        f"gap filled: {ac.item_count}/{ac.expected} ({ac.coverage:.0%})",
                    )
                    if want.status == "grabbed" and want.grabbed_username:
                        state.record_peer_outcome(want.grabbed_username, True)
                    stats["done"] += 1
                    log.info(
                        "DONE(gapfill) %s — %s (%d/%d, %.0f%%)",
                        want.artist,
                        want.album,
                        ac.item_count,
                        ac.expected,
                        ac.coverage * 100,
                    )
                    continue

        # --- Standard & recovery wants --------------------------------------
        rgid = domain.extract_rgid_from_key(want.spotify_album_id)
        result = lib.lookup_owned(
            want.artist,
            want.album,
            rgid=rgid,
            expected_tracks=want.track_count,
            min_coverage=cfg.owned_coverage,
        )
        if result.owned:
            disk_ok = True
            if want.source == "recovery" and result.album_id is not None:
                disk_ok = _recovery_files_present(cfg, result.album_id, want.track_count)
            if disk_ok:
                state.set_status(
                    want.id,
                    "done",
                    f"{active_backend} album {result.album_id} ({result.item_count} items)",
                )
                if want.status == "grabbed" and want.grabbed_username:
                    state.record_peer_outcome(want.grabbed_username, True)
                stats["done"] += 1
                log.info(
                    "DONE %s — %s (%s album %s, coverage %.0f%%)",
                    want.artist,
                    want.album,
                    active_backend,
                    result.album_id,
                    result.coverage * 100,
                )
                continue

        reconcile_grab_or_misses(
            want,
            f"unfindable: {want.search_misses} searches, no viable candidate",
            log_unfindable=True,
        )

    if stats["exhausted"] and notifier is not None:
        notifier.send(
            f"huntarr: {stats['exhausted']} want(s) exhausted all attempts — "
            "`docker exec huntarr huntarr status` for the list",
            force=True,
            bucket="alert",
            tags=["huntarr", "warning"],
        )
    return stats


__all__ = [
    "_backoff",
    "_is_fast_fail",
    "_quarantine_index",
    "_recovery_files_present",
    "reconcile",
]
