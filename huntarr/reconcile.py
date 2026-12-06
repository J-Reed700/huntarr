"""Want reconciliation against the beets library, slskd transfers, and quarantine.

Layer 4 — advances open wants to ``done``, ``wanted`` (with backoff), or ``exhausted``.
"""
from __future__ import annotations

import dataclasses
import errno
import logging
import os
import re
import sqlite3
import time

from huntarr import domain, libquery
from huntarr.config import HuntarrConfig
from huntarr.helpers.library_remove import PRUNE_SUBDIR
from huntarr.notify import Notifier
from huntarr.ports import LibraryBackendError, LibraryOracle, TransferClient
from huntarr.slskd_client import SlskdError, norm_dir
from huntarr.state import HuntarrState, Want
from huntarr.ytmusic_download import MAX_DOWNLOAD_SECONDS

log = logging.getLogger("huntarr.pipeline")


def unsent_claim_seconds(cfg: HuntarrConfig) -> int:
    """How old a claim must be before reconcile may treat it as never sent (DATA-8).

    A process holds a claim from ``claim_grab`` until the grab is recorded: a pass for at
    most its deadline plus one last download (the scheduler kills it ``KILL_GRACE``
    seconds past the deadline, and the longest download is ``MAX_DOWNLOAD_SECONDS``); an
    on-demand grab for one download or one enqueue. Twice the longest of these is past
    any live sender, so an older claim with nothing recorded and nothing in slskd was
    left by a process that died before sending."""
    return 2 * (cfg.pass_deadline + MAX_DOWNLOAD_SECONDS)


