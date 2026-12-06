"""Three-tier acquisition hunting: Soulseek (slskd) -> Prowlarr -> YouTube Music.

Layer 4 — searches candidates, ranks them, and enqueues/downloads matches.
"""
from __future__ import annotations

import logging
import os
import time
from contextlib import nullcontext

from huntarr import domain
from huntarr.config import HuntarrConfig
from huntarr.ports import IndexerClient, TransferClient
from huntarr.prowlarr import ProwlarrError, rank as rank_releases
from huntarr.reconcile import _backoff
from huntarr.slskd_client import SlskdError, rank_candidates
from huntarr.state import HuntarrState, Want

log = logging.getLogger("huntarr.pipeline")


def search_texts_for_want(want: Want) -> list[tuple[str, bool]]:
    """Tiered ``(query, includes_artist)`` fallbacks, tightest-to-loosest."""
    clean_album = domain.norm_album(want.album)
    tiers = [
        (f"{want.artist} {want.album}", True),
        (f"{domain.norm_artist(want.artist)} {clean_album}", True),
        (clean_album, False),
    ]
    seen: set[str] = set()
    out: list[tuple[str, bool]] = []
    for text, has_artist in tiers:
        cleaned = " ".join(text.split())
        if cleaned and cleaned.casefold() not in seen:
            seen.add(cleaned.casefold())
            out.append((cleaned, has_artist))
    return out


def _ytmusic_already_tried(tried: set[tuple[str, str]], playlist_id: str) -> bool:
    for user, dir_ in tried:
        if user == "ytmusic" and (dir_ == playlist_id or dir_.startswith(f"{playlist_id}/")):
            return True
    return False


def _ytmusic_grab_dir(playlist_id: str, dir_path: str) -> str:
    """Encode playlist_id + dropped folder basename so ``domain.dir_leaf()``
    matches beets' quarantine folder name while preserving playlist_id."""
    leaf = os.path.basename((dir_path or "").rstrip("/\\"))
    return f"{playlist_id}/{leaf}" if leaf else playlist_id


def _prowlarr_fallback(
    cfg: HuntarrConfig,
    prowlarr: IndexerClient,
    state: HuntarrState,
    want: Want,
    apply: bool,
    tried: set[tuple[str, str]],
) -> str | None:
    """Ask Prowlarr indexers after repeated Soulseek misses.

    Returns ``"grabbed"``, ``"would_grab"``, ``"changed"`` (the want changed during the
    search, so nothing was sent), or ``None``.
    """
    lossless_only = want.bound_kind == "upgrade"
    for text, has_artist in search_texts_for_want(want):
        if not has_artist:
            continue
        try:
            releases = prowlarr.search(text, cfg.search_timeout)
        except ProwlarrError as exc:
            log.warning("prowlarr search failed for %r: %s", text, exc)
            continue
        ranked = rank_releases(
            releases,
            want.artist,
            want.album,
            prefer_lossless=cfg.prefer_lossless,
            lossless_only=lossless_only,
            tried=tried,
        )
        if not ranked:
            continue
        best = ranked[0]
        if not apply:
            log.info(
                "[dry-run] prowlarr would grab %s — %s: %r via %s (%s, %d MB, lossless=%s)",
                want.artist,
                want.album,
                best.title[:70],
                best.indexer,
                best.protocol,
                best.size >> 20,
                best.lossless,
            )
            state.bump_backoff(want.id, max(cfg.interval * 2, 3600), count_attempt=False)
            return "would_grab"
        for rel in ranked[:2]:
            if not state.claim_hunted(want.id, *rel.key):
                log.info("%s — %s changed during the search — not grabbing", want.artist, want.album)
                return "changed"
            try:
                with state.claim_held(want.id, *rel.key):
                    prowlarr.grab(rel)
            except ProwlarrError as exc:
                log.warning("prowlarr grab failed on %s: %s — trying next", rel.indexer, exc)
                state.note_tried(want.id, *rel.key)
                tried.add(rel.key)
                continue
            state.record_grab(want.id, *rel.key)
            log.info(
                "GRABBED %s — %s via prowlarr/%s (%s, %d MB, lossless=%s): %s",
                want.artist,
                want.album,
                rel.indexer,
                rel.protocol,
                rel.size >> 20,
                rel.lossless,
                rel.title[:70],
            )
            return "grabbed"
    return None


