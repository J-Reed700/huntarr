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

from music_scout.clients.slskd_client import SlskdError, norm_dir
from music_scout.clients.ytmusic.download import MAX_DOWNLOAD_SECONDS
from music_scout.core import domain
from music_scout.core.config import MusicScoutConfig
from music_scout.core.ports import LibraryBackendError, LibraryOracle, TransferClient
from music_scout.data.library.libquery import facade as libquery
from music_scout.data.removal.library_remove import PRUNE_SUBDIR
from music_scout.data.state import MusicScoutState, Want
from music_scout.infra.notify import Notifier

log = logging.getLogger("music_scout.pipeline")


def unsent_claim_seconds(cfg: MusicScoutConfig) -> int:
    """How old a claim must be before reconcile may treat it as never sent (DATA-8).

    A process holds a claim from ``claim_grab`` until the grab is recorded: a pass for at
    most its deadline plus one last download (the scheduler kills it ``KILL_GRACE``
    seconds past the deadline, and the longest download is ``MAX_DOWNLOAD_SECONDS``); an
    on-demand grab for one download or one enqueue. Twice the longest of these is past
    any live sender, so an older claim with nothing recorded and nothing in slskd was
    left by a process that died before sending."""
    return 2 * (cfg.pass_deadline + MAX_DOWNLOAD_SECONDS)


def _quarantine_index(cfg: MusicScoutConfig) -> dict[str, str]:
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
    cfg: MusicScoutConfig,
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


@dataclasses.dataclass
class _ReconcileCtx:
    cfg: MusicScoutConfig
    state: MusicScoutState
    lib: LibraryOracle
    slskd: TransferClient | None
    dl_states: dict[tuple[str, str], dict] | None
    now_ts: float
    unsent_after: float
    stale_after: float
    active_backend: str
    stats: dict[str, int] = dataclasses.field(
        default_factory=lambda: {
            "done": 0,
            "reverted": 0,
            "exhausted": 0,
            "failed_fast": 0,
            "quarantined": 0,
            "unsent": 0,
        }
    )
    qindex: dict[str, str] | None = None

    def get_qindex(self) -> dict[str, str]:
        if self.qindex is None:
            self.qindex = _quarantine_index(self.cfg)
        return self.qindex


def _load_dl_states(slskd: TransferClient | None) -> dict[tuple[str, str], dict] | None:
    if slskd is None:
        return None
    try:
        return slskd.download_states()
    except SlskdError as exc:
        log.warning("transfer snapshot unavailable: %s", exc)
        return None


def _claim_age(ctx: _ReconcileCtx, want: Want) -> float:
    """Seconds since the want was claimed (0 when it is not)."""
    return ctx.now_ts - want.grabbed_ts if want.grabbed_ts else 0.0


def _no_transfer(ctx: _ReconcileCtx, want: Want) -> bool:
    """slskd shows no transfer for the claim (an external grab has none to show)."""
    if domain.is_external_grab(want.grabbed_username):
        return True
    key = (want.grabbed_username or "", norm_dir(want.grabbed_dir or ""))
    return ctx.dl_states is not None and key not in ctx.dl_states


def _abandon(ctx: _ReconcileCtx, want: Want) -> None:
    if ctx.slskd is None or not want.grabbed_username or not want.grabbed_dir:
        return
    if domain.is_external_grab(want.grabbed_username):
        return
    try:
        n = ctx.slskd.cancel_dir(want.grabbed_username, want.grabbed_dir)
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


def _mark_done(
    ctx: _ReconcileCtx,
    want: Want,
    reason: str,
    *,
    from_statuses: tuple[str, ...] | None = None,
    grabbed_by: tuple[str, str] | None = None,
    record_peer: bool = False,
) -> bool:
    """Advance *want* to ``done``, optionally record peer success, and bump stats."""
    if not ctx.state.want_status.set_status(
        want.id,
        "done",
        reason,
        from_statuses=from_statuses if from_statuses is not None else (want.status,),
        grabbed_by=grabbed_by,
    ):
        return False
    if record_peer and want.status == "grabbed" and want.grabbed_username:
        ctx.state.peers.record_peer_outcome(want.grabbed_username, True)
    ctx.stats["done"] += 1
    return True


