"""Three-tier acquisition hunting: Soulseek (slskd) -> Prowlarr -> YouTube Music.

Layer 4 — searches candidates, ranks them, and enqueues/downloads matches.
"""
from __future__ import annotations

import logging
import os
import time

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

    Returns ``"grabbed"``, ``"would_grab"``, or ``None``.
    """
    lossless_only = want.source == "upgrade"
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
            try:
                prowlarr.grab(rel)
            except ProwlarrError as exc:
                log.warning("prowlarr grab failed on %s: %s — trying next", rel.indexer, exc)
                state.note_tried(want.id, *rel.key)
                tried.add(rel.key)
                continue
            state.mark_grabbed(want.id, *rel.key)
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

    Never fires for lossless upgrade wants (`source == "upgrade"`).
    Returns ``"grabbed"``, ``"would_grab"``, or ``None``.
    """
    if want.source == "upgrade":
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

    try:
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
    state.mark_grabbed(want.id, "ytmusic", grab_dir)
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
    """On-demand YouTube Music grab for one or more wants (called via CLI / Jobs)."""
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
            if want.source == "upgrade":
                log.warning("want #%d (%s — %s) is a lossless upgrade — YouTube Music skipped", wid, want.artist, want.album)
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
            try:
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
                state.mark_grabbed(wid, "ytmusic", grab_dir)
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


def _slskd_try(
    cfg: HuntarrConfig,
    state: HuntarrState,
    slskd: TransferClient,
    want: Want,
    apply: bool,
    tried: set[tuple[str, str]],
    banned: set[str],
    reputation: dict[str, float],
    artist_tokens: list[str],
) -> str | None:
    """Search Soulseek via slskd and enqueue (or dry-run) the best candidate.

    Returns ``"grabbed"``, ``"would_grab"``, ``"enqueue_error"``,
    ``"transport_error"``, or ``None`` (no candidate found).
    """
    ranked: list = []
    transport_failed = False

    for text, has_artist in search_texts_for_want(want):
        try:
            responses = slskd.search(text, cfg.search_timeout)
        except SlskdError as exc:
            if exc.status is not None and 400 <= exc.status < 500:
                log.warning("slskd rejected query %r (%s) — trying next tier", text, exc)
                continue
            log.error("slskd search failed for %r: %s", text, exc)
            transport_failed = True
            break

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
        if want.source == "upgrade":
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
        log.warning(
            "slskd transport error for %s — %s: not counted as a miss",
            want.artist,
            want.album,
        )
        return "transport_error"

    if not ranked:
        return None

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
        return "would_grab"

    for cand in ranked[:3]:
        try:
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
        state.mark_grabbed(want.id, cand.username, cand.dir)
        state.record_peer_grab(cand.username)
        log.info(
            "GRABBED %s — %s from %s (%d files, ~%dkbps, leaf=%s)",
            want.artist,
            want.album,
            cand.username,
            cand.audio_count,
            cand.avg_bitrate,
            domain.dir_leaf(cand.dir),
        )
        return "grabbed"

    state.bump_backoff(
        want.id,
        _backoff(cfg, want.attempts + 1),
        count_attempt=False,
    )
    return "enqueue_error"