def _ytmusic_fallback(
    cfg: HuntarrConfig,
    state: HuntarrState,
    want: Want,
    apply: bool,
    tried: set[tuple[str, str]],
) -> str | None:
    """Last-resort official YouTube Music album/single fallback after repeated misses.

    Never fires for lossless upgrade wants.
    Returns ``"grabbed"``, ``"would_grab"``, ``"changed"`` (the want changed during the
    search or the download, so the download is not tracked), or ``None``.
    """
    if want.bound_kind == "upgrade":
        return None
    from huntarr import ytmusic

    try:
        cands = ytmusic.search_albums(
            cfg,
            want.artist,
            want.album,
            year=want.year,
            expected_tracks=want.track_count or None,
            limit=3,
        )
    except ytmusic.YtMusicError as exc:
        log.warning("ytmusic search failed for %s — %s: %s", want.artist, want.album, exc)
        return None

    cands = [c for c in cands if not _ytmusic_already_tried(tried, c.playlist_id)]
    if not cands:
        return None

    best = cands[0]
    if not apply:
        log.info(
            "[dry-run] ytmusic would grab %s — %s: %r (%d tracks, score=%.1f, pl=%s)",
            want.artist,
            want.album,
            best.title,
            best.track_count,
            best.score,
            best.playlist_id,
        )
        state.bump_backoff(want.id, max(cfg.interval * 2, 3600), count_attempt=False)
        return "would_grab"

    # Claimed under the playlist id; the landed folder is known only after the download.
    claimed_dir = best.playlist_id
    if not state.claim_hunted(want.id, "ytmusic", claimed_dir):
        log.info("%s — %s changed during the search — not downloading", want.artist, want.album)
        return "changed"
    try:
        with state.claim_held(want.id, "ytmusic", claimed_dir):
            res = ytmusic.download_album(
                cfg,
                best,
                artist_override=want.artist,
                album_override=want.album,
            )
    except ytmusic.YtMusicError as exc:
        log.warning("ytmusic download failed for %s — %s (%s): %s", want.artist, want.album, best.playlist_id, exc)
        state.note_tried(want.id, "ytmusic", best.playlist_id)
        tried.add(("ytmusic", best.playlist_id))
        return None

    grab_dir = _ytmusic_grab_dir(best.playlist_id, res.dir_path)
    if not state.set_grab_dir(want.id, "ytmusic", claimed_dir, grab_dir):
        log.info("%s — %s changed during the download — not tracking it", want.artist, want.album)
        return "changed"
    state.record_grab(want.id, "ytmusic", grab_dir)
    state.log_event(
        "ytmusic",
        want.artist,
        want.album,
        f"downloaded {res.track_count} track(s) [{res.format_note}] (pl={best.playlist_id}) -> {os.path.basename(res.dir_path)}",
    )
    log.info(
        "GRABBED %s — %s via ytmusic (%d tracks, %s) -> %s",
        want.artist,
        want.album,
        res.track_count,
        res.format_note,
        res.dir_path,
    )
    return "grabbed"