def _fail_grab(ctx: _ReconcileCtx, want: Want, *, fast: bool, q_reason: str | None = None) -> None:
    user = want.grabbed_username
    if (
        user
        and _claim_age(ctx, want) > ctx.unsent_after
        and ctx.state.grabs.record_sent_claim(want.id, user, want.grabbed_dir, want.grabbed_ts)
    ):
        # Sent, past any live sender, with no grab recorded: its process died between
        # the send and the record. Count the grab now, so it fails like any grab,
        # spending an attempt on a folder that is not sent again.
        ctx.state.peers.record_peer_grab(user)
        want = dataclasses.replace(want, attempts=want.attempts + 1)
    if fast:
        ctx.state.events.log_event(
            "download_failed",
            want.artist,
            want.album,
            f"peer {want.grabbed_username}: transfer errored",
        )
        if want.grabbed_username and not domain.is_external_grab(want.grabbed_username):
            ctx.state.peers.record_peer_outcome(want.grabbed_username, False)
    elif q_reason:
        ctx.stats["quarantined"] += 1
        ctx.state.events.log_event("import_failed", want.artist, want.album, q_reason)
    elif want.grabbed_username and not domain.is_external_grab(want.grabbed_username):
        ctx.state.peers.record_peer_outcome(want.grabbed_username, False)

    _abandon(ctx, want)
    browse = want.bound_kind == "browse"
    if browse or want.attempts >= ctx.cfg.max_attempts:
        why = (
            "last download failed outright"
            if fast
            else (f"quarantined by beets: {q_reason}" if q_reason else "never landed")
        )
        outcome = "exhausted"
        moved = ctx.state.want_status.set_status(
            want.id,
            "exhausted",
            f"Discover download: {why} — download it again from Discover"
            if browse
            else f"{want.attempts} attempts, {why}",
            from_statuses=("grabbed",),
            grabbed_by=(want.grabbed_username or "", want.grabbed_dir or ""),
        )
    else:
        outcome = "failed_fast" if fast else "reverted"
        moved = ctx.state.grabs.release_grab(
            want.id,
            want.grabbed_username,
            want.grabbed_dir,
            retry_in=0 if fast else domain.backoff_delay(ctx.cfg.backoff_seconds, want.attempts),
        )
    if moved:
        ctx.stats[outcome] += 1


def _reconcile_grab_or_misses(
    ctx: _ReconcileCtx, want: Want, miss_reason: str, *, log_unfindable: bool = False
) -> None:
    if (
        want.status == "grabbed"
        and ctx.dl_states is not None
        and not domain.is_external_grab(want.grabbed_username)
    ):
        dl = ctx.dl_states.get((want.grabbed_username or "", norm_dir(want.grabbed_dir or "")))
        if _is_fast_fail(dl, want.track_count, ctx.cfg.owned_coverage):
            # Failed while its sender may still record the grab: wait for that record,
            # or for the bound past any sender, so the failure is counted once.
            if _claim_age(ctx, want) > ctx.unsent_after or ctx.state.grabs.grab_recorded(
                want.id, want.grabbed_username, want.grabbed_dir, want.grabbed_ts
            ):
                _fail_grab(ctx, want, fast=True)
            return
    if (
        want.status == "grabbed"
        and _claim_age(ctx, want) > ctx.unsent_after
        and (_no_transfer(ctx, want) or (ctx.dl_states is None and _claim_age(ctx, want) > ctx.stale_after))
        and ctx.state.grabs.release_unsent_claim(
            want.id, want.grabbed_username, want.grabbed_dir, want.grabbed_ts
        )
    ):
        if ctx.dl_states is None:
            # slskd could not show whether a sender that died after enqueueing left
            # a transfer: cancel any.
            _abandon(ctx, want)
        ctx.stats["unsent"] += 1
        log.info("released a claim with no grab recorded: %s — %s", want.artist, want.album)
        return
    if want.status == "grabbed" and _claim_age(ctx, want) > ctx.stale_after:
        leaf = domain.dir_leaf(want.grabbed_dir or "")
        q_reason = ctx.get_qindex().get(leaf) if leaf else None
        _fail_grab(ctx, want, fast=False, q_reason=q_reason)
        return
    if want.status == "wanted" and domain.misses_exhausted(
        want.search_misses,
        want.window_misses,
        in_drop_window=want.in_drop_window(ctx.now_ts),
        cap=ctx.cfg.search_miss_cap,
    ):
        if not ctx.state.want_status.set_status(want.id, "exhausted", miss_reason, from_statuses=("wanted",)):
            return
        ctx.stats["exhausted"] += 1
        if log_unfindable:
            log.warning(
                "UNFINDABLE %s — %s (%d misses)",
                want.artist,
                want.album,
                want.search_misses,
            )