def hunt(
    cfg: HuntarrConfig,
    state: HuntarrState,
    slskd: TransferClient,
    prowlarr: IndexerClient | None,
    apply: bool,
    limit: int,
    deadline: float,
) -> dict[str, int]:
    """Search configured providers in ``cfg.provider_priority`` order until *limit* grabs or deadline."""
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

    priority = tuple(
        getattr(cfg, "provider_priority", ("slskd", "prowlarr", "ytmusic"))
        or ("slskd", "prowlarr", "ytmusic")
    )
    slskd_pos = priority.index("slskd") if "slskd" in priority else len(priority)
    prowlarr_before_slskd = "prowlarr" in priority and priority.index("prowlarr") < slskd_pos
    ytmusic_before_slskd = "ytmusic" in priority and priority.index("ytmusic") < slskd_pos

    search_cap = max(limit * 3, 20)
    batch = list(state.eligible_for_hunt(search_cap))
    # Give already-missed YouTube-eligible wants dedicated slots so they don't
    # starve behind thousands of fresh 0-miss wants.
    if yt_ready and not ytmusic_before_slskd and cfg.ytmusic_max_per_pass > 0:
        yt_batch = state.eligible_for_ytmusic(cfg.ytmusic_after_misses, cfg.ytmusic_max_per_pass)
        if yt_batch:
            seen_ids = {w.id for w in yt_batch}
            batch = list(yt_batch) + [w for w in batch if w.id not in seen_ids]

    slskd_dead = False
    for want in batch:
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

        # Lossless-upgrade guardrail: upgrade wants ALWAYS skip YouTube Music
        # and use the remaining lossless-capable providers in relative order.
        providers = (
            tuple(p for p in priority if p != "ytmusic")
            if want.source == "upgrade"
            else priority
        )
        yt_used_now = stats["ytmusic"] if apply else stats["ytmusic_would_grab"]
        stale_slskd = bool(
            (want.updated_ts and (time.time() - want.updated_ts) >= 14 * 86400)
            or (
                want.search_misses > cfg.ytmusic_after_misses
                and (want.search_misses - cfg.ytmusic_after_misses) % 4 == 0
            )
        )
        yt_eligible_now = (
            yt_ready
            and want.source != "upgrade"
            and "ytmusic" in providers
            and (ytmusic_before_slskd or want.search_misses >= cfg.ytmusic_after_misses)
        )
        # If this want is waiting on YouTube Music (already missed Soulseek and
        # not due for a periodic FLAC re-check) and this pass's YouTube quota is
        # already full, skip it cleanly without burning a Soulseek search or
        # incrementing search_misses toward exhaustion.
        if (
            yt_eligible_now
            and not ytmusic_before_slskd
            and not stale_slskd
            and yt_used_now >= cfg.ytmusic_max_per_pass
        ):
            continue

        stats["searched"] += 1
        tried = state.tried_candidates(want.id)
        artist_tokens = domain.extract_match_tokens(domain.norm_artist(want.artist))

        # Recent Soulseek misses skip re-searching Soulseek altogether and go
        # straight to YouTube Music (plus Prowlarr if enabled); stale/periodic
        # wants get 1 fresh Soulseek FLAC shot first with immediate YT fallback.
        if (
            yt_eligible_now
            and not ytmusic_before_slskd
            and not stale_slskd
            and yt_used_now < cfg.ytmusic_max_per_pass
        ):
            providers = ("ytmusic",) + tuple(p for p in providers if p not in ("ytmusic", "slskd"))

        handled = False
        non_miss_error = False
        searched_primary = False
        yt_skipped_by_cap = False
        for provider in providers:
            if provider == "slskd":
                if slskd is None or slskd_dead:
                    continue
                outcome = _slskd_try(
                    cfg, state, slskd, want, apply, tried, banned, reputation, artist_tokens
                )
                if outcome == "transport_error":
                    stats["transport_error"] += 1
                    non_miss_error = True
                    consecutive_transport_failures += 1
                    if consecutive_transport_failures >= max_transport_failures:
                        log.error(
                            "slskd unreachable %d wants in a row — disabling slskd for rest of pass",
                            consecutive_transport_failures,
                        )
                        slskd_dead = True
                    continue
                consecutive_transport_failures = 0
                searched_primary = True
                if outcome == "grabbed":
                    stats["grabbed"] += 1
                    handled = True
                    break
                if outcome == "would_grab":
                    stats["would_grab"] += 1
                    handled = True
                    break
                if outcome == "enqueue_error":
                    stats["enqueue_error"] += 1
                    non_miss_error = True
                    continue
            elif provider == "prowlarr":
                if prowlarr is None:
                    continue
                if not prowlarr_before_slskd and want.search_misses + 1 < cfg.prowlarr_after_misses:
                    continue
                searched_primary = True
                pw = _prowlarr_fallback(cfg, prowlarr, state, want, apply, tried)
                if pw == "grabbed":
                    stats["prowlarr"] += 1
                    handled = True
                    break
                if pw == "would_grab":
                    stats["prowlarr_would_grab"] += 1
                    handled = True
                    break
            elif provider == "ytmusic":
                if not yt_ready or want.source == "upgrade":
                    continue
                if not ytmusic_before_slskd and want.search_misses + 1 < cfg.ytmusic_after_misses:
                    continue
                yt_used = stats["ytmusic"] if apply else stats["ytmusic_would_grab"]
                if yt_used >= cfg.ytmusic_max_per_pass:
                    yt_skipped_by_cap = True
                    continue
                yt = _ytmusic_fallback(cfg, state, want, apply, tried)
                if yt == "grabbed":
                    stats["ytmusic"] += 1
                    handled = True
                    break
                if yt == "would_grab":
                    stats["ytmusic_would_grab"] += 1
                    handled = True
                    break

        if slskd_dead and prowlarr is None and not yt_ready:
            break
        if handled or non_miss_error:
            continue

        # Never increment search_misses into exhaustion when YouTube Music was
        # eligible for this want but skipped solely due to per-pass rate quota
        # (still record a real primary miss while search_misses + 1 < search_miss_cap).
        if yt_skipped_by_cap:
            can_count = apply and searched_primary and (want.search_misses + 1 < cfg.search_miss_cap)
            state.bump_backoff(want.id, cfg.interval, count_attempt=can_count)
            continue

        state.bump_backoff(
            want.id,
            _backoff(cfg, want.search_misses + 1),
            count_attempt=apply,
        )
        stats["no_candidate"] += 1
        log.info(
            "no candidate for %s — %s (miss %d, backing off)",
            want.artist,
            want.album,
            want.search_misses + 1,
        )

    return stats


__all__ = [
    "_prowlarr_fallback",
    "_ytmusic_fallback",
    "_ytmusic_grab_dir",
    "hunt",
    "search_texts_for_want",
    "ytmusic_grab_wants",
]