def ytmusic_grab_wants(
    cfg: HuntarrConfig,
    want_ids: list[int],
    *,
    playlist_id: str | None = None,
    dry_run: bool = False,
) -> int:
    """On-demand YouTube Music grab for one or more wants (called via CLI / Jobs).

    Each want is claimed before its download, so the hunter leaves it alone meanwhile,
    and handed back to its earlier status if the download fails (DATA-8). A want already
    grabbed is refused: Retry releases its grab first."""
    from huntarr import ytmusic

    if not cfg.ytmusic_configured:
        log.error("HUNTARR_YTMUSIC_DROP_DIR is not configured or not mounted")
        return 1
    if not ytmusic.ytdlp_available():
        log.error("yt-dlp is not available in this container")
        return 1

    grabbed = 0
    failed = 0
    with HuntarrState(cfg.state_db) as state:
        for wid in want_ids:
            want = state.get_want(wid)
            if not want:
                log.warning("want #%d not found — skipping", wid)
                failed += 1
                continue
            if want.bound_kind == "upgrade":
                log.warning("want #%d (%s — %s) is a lossless upgrade — YouTube Music skipped", wid, want.artist, want.album)
                failed += 1
                continue
            if want.status == "grabbed":
                log.warning(
                    "want #%d (%s — %s) is already grabbed from %s — Retry it to release the grab first",
                    wid,
                    want.artist,
                    want.album,
                    want.grabbed_username,
                )
                failed += 1
                continue
            cand = None
            if playlist_id and len(want_ids) == 1:
                cand = ytmusic.YtAlbumCandidate(
                    browse_id="",
                    playlist_id=playlist_id,
                    title=want.album,
                    artist=want.artist,
                    year=want.year,
                    track_count=want.track_count or 0,
                    kind="album",
                    url=f"https://music.youtube.com/playlist?list={playlist_id}",
                    score=100.0,
                )
            else:
                try:
                    cands = ytmusic.search_albums(
                        cfg,
                        want.artist,
                        want.album,
                        year=want.year,
                        expected_tracks=want.track_count or None,
                        limit=3,
                    )
                except ytmusic.YtMusicError as exc:
                    log.error("ytmusic search failed for #%d (%s — %s): %s", wid, want.artist, want.album, exc)
                    failed += 1
                    continue
                if not cands:
                    log.warning("no official YouTube Music match for #%d (%s — %s)", wid, want.artist, want.album)
                    failed += 1
                    continue
                cand = cands[0]

            log.info(
                "Grabbing #%d: %s — %s via YouTube Music (%s, %d tracks, score=%.1f)",
                wid,
                want.artist,
                want.album,
                cand.playlist_id,
                cand.track_count,
                cand.score,
            )
            claimed_dir = cand.playlist_id
            if not dry_run and not state.claim_grab(
                wid, "ytmusic", claimed_dir, from_statuses=(want.status,)
            ):
                log.warning("want #%d (%s — %s) changed meanwhile — not downloading", wid, want.artist, want.album)
                failed += 1
                continue
            held = (
                nullcontext()
                if dry_run
                else state.claim_held(wid, "ytmusic", claimed_dir, to_status=want.status)
            )
            try:
                with held:
                    res = ytmusic.download_album(
                        cfg,
                        cand,
                        artist_override=want.artist,
                        album_override=want.album,
                        dry_run=dry_run,
                    )
            except ytmusic.YtMusicError as exc:
                log.error("download failed for #%d (%s — %s): %s", wid, want.artist, want.album, exc)
                failed += 1
                continue

            if not dry_run:
                grab_dir = _ytmusic_grab_dir(cand.playlist_id, res.dir_path)
                if not state.set_grab_dir(wid, "ytmusic", claimed_dir, grab_dir):
                    log.warning("want #%d (%s — %s) changed during the download — not tracking it", wid, want.artist, want.album)
                    failed += 1
                    continue
                state.record_grab(wid, "ytmusic", grab_dir)
                state.log_event(
                    "ytmusic",
                    want.artist,
                    want.album,
                    f"manual grab: {res.track_count} track(s) [{res.format_note}] (pl={cand.playlist_id}) -> {os.path.basename(res.dir_path)}",
                )
            log.info("✓ #%d landed: %d track(s) [%s] -> %s", wid, res.track_count, res.format_note, res.dir_path)
            grabbed += 1

    log.info("yt-grab done: %d grabbed, %d failed/skipped", grabbed, failed)
    return 0 if grabbed > 0 or failed == 0 else 1