def _reconcile_upgrade(ctx: _ReconcileCtx, want: Want) -> None:
    parsed_up = domain.parse_library_want_key(want.spotify_album_id, "upgrade")
    if parsed_up is None:
        if ctx.state.want_status.set_status(
            want.id,
            "exhausted",
            "invalid upgrade album key",
            from_statuses=("wanted", "grabbed"),
        ):
            ctx.stats["exhausted"] += 1
        return

    key_backend, album_id = parsed_up
    if key_backend == ctx.active_backend:
        ac = ctx.lib.album_coverage(album_id, want.track_count, ctx.cfg.owned_coverage)
        if ac is None:
            _mark_done(ctx, want, f"{ctx.active_backend} album {album_id} removed or merged")
            return
        target_aid: int | None = album_id
        expected_cnt = want.track_count or ac.expected or 1
    else:
        # Cross-backend upgrade want (e.g. seeded under beets, now running
        # navidrome): never index the active backend by another backend's ID.
        looked = ctx.lib.lookup_owned(
            want.artist,
            want.album,
            expected_tracks=want.track_count,
            min_coverage=ctx.cfg.owned_coverage,
        )
        target_aid = looked.album_id
        expected_cnt = want.track_count or looked.expected or 1

    lossless = ctx.lib.lossless_count(target_aid) if target_aid is not None else 0
    target = max(1, int(expected_cnt * ctx.cfg.owned_coverage))
    if target_aid is not None and lossless >= target:
        if _mark_done(ctx, want, f"upgraded: {lossless} lossless tracks", record_peer=True):
            log.info("UPGRADED %s — %s (%d lossless tracks)", want.artist, want.album, lossless)
        return

    _reconcile_grab_or_misses(ctx, want, f"no lossless copy found in {want.search_misses} searches")


def _reconcile_gapfill(ctx: _ReconcileCtx, want: Want) -> bool:
    parsed_gap = domain.parse_library_want_key(want.spotify_album_id, "gapfill")
    if parsed_gap is None or parsed_gap[0] != ctx.active_backend:
        return False
    aid = parsed_gap[1]
    ac = ctx.lib.album_coverage(aid, want.track_count, ctx.cfg.owned_coverage)
    if ac is None:
        _mark_done(ctx, want, f"{ctx.active_backend} album {aid} removed or merged")
        return True
    if ac.owned:
        if _mark_done(
            ctx,
            want,
            f"gap filled: {ac.item_count}/{ac.expected} ({ac.coverage:.0%})",
            record_peer=True,
        ):
            log.info(
                "DONE(gapfill) %s — %s (%d/%d, %.0f%%)",
                want.artist,
                want.album,
                ac.item_count,
                ac.expected,
                ac.coverage * 100,
            )
        return True
    return False