def _quarantine_index(cfg: HuntarrConfig) -> dict[str, str]:
    """Walk ``cfg.quarantine_dir`` lazily only when a stale grab needs attribution."""
    roots = (
        "music",
        "duplicates",
        "not_wanted",
        "blocked_artist",
        "recovery",
        "superseded",
        PRUNE_SUBDIR,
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
                    if not nested and not record(entry.name, f"{cat} ({stamp})"):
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
        "unsent": 0,
    }
    now_ts = time.time() if now is None else float(now)
    unsent_after = unsent_claim_seconds(cfg)
    # Never sooner than a claim can be known unsent: a sender may still hold it.
    stale_after = max(cfg.grab_stale_seconds, unsent_after)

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

    def claim_age(want: Want) -> float:
        """Seconds since the want was claimed (0 when it is not)."""
        return now_ts - want.grabbed_ts if want.grabbed_ts else 0.0

    def fail_grab(want: Want, *, fast: bool, q_reason: str | None = None) -> None:
        user = want.grabbed_username
        if (
            user
            and claim_age(want) > unsent_after
            and state.grabs.record_sent_claim(want.id, user, want.grabbed_dir, want.grabbed_ts)
        ):
            # Sent, past any live sender, with no grab recorded: its process died between
            # the send and the record. Count the grab now, so it fails like any grab,
            # spending an attempt on a folder that is not sent again.
            state.peers.record_peer_grab(user)
            want = dataclasses.replace(want, attempts=want.attempts + 1)
        if fast:
            state.events.log_event(
                "download_failed",
                want.artist,
                want.album,
                f"peer {want.grabbed_username}: transfer errored",
            )
            if want.grabbed_username and not domain.is_external_grab(want.grabbed_username):
                state.peers.record_peer_outcome(want.grabbed_username, False)
        elif q_reason:
            stats["quarantined"] += 1
            state.events.log_event("import_failed", want.artist, want.album, q_reason)
        elif want.grabbed_username and not domain.is_external_grab(want.grabbed_username):
            state.peers.record_peer_outcome(want.grabbed_username, False)

        abandon(want)
        browse = want.bound_kind == "browse"
        if browse or want.attempts >= cfg.max_attempts:
            why = (
                "last download failed outright"
                if fast
                else (f"quarantined by beets: {q_reason}" if q_reason else "never landed")
            )
            outcome = "exhausted"
            moved = state.want_status.set_status(
                want.id,
                "exhausted",
                f"Discover download: {why} — download it again from Discover"
                if browse
                else f"{want.attempts} attempts, {why}",
                from_statuses=("grabbed",),
                grabbed_by=(want.grabbed_username, want.grabbed_dir),
            )
        else:
            outcome = "failed_fast" if fast else "reverted"
            moved = state.grabs.release_grab(
                want.id,
                want.grabbed_username,
                want.grabbed_dir,
                retry_in=0 if fast else domain.backoff_delay(cfg.backoff_seconds, want.attempts),
            )
        if moved:
            stats[outcome] += 1

    def no_transfer(want: Want) -> bool:
        """slskd shows no transfer for the claim (an external grab has none to show)."""
        if domain.is_external_grab(want.grabbed_username):
            return True
        key = (want.grabbed_username or "", norm_dir(want.grabbed_dir or ""))
        return dl_states is not None and key not in dl_states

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
                # Failed while its sender may still record the grab: wait for that record,
                # or for the bound past any sender, so the failure is counted once.
                if claim_age(want) > unsent_after or state.grabs.grab_recorded(
                    want.id, want.grabbed_username, want.grabbed_dir, want.grabbed_ts
                ):
                    fail_grab(want, fast=True)
                return
        if (
            want.status == "grabbed"
            and claim_age(want) > unsent_after
            and (no_transfer(want) or (dl_states is None and claim_age(want) > stale_after))
            and state.grabs.release_unsent_claim(
                want.id, want.grabbed_username, want.grabbed_dir, want.grabbed_ts
            )
        ):
            if dl_states is None:
                # slskd could not show whether a sender that died after enqueueing left
                # a transfer: cancel any.
                abandon(want)
            stats["unsent"] += 1
            log.info("released a claim with no grab recorded: %s — %s", want.artist, want.album)
            return
        if want.status == "grabbed" and claim_age(want) > stale_after:
            leaf = domain.dir_leaf(want.grabbed_dir or "")
            q_reason = get_qindex().get(leaf) if leaf else None
            fail_grab(want, fast=False, q_reason=q_reason)
            return
        if want.status == "wanted" and domain.misses_exhausted(
            want.search_misses,
            want.window_misses,
            in_drop_window=want.in_drop_window(now_ts),
            cap=cfg.search_miss_cap,
        ):
            if not state.want_status.set_status(want.id, "exhausted", miss_reason, from_statuses=("wanted",)):
                return
            stats["exhausted"] += 1
            if log_unfindable:
                log.warning(
                    "UNFINDABLE %s — %s (%d misses)",
                    want.artist,
                    want.album,
                    want.search_misses,
                )

    active_backend = cfg.library_backend

    for want in state.want_queries.all_open():
        # --- Upgrade wants ---------------------------------------------------
        if want.spotify_album_id.startswith("upgrade:"):
            parsed_up = domain.parse_library_want_key(want.spotify_album_id, "upgrade")
            if parsed_up is None:
                if state.want_status.set_status(
                    want.id,
                    "exhausted",
                    "invalid upgrade album key",
                    from_statuses=("wanted", "grabbed"),
                ):
                    stats["exhausted"] += 1
                continue

            key_backend, album_id = parsed_up
            if key_backend == active_backend:
                ac = lib.album_coverage(album_id, want.track_count, cfg.owned_coverage)
                if ac is None:
                    if state.want_status.set_status(
                        want.id,
                        "done",
                        f"{active_backend} album {album_id} removed or merged",
                        from_statuses=(want.status,),
                    ):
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
                if not state.want_status.set_status(
                    want.id, "done", f"upgraded: {lossless} lossless tracks", from_statuses=(want.status,)
                ):
                    continue
                if want.status == "grabbed" and want.grabbed_username:
                    state.peers.record_peer_outcome(want.grabbed_username, True)
                stats["done"] += 1
                log.info("UPGRADED %s — %s (%d lossless tracks)", want.artist, want.album, lossless)
                continue

            reconcile_grab_or_misses(
                want, f"no lossless copy found in {want.search_misses} searches"
            )
            continue

        # --- Gap-fill wants --------------------------------------------------
        if want.spotify_album_id.startswith("gapfill:"):
            parsed_gap = domain.parse_library_want_key(want.spotify_album_id, "gapfill")
            if parsed_gap is not None and parsed_gap[0] == active_backend:
                aid = parsed_gap[1]
                ac = lib.album_coverage(aid, want.track_count, cfg.owned_coverage)
                if ac is None:
                    if state.want_status.set_status(
                        want.id,
                        "done",
                        f"{active_backend} album {aid} removed or merged",
                        from_statuses=(want.status,),
                    ):
                        stats["done"] += 1
                    continue
                if ac.owned:
                    if not state.want_status.set_status(
                        want.id,
                        "done",
                        f"gap filled: {ac.item_count}/{ac.expected} ({ac.coverage:.0%})",
                        from_statuses=(want.status,),
                    ):
                        continue
                    if want.status == "grabbed" and want.grabbed_username:
                        state.peers.record_peer_outcome(want.grabbed_username, True)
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

        # --- Discover downloads ----------------------------------------------
        # A peer's folder, not an album beets can match by name: done when its
        # transfer finishes, and never handed to the hunt.
        if want.bound_kind == "browse":
            if want.status == "wanted":
                if state.want_status.set_status(
                    want.id,
                    "exhausted",
                    "Discover download not sent — download it again from Discover",
                    from_statuses=("wanted",),
                ):
                    stats["exhausted"] += 1
                continue
            dl = (dl_states or {}).get((want.grabbed_username or "", norm_dir(want.grabbed_dir or "")))
            finished = (
                dl is not None
                and not dl.get("active")
                and int(dl.get("succeeded") or 0) > 0
                and not _is_fast_fail(dl, want.track_count, cfg.owned_coverage)
            )
            if want.status == "grabbed" and finished:
                if state.want_status.set_status(
                    want.id,
                    "done",
                    f"downloaded from {want.grabbed_username}",
                    from_statuses=("grabbed",),
                    grabbed_by=(want.grabbed_username, want.grabbed_dir),
                ):
                    state.peers.record_peer_outcome(want.grabbed_username, True)
                    stats["done"] += 1
                continue
            reconcile_grab_or_misses(want, "")
            continue

        # --- Standard & recovery wants --------------------------------------
        result = lib.lookup_owned(
            want.artist,
            want.album,
            rgid=want.rgid or None,
            expected_tracks=want.track_count,
            min_coverage=cfg.owned_coverage,
        )
        if result.owned:
            disk_ok = True
            if want.bound_kind == "recovery" and result.album_id is not None:
                disk_ok = _recovery_files_present(cfg, result.album_id, want.track_count)
            if disk_ok:
                if not state.want_status.set_status(
                    want.id,
                    "done",
                    f"{active_backend} album {result.album_id} ({result.item_count} items)",
                    from_statuses=(want.status,),
                ):
                    continue
                if want.status == "grabbed" and want.grabbed_username:
                    state.peers.record_peer_outcome(want.grabbed_username, True)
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
    "reconcile",
    "unsent_claim_seconds",
]