def hunt(
    cfg: HuntarrConfig,
    state: HuntarrState,
    slskd: TransferClient,
    prowlarr: IndexerClient | None,
    apply: bool,
    limit: int,
    deadline: float,
) -> dict[str, int]:
    """Search slskd (and Prowlarr / YouTube Music fallbacks) until *limit* grabs or deadline."""
    from huntarr import ytmusic

    stats = {
        "searched": 0,
        "grabbed": 0,
        "would_grab": 0,
        "no_candidate": 0,
        "prowlarr": 0,
        "prowlarr_would_grab": 0,
        "ytmusic": 0,
        "ytmusic_would_grab": 0,
        "transport_error": 0,
        "enqueue_error": 0,
    }
    consecutive_transport_failures = 0
    max_transport_failures = 3

    for dead in state.peers_to_autoban(cfg.peer_ban_strikes):
        if state.ban_peer(dead, f"auto: {cfg.peer_ban_strikes} failed grabs, 0 completed"):
            state.log_event("automation", detail=f"auto-banned flaky peer {dead}")
    banned = state.banned_peers()
    reputation = state.peer_reputation()

    yt_ready = bool(cfg.ytmusic_fallback and cfg.ytmusic_configured and ytmusic.ytdlp_available())
    if cfg.ytmusic_fallback and cfg.ytmusic_configured and not yt_ready:
        log.warning("ytmusic fallback enabled but yt-dlp binary is unavailable — skipping Tier-3 searches")

    search_cap = max(limit * 3, 20)
    for want in state.eligible_for_hunt(search_cap):
        if time.time() > deadline:
            log.warning("pass deadline hit — stopping hunt early")
            break
        done_count = (
            stats["grabbed"] + stats["prowlarr"] + stats["ytmusic"]
            if apply
            else stats["would_grab"] + stats["prowlarr_would_grab"] + stats["ytmusic_would_grab"]
        )
        if done_count >= limit:
            break

        stats["searched"] += 1
        tried = state.tried_candidates(want.id)
        artist_tokens = domain.extract_match_tokens(domain.norm_artist(want.artist))
        ranked: list = []
        transport_failed = False

        for text, has_artist in search_texts_for_want(want):
            try:
                responses = slskd.search(text, cfg.search_timeout)
            except SlskdError as exc:
                if exc.status is not None and 400 <= exc.status < 500:
                    log.warning("slskd rejected query %r (%s) — trying next tier", text, exc)
                    consecutive_transport_failures = 0
                    continue
                log.error("slskd search failed for %r: %s", text, exc)
                transport_failed = True
                break

            consecutive_transport_failures = 0
            ranked = rank_candidates(
                responses,
                want.track_count,
                cfg.min_candidate_ratio,
                cfg.max_candidate_ratio,
                cfg.prefer_lossless,
                tried,
                min_bitrate=cfg.min_bitrate,
                banned=banned,
                reputation=reputation,
            )
            if not has_artist:
                if not artist_tokens:
                    ranked = []
                else:
                    ranked = [
                        c
                        for c in ranked
                        if domain.tokens_match_path(
                            artist_tokens, domain.normalize(c.dir), require_all=False
                        )
                    ]
            if want.bound_kind == "upgrade":
                ranked = [c for c in ranked if c.lossless]
            if ranked:
                best = ranked[0]
                log.info(
                    "%d candidate(s) for %s — %s via %r; best: %s:%s "
                    "(%d files, lossless=%s, ~%dkbps, slot=%s, queue=%d)",
                    len(ranked),
                    want.artist,
                    want.album,
                    text,
                    best.username,
                    domain.dir_leaf(best.dir),
                    best.audio_count,
                    best.lossless,
                    best.avg_bitrate,
                    best.has_free_slot,
                    best.queue_length,
                )
                break

        if transport_failed and not ranked:
            stats["transport_error"] += 1
            consecutive_transport_failures += 1
            log.warning(
                "slskd transport error for %s — %s: not counted as a miss",
                want.artist,
                want.album,
            )
            if consecutive_transport_failures >= max_transport_failures:
                log.error(
                    "slskd unreachable %d wants in a row — aborting hunt phase",
                    consecutive_transport_failures,
                )
                break
            continue

        # The fallbacks count every miss, drop-window misses included, so a fresh
        # release reaches them on schedule; the cap and the backoff count only the
        # misses outside a window (domain.counted_misses).
        if (
            not ranked
            and prowlarr is not None
            and want.search_misses + 1 >= cfg.prowlarr_after_misses
        ):
            pw = _prowlarr_fallback(cfg, prowlarr, state, want, apply, tried)
            if pw == "grabbed":
                stats["prowlarr"] += 1
                continue
            if pw == "would_grab":
                stats["prowlarr_would_grab"] += 1
                continue
            if pw == "changed":
                continue

        yt_used = stats["ytmusic"] if apply else stats["ytmusic_would_grab"]
        if (
            not ranked
            and yt_ready
            and want.bound_kind != "upgrade"
            and want.search_misses + 1 >= cfg.ytmusic_after_misses
            and yt_used < cfg.ytmusic_max_per_pass
        ):
            yt = _ytmusic_fallback(cfg, state, want, apply, tried)
            if yt == "grabbed":
                stats["ytmusic"] += 1
                continue
            if yt == "would_grab":
                stats["ytmusic_would_grab"] += 1
                continue
            if yt == "changed":
                continue

        if not ranked:
            state.bump_backoff(
                want.id,
                _backoff(cfg, domain.counted_misses(want.search_misses, want.window_misses) + 1),
                count_attempt=apply,
            )
            stats["no_candidate"] += 1
            log.info(
                "no candidate for %s — %s (miss %d, backing off)",
                want.artist,
                want.album,
                want.search_misses + 1,
            )
            continue

        if not apply:
            best = ranked[0]
            log.info(
                "[dry-run] would grab %s — %s from %s (%d files)",
                want.artist,
                want.album,
                best.username,
                best.audio_count,
            )
            state.bump_backoff(want.id, max(cfg.interval * 2, 3600), count_attempt=False)
            stats["would_grab"] += 1
            continue

        for cand in ranked[:3]:
            if not state.claim_hunted(want.id, cand.username, cand.dir):
                log.info("%s — %s changed during the search — not grabbing", want.artist, want.album)
                break
            try:
                with state.claim_held(want.id, cand.username, cand.dir):
                    slskd.enqueue(cand.username, list(cand.files))
            except (SlskdError, KeyError) as exc:
                log.warning(
                    "enqueue failed %s/%s: %s — trying next candidate",
                    cand.username,
                    cand.dir,
                    exc,
                )
                state.note_tried(want.id, cand.username, cand.dir)
                tried.add((cand.username, cand.dir))
                continue
            state.record_grab(want.id, cand.username, cand.dir)
            state.record_peer_grab(cand.username)
            stats["grabbed"] += 1
            log.info(
                "GRABBED %s — %s from %s (%d files, ~%dkbps, leaf=%s)",
                want.artist,
                want.album,
                cand.username,
                cand.audio_count,
                cand.avg_bitrate,
                domain.dir_leaf(cand.dir),
            )
            break
        else:
            state.bump_backoff(
                want.id,
                _backoff(cfg, want.attempts + 1),
                count_attempt=False,
            )
            stats["enqueue_error"] += 1

    return stats


__all__ = [
    "_prowlarr_fallback",
    "_ytmusic_fallback",
    "_ytmusic_grab_dir",
    "hunt",
    "search_texts_for_want",
    "ytmusic_grab_wants",
]