def _reconcile_browse(ctx: _ReconcileCtx, want: Want) -> None:
    if want.status == "wanted":
        if ctx.state.want_status.set_status(
            want.id,
            "exhausted",
            "Discover download not sent — download it again from Discover",
            from_statuses=("wanted",),
        ):
            ctx.stats["exhausted"] += 1
        return
    dl = (ctx.dl_states or {}).get((want.grabbed_username or "", norm_dir(want.grabbed_dir or "")))
    finished = (
        dl is not None
        and not dl.get("active")
        and int(dl.get("succeeded") or 0) > 0
        and not _is_fast_fail(dl, want.track_count, ctx.cfg.owned_coverage)
    )
    if want.status == "grabbed" and finished:
        _mark_done(
            ctx,
            want,
            f"downloaded from {want.grabbed_username}",
            from_statuses=("grabbed",),
            grabbed_by=(want.grabbed_username or "", want.grabbed_dir or ""),
            record_peer=True,
        )
        return
    _reconcile_grab_or_misses(ctx, want, "")


def _reconcile_standard(ctx: _ReconcileCtx, want: Want) -> None:
    result = ctx.lib.lookup_owned(
        want.artist,
        want.album,
        rgid=want.rgid or None,
        expected_tracks=want.track_count,
        min_coverage=ctx.cfg.owned_coverage,
    )
    if result.owned:
        disk_ok = True
        if want.bound_kind == "recovery" and result.album_id is not None:
            disk_ok = _recovery_files_present(ctx.cfg, result.album_id, want.track_count)
        if disk_ok:
            if _mark_done(
                ctx,
                want,
                f"{ctx.active_backend} album {result.album_id} ({result.item_count} items)",
                record_peer=True,
            ):
                log.info(
                    "DONE %s — %s (%s album %s, coverage %.0f%%)",
                    want.artist,
                    want.album,
                    ctx.active_backend,
                    result.album_id,
                    result.coverage * 100,
                )
            return

    _reconcile_grab_or_misses(
        ctx,
        want,
        f"unfindable: {want.search_misses} searches, no viable candidate",
        log_unfindable=True,
    )


def _dispatch_want(ctx: _ReconcileCtx, want: Want) -> None:
    if want.spotify_album_id.startswith("upgrade:"):
        _reconcile_upgrade(ctx, want)
        return
    if want.spotify_album_id.startswith("gapfill:") and _reconcile_gapfill(ctx, want):
        return
    if want.bound_kind == "browse":
        _reconcile_browse(ctx, want)
        return
    _reconcile_standard(ctx, want)


def reconcile(
    cfg: MusicScoutConfig,
    state: MusicScoutState,
    lib: LibraryOracle,
    slskd: TransferClient | None,
    now: float | None = None,
    *,
    notifier: Notifier | None = None,
) -> dict[str, int]:
    """Check every open want against beets + slskd transfers; advance state."""
    unsent_after = unsent_claim_seconds(cfg)
    ctx = _ReconcileCtx(
        cfg=cfg,
        state=state,
        lib=lib,
        slskd=slskd,
        dl_states=_load_dl_states(slskd),
        now_ts=time.time() if now is None else float(now),
        unsent_after=unsent_after,
        # Never sooner than a claim can be known unsent: a sender may still hold it.
        stale_after=max(cfg.grab_stale_seconds, unsent_after),
        active_backend=cfg.library_backend,
    )

    for want in state.want_queries.all_open():
        _dispatch_want(ctx, want)

    if ctx.stats["exhausted"] and notifier is not None:
        notifier.send(
            f"music-scout: {ctx.stats['exhausted']} want(s) exhausted all attempts — "
            "`docker exec music-scout music-scout status` for the list",
            force=True,
            bucket="alert",
            tags=["music-scout", "warning"],
        )
    return ctx.stats


__all__ = [
    "reconcile",
    "unsent_claim_seconds",
]
