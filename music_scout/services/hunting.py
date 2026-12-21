"""Three-tier acquisition hunting: Soulseek (slskd) -> Prowlarr -> YouTube Music.

Layer 4 — searches candidates, ranks them, and enqueues/downloads matches.
"""
from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from music_scout.clients import slskd_client
from music_scout.clients.prowlarr import ProwlarrError
from music_scout.clients.prowlarr import rank as rank_releases
from music_scout.clients.slskd_client import (
    Candidate,
    SlskdError,
    lossless_folder,
    rank_candidates,
)
from music_scout.core import domain, matching
from music_scout.core.config import MusicScoutConfig
from music_scout.core.ports import IndexerClient, TransferClient
from music_scout.core.refusal import Refusal, Refused
from music_scout.data.state import MusicScoutState, Want

if TYPE_CHECKING:
    from music_scout.clients.ytmusic.search import YtAlbumCandidate

log = logging.getLogger("music_scout.pipeline")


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


@dataclass(frozen=True)
class CandidateSearch:
    """Outcome of one want's slskd search: the ranked candidates of the first
    tier that produced any, the last query sent, the transport error that
    stopped the search, if any, and the last query slskd rejected (4xx) when
    slskd answered no query at all."""

    candidates: list[Candidate]
    query: str
    transport_error: SlskdError | None = None
    rejected: SlskdError | None = None


def find_candidates(
    cfg: MusicScoutConfig,
    slskd: TransferClient,
    want: Want,
    *,
    tried: set[tuple[str, str]],
    banned: set[str],
    reputation: dict[str, float],
    timeout: int,
    text: str | None = None,
) -> CandidateSearch:
    """Search slskd for *want*, tightest tier first (or only the custom *text*).

    A tier query without the artist keeps only folders by the wanted artist;
    the operator's custom *text* is trusted as is, so an alias finds the
    folder. A want only a lossless copy satisfies keeps only lossless
    folders. A 4xx rejects just that query; a transport error stops the
    search.
    """
    # Custom text counts as naming the artist: the operator chose it.
    tiers = [(text, True)] if text else search_texts_for_want(want)
    ranked: list[Candidate] = []
    query = ""
    rejected: SlskdError | None = None
    answered = False
    for query, has_artist in tiers:
        try:
            responses = slskd.search(query, timeout)
            answered = True
        except SlskdError as exc:
            if exc.status is not None and 400 <= exc.status < 500:
                log.warning("slskd rejected query %r (%s) — trying next tier", query, exc)
                rejected = exc
                continue
            log.error("slskd search failed for %r: %s", query, exc)
            return CandidateSearch([], query, exc, rejected)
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
            lossless_only=want.lossless_only,
        )
        if not has_artist:
            ranked = [c for c in ranked if matching.artist_matches(want.artist, c.dir)]
        if ranked:
            break
    return CandidateSearch(ranked, query, rejected=None if answered else rejected)


@dataclass(frozen=True)
class HuntHistory:
    """What a search for one want weighs, read from the state: the want, the
    candidates tried for it, the banned peers and each peer's reputation."""

    want: Want
    tried: set[tuple[str, str]]
    banned: set[str]
    reputation: dict[str, float]


def hunt_history(state: MusicScoutState, want_id: int) -> HuntHistory | None:
    """``want_id``'s ``HuntHistory``; None for an unknown want."""
    want = state.wants.get_want(want_id)
    if want is None:
        return None
    return HuntHistory(
        want, state.grabs.tried_candidates(want_id), state.peers.banned_peers(), state.peers.peer_reputation()
    )


def search_on_demand(
    cfg: MusicScoutConfig, history: HuntHistory, text: str | None = None
) -> CandidateSearch:
    """Search slskd for a want's candidates as the hunter would (``find_candidates``),
    for the user to pick from, on a shorter timeout. It takes the history already
    read, so no state is held open across the search."""
    with slskd_client.SlskdClient(cfg.slskd_url, cfg.slskd_api_key, cfg=cfg) as slskd:
        return find_candidates(
            cfg,
            slskd,
            history.want,
            tried=history.tried,
            banned=history.banned,
            reputation=history.reputation,
            timeout=min(cfg.search_timeout, 30),
            text=text,
        )


def grab_on_demand(
    cfg: MusicScoutConfig,
    state: MusicScoutState,
    want_id: int,
    username: str,
    dir_: str,
    files: list[dict],
) -> None:
    """The user's grab of ``files`` from ``username``/``dir_`` for a want in any status
    but grabbed: claimed from the status it is in, sent, and recorded. A grab of a
    dropped, exhausted or finished want re-requests it (``claim_held``). Raises
    ``Refused`` without sending, and ``SlskdError`` when the send fails, the
    claim handed back."""
    want = state.wants.get_want(want_id)
    if want is None:
        raise Refused(Refusal.NOT_FOUND, "unknown want")
    if want.lossless_only and not lossless_folder(files):
        raise Refused(Refusal.INVALID, "a lossless upgrade takes only a lossless copy")
    if want.status == "grabbed":  # Retry releases the claim first
        raise Refused(Refusal.CONFLICT,
                      f"already grabbed from {want.grabbed_username} — Retry to release it first")
    if not state.grabs.claim_grab(want_id, username, dir_, from_statuses=(want.status,)):
        raise Refused(Refusal.CONFLICT, "want changed meanwhile — reload and try again")
    with (
        state.grabs.claim_held(want_id, username, dir_, to_status=want.status),
        slskd_client.SlskdClient(cfg.slskd_url, cfg.slskd_api_key, cfg=cfg) as slskd,
    ):
        slskd.enqueue(username, files)
    state.grabs.record_grab(want_id, username, dir_)
    state.peers.record_peer_grab(username)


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


def _record_would_grab(cfg: MusicScoutConfig, state: MusicScoutState, want: Want) -> None:
    """Apply shared dry-run backoff without counting an attempt."""
    state.hunt_queue.bump_backoff(want, max(cfg.interval * 2, 3600), count_attempt=False)


def _claim_and_grab(
    state: MusicScoutState,
    want: Want,
    candidates: Sequence[Any],
    *,
    key_fn: Callable[[Any], tuple[str, str]],
    send_fn: Callable[[Any], None],
    error_types: tuple[type[BaseException], ...],
    on_error: Callable[[Any, BaseException], None],
    on_grabbed: Callable[[Any], None],
    tried: set[tuple[str, str]],
    changed_msg: str,
) -> str:
    """Shared claim -> send -> note_tried/record_grab transaction for Tier 1 & Tier 2."""
    for cand in candidates:
        user, dir_ = key_fn(cand)
        if not state.grabs.claim_hunted(want.id, user, dir_):
            log.info("%s — %s %s", want.artist, want.album, changed_msg)
            return "changed"
        try:
            with state.grabs.claim_held(want.id, user, dir_):
                send_fn(cand)
        except error_types as exc:
            on_error(cand, exc)
            state.grabs.note_tried(want.id, user, dir_)
            tried.add((user, dir_))
            continue
        state.grabs.record_grab(want.id, user, dir_)
        on_grabbed(cand)
        return "grabbed"
    return "failed"


def _track_ytmusic_grab(
    state: MusicScoutState,
    want: Want,
    claimed_dir: str,
    playlist_id: str,
    res: Any,
    *,
    event_detail: str,
) -> bool:
    """Move a held YouTube Music claim onto its landed folder and record the grab."""
    grab_dir = _ytmusic_grab_dir(playlist_id, res.dir_path)
    if not state.grabs.set_grab_dir(want.id, "ytmusic", claimed_dir, grab_dir):
        return False
    state.grabs.record_grab(want.id, "ytmusic", grab_dir)
    state.events.log_event("ytmusic", want.artist, want.album, event_detail)
    return True


def _prowlarr_fallback(
    cfg: MusicScoutConfig,
    prowlarr: IndexerClient,
    state: MusicScoutState,
    want: Want,
    apply: bool,
    tried: set[tuple[str, str]],
) -> str | None:
    """Ask Prowlarr indexers after repeated Soulseek misses.

    Returns ``"grabbed"``, ``"would_grab"``, ``"changed"`` (the want changed during the
    search, so nothing was sent), or ``None``.
    """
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
            lossless_only=want.lossless_only,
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
            _record_would_grab(cfg, state, want)
            return "would_grab"
        outcome = _claim_and_grab(
            state,
            want,
            ranked[:2],
            key_fn=lambda rel: rel.key,
            send_fn=prowlarr.grab,
            error_types=(ProwlarrError,),
            on_error=lambda rel, exc: log.warning(
                "prowlarr grab failed on %s: %s — trying next", rel.indexer, exc
            ),
            on_grabbed=lambda rel: log.info(
                "GRABBED %s — %s via prowlarr/%s (%s, %d MB, lossless=%s): %s",
                want.artist,
                want.album,
                rel.indexer,
                rel.protocol,
                rel.size >> 20,
                rel.lossless,
                rel.title[:70],
            ),
            tried=tried,
            changed_msg="changed during the search — not grabbing",
        )
        if outcome in ("grabbed", "changed"):
            return outcome
    return None


def _ytmusic_fallback(
    cfg: MusicScoutConfig,
    state: MusicScoutState,
    want: Want,
    apply: bool,
    tried: set[tuple[str, str]],
    *,
    deadline: float,
) -> str | None:
    """Last-resort official YouTube Music album/single fallback after repeated misses.

    Never fires for lossless upgrade wants. The download is capped by the pass
    *deadline*.
    Returns ``"grabbed"``, ``"would_grab"``, ``"changed"`` (the want changed during the
    search or the download, so the download is not tracked), ``"unavailable"`` (no
    download can work this pass: skip the tier from now on), ``"deferred"`` (the
    download was put off, so the want is still untried here), or ``None``.
    """
    if want.lossless_only:
        return None
    from music_scout.clients.ytmusic import download as ytmusic_download
    from music_scout.clients.ytmusic import search as ytmusic_search
    from music_scout.clients.ytmusic.errors import (
        YtMusicDeferred,
        YtMusicError,
        YtMusicUnavailable,
    )

    try:
        cands = ytmusic_search.search_albums(
            cfg,
            want.artist,
            want.album,
            year=want.year,
            expected_tracks=want.track_count or None,
            limit=3,
        )
    except YtMusicError as exc:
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
        _record_would_grab(cfg, state, want)
        return "would_grab"

    # Claimed under the playlist id; the landed folder is known only after the download.
    claimed_dir = best.playlist_id
    if not state.grabs.claim_hunted(want.id, "ytmusic", claimed_dir):
        log.info("%s — %s changed during the search — not downloading", want.artist, want.album)
        return "changed"
    # claim_held hands the claim back on any exception, a deferral included, so a
    # deferred or unavailable download leaves the want wanted and untried.
    try:
        with state.grabs.claim_held(want.id, "ytmusic", claimed_dir):
            res = ytmusic_download.download_album(
                cfg,
                best,
                artist_override=want.artist,
                album_override=want.album,
                deadline=deadline,
            )
    except YtMusicUnavailable as exc:
        log.warning("ytmusic downloads unavailable, skipping YouTube Music for the rest of this pass: %s", exc)
        return "unavailable"
    except YtMusicDeferred as exc:
        log.info("ytmusic download deferred for %s — %s (%s): %s", want.artist, want.album, best.playlist_id, exc)
        return "deferred"
    except YtMusicError as exc:
        log.warning("ytmusic download failed for %s — %s (%s): %s", want.artist, want.album, best.playlist_id, exc)
        state.grabs.note_tried(want.id, "ytmusic", best.playlist_id)
        tried.add(("ytmusic", best.playlist_id))
        return None

    detail = (
        f"downloaded {res.track_count} track(s) [{res.format_note}] "
        f"(pl={best.playlist_id}) -> {os.path.basename(res.dir_path)}"
    )
    if not _track_ytmusic_grab(state, want, claimed_dir, best.playlist_id, res, event_detail=detail):
        log.info("%s — %s changed during the download — not tracking it", want.artist, want.album)
        return "changed"
    log.info(
        "GRABBED %s — %s via ytmusic (%d tracks, %s) -> %s",
        want.artist,
        want.album,
        res.track_count,
        res.format_note,
        res.dir_path,
    )
    return "grabbed"


def _resolve_ytmusic_candidate(
    cfg: MusicScoutConfig,
    want: Want,
    wid: int,
    *,
    playlist_id: str | None,
) -> YtAlbumCandidate | None:
    from music_scout.clients.ytmusic import search as ytmusic_search
    from music_scout.clients.ytmusic.errors import YtMusicError

    if playlist_id:
        return ytmusic_search.YtAlbumCandidate(
            browse_id="",
            playlist_id=playlist_id,
            title=want.album,
            credits=(want.artist,),
            year=want.year,
            track_count=want.track_count or 0,
            kind="album",
            url=f"https://music.youtube.com/playlist?list={playlist_id}",
            score=100.0,
        )
    try:
        cands = ytmusic_search.search_albums(
            cfg,
            want.artist,
            want.album,
            year=want.year,
            expected_tracks=want.track_count or None,
            limit=3,
        )
    except YtMusicError as exc:
        log.error("ytmusic search failed for #%d (%s — %s): %s", wid, want.artist, want.album, exc)
        return None
    if not cands:
        log.warning("no official YouTube Music match for #%d (%s — %s)", wid, want.artist, want.album)
        return None
    return cands[0]


def _grab_single_want_ytmusic(
    cfg: MusicScoutConfig,
    state: MusicScoutState,
    wid: int,
    *,
    playlist_id: str | None,
    dry_run: bool,
) -> bool:
    from music_scout.clients.ytmusic import download as ytmusic_download
    from music_scout.clients.ytmusic.errors import YtMusicError

    want = state.wants.get_want(wid)
    if not want:
        log.warning("want #%d not found — skipping", wid)
        return False
    if want.lossless_only:
        log.warning("want #%d (%s — %s) is a lossless upgrade — YouTube Music skipped", wid, want.artist, want.album)
        return False
    if want.status == "grabbed":
        log.warning(
            "want #%d (%s — %s) is already grabbed from %s — Retry it to release the grab first",
            wid,
            want.artist,
            want.album,
            want.grabbed_username,
        )
        return False

    cand = _resolve_ytmusic_candidate(cfg, want, wid, playlist_id=playlist_id)
    if cand is None:
        return False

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
    if not dry_run and not state.grabs.claim_grab(
        wid, "ytmusic", claimed_dir, from_statuses=(want.status,)
    ):
        log.warning("want #%d (%s — %s) changed meanwhile — not downloading", wid, want.artist, want.album)
        return False
    held = (
        nullcontext()
        if dry_run
        else state.grabs.claim_held(wid, "ytmusic", claimed_dir, to_status=want.status)
    )
    try:
        with held:
            res = ytmusic_download.download_album(
                cfg,
                cand,
                artist_override=want.artist,
                album_override=want.album,
                dry_run=dry_run,
            )
    except YtMusicError as exc:
        log.error("download failed for #%d (%s — %s): %s", wid, want.artist, want.album, exc)
        return False

    if not dry_run:
        detail = (
            f"manual grab: {res.track_count} track(s) [{res.format_note}] "
            f"(pl={cand.playlist_id}) -> {os.path.basename(res.dir_path)}"
        )
        if not _track_ytmusic_grab(state, want, claimed_dir, cand.playlist_id, res, event_detail=detail):
            log.warning("want #%d (%s — %s) changed during the download — not tracking it", wid, want.artist, want.album)
            return False
    log.info("✓ #%d landed: %d track(s) [%s] -> %s", wid, res.track_count, res.format_note, res.dir_path)
    return True


def ytmusic_grab_wants(
    cfg: MusicScoutConfig,
    want_ids: list[int],
    *,
    playlist_id: str | None = None,
    dry_run: bool = False,
) -> int:
    """On-demand YouTube Music grab for one or more wants (called via CLI / Jobs).

    Each want is claimed before its download, so the hunter leaves it alone meanwhile,
    and handed back to its earlier status if the download fails (DATA-8). A want already
    grabbed is refused: Retry releases its grab first."""
    from music_scout.clients.ytmusic import ytdlp

    if not cfg.ytmusic_configured:
        log.error("MUSIC_SCOUT_YTMUSIC_DROP_DIR is not configured or not mounted")
        return 1
    if not ytdlp.ytdlp_available():
        log.error("yt-dlp is not available in this container")
        return 1

    grabbed = 0
    failed = 0
    single_pl = playlist_id if (playlist_id and len(want_ids) == 1) else None
    with MusicScoutState(cfg.state_db) as state:
        for wid in want_ids:
            if _grab_single_want_ytmusic(
                cfg, state, wid, playlist_id=single_pl, dry_run=dry_run
            ):
                grabbed += 1
            else:
                failed += 1

    log.info("yt-grab done: %d grabbed, %d failed/skipped", grabbed, failed)
    return 0 if grabbed > 0 or failed == 0 else 1


@dataclass
class HuntStats:
    """Counters accumulated across one hunting pass."""

    searched: int = 0
    grabbed: int = 0
    would_grab: int = 0
    no_candidate: int = 0
    prowlarr: int = 0
    prowlarr_would_grab: int = 0
    ytmusic: int = 0
    ytmusic_would_grab: int = 0
    transport_error: int = 0
    enqueue_error: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "searched": self.searched,
            "grabbed": self.grabbed,
            "would_grab": self.would_grab,
            "no_candidate": self.no_candidate,
            "prowlarr": self.prowlarr,
            "prowlarr_would_grab": self.prowlarr_would_grab,
            "ytmusic": self.ytmusic,
            "ytmusic_would_grab": self.ytmusic_would_grab,
            "transport_error": self.transport_error,
            "enqueue_error": self.enqueue_error,
        }


@dataclass
class _HuntSession:
    cfg: MusicScoutConfig
    state: MusicScoutState
    slskd: TransferClient
    prowlarr: IndexerClient | None
    apply: bool
    limit: int
    deadline: float
    banned: set[str]
    reputation: dict[str, float]
    yt_ready: bool
    stats: HuntStats
    consecutive_transport_failures: int = 0
    max_transport_failures: int = 3

    def done_count(self) -> int:
        if self.apply:
            return self.stats.grabbed + self.stats.prowlarr + self.stats.ytmusic
        return self.stats.would_grab + self.stats.prowlarr_would_grab + self.stats.ytmusic_would_grab


def _autoban_and_load_peers(cfg: MusicScoutConfig, state: MusicScoutState) -> tuple[set[str], dict[str, float]]:
    for dead in state.peers.peers_to_autoban(cfg.peer_ban_strikes):
        if state.peers.ban_peer(dead, f"auto: {cfg.peer_ban_strikes} failed grabs, 0 completed"):
            state.events.log_event("automation", detail=f"auto-banned flaky peer {dead}")
    return state.peers.banned_peers(), state.peers.peer_reputation()


def _start_hunt_session(
    cfg: MusicScoutConfig,
    state: MusicScoutState,
    slskd: TransferClient,
    prowlarr: IndexerClient | None,
    apply: bool,
    limit: int,
    deadline: float,
) -> _HuntSession:
    from music_scout.clients.ytmusic import ytdlp

    banned, reputation = _autoban_and_load_peers(cfg, state)
    yt_ready = bool(cfg.ytmusic_fallback and cfg.ytmusic_configured and ytdlp.ytdlp_available())
    if cfg.ytmusic_fallback and cfg.ytmusic_configured and not yt_ready:
        log.warning("ytmusic fallback enabled but yt-dlp binary is unavailable — skipping Tier-3 searches")
    return _HuntSession(
        cfg=cfg,
        state=state,
        slskd=slskd,
        prowlarr=prowlarr,
        apply=apply,
        limit=limit,
        deadline=deadline,
        banned=banned,
        reputation=reputation,
        yt_ready=yt_ready,
        stats=HuntStats(),
    )


def _search_slskd_for_want(
    sess: _HuntSession, want: Want, tried: set[tuple[str, str]]
) -> tuple[list[Candidate] | None, bool]:
    """Run Tier-1 slskd search; return ``(ranked_or_none_on_error, keep_going)``."""
    search = find_candidates(
        sess.cfg,
        sess.slskd,
        want,
        tried=tried,
        banned=sess.banned,
        reputation=sess.reputation,
        timeout=sess.cfg.search_timeout,
    )
    ranked = search.candidates
    if ranked:
        best = ranked[0]
        log.info(
            "%d candidate(s) for %s — %s via %r; best: %s:%s "
            "(%d files, lossless=%s, ~%dkbps, slot=%s, queue=%d)",
            len(ranked),
            want.artist,
            want.album,
            search.query,
            best.username,
            domain.dir_leaf(best.dir),
            best.audio_count,
            best.lossless,
            best.avg_bitrate,
            best.has_free_slot,
            best.queue_length,
        )
    if search.transport_error is not None:
        sess.stats.transport_error += 1
        sess.consecutive_transport_failures += 1
        log.warning(
            "slskd transport error for %s — %s: not counted as a miss",
            want.artist,
            want.album,
        )
        if sess.consecutive_transport_failures >= sess.max_transport_failures:
            log.error(
                "slskd unreachable %d wants in a row — aborting hunt phase",
                sess.consecutive_transport_failures,
            )
            return None, False
        return None, True
    sess.consecutive_transport_failures = 0
    return ranked, True


def _run_fallbacks(
    sess: _HuntSession, want: Want, tried: set[tuple[str, str]]
) -> tuple[bool, bool]:
    """Execute Tier-2 (Prowlarr) and Tier-3 (YouTube Music) fallbacks.

    Returns ``(handled, yt_untried)``.
    """
    # The fallbacks count every miss, drop-window misses included, so a fresh
    # release reaches them on schedule; the cap and the backoff count only the
    # misses outside a window (domain.counted_misses).
    if sess.prowlarr is not None and want.search_misses + 1 >= sess.cfg.prowlarr_after_misses:
        pw = _prowlarr_fallback(sess.cfg, sess.prowlarr, sess.state, want, sess.apply, tried)
        if pw == "grabbed":
            sess.stats.prowlarr += 1
            return True, False
        if pw == "would_grab":
            sess.stats.prowlarr_would_grab += 1
            return True, False
        if pw == "changed":
            return True, False

    # A want due for YouTube Music that it could not try this pass (the
    # per-pass cap is spent, or the download was deferred) is still
    # untried, so this pass's empty search doesn't count toward exhausting it.
    yt_untried = False
    yt_used = sess.stats.ytmusic if sess.apply else sess.stats.ytmusic_would_grab
    if (
        sess.yt_ready
        and not want.lossless_only
        and want.search_misses + 1 >= sess.cfg.ytmusic_after_misses
    ):
        yt = (
            _ytmusic_fallback(sess.cfg, sess.state, want, sess.apply, tried, deadline=sess.deadline)
            if yt_used < sess.cfg.ytmusic_max_per_pass
            else "deferred"
        )
        yt_untried = yt == "deferred"
        if yt == "unavailable":
            sess.yt_ready = False
        if yt == "grabbed":
            sess.stats.ytmusic += 1
            return True, yt_untried
        if yt == "would_grab":
            sess.stats.ytmusic_would_grab += 1
            return True, yt_untried
        if yt == "changed":
            return True, yt_untried
    return False, yt_untried


def _record_miss(sess: _HuntSession, want: Want, yt_untried: bool) -> None:
    sess.state.hunt_queue.bump_backoff(
        want,
        domain.backoff_delay(
            sess.cfg.backoff_seconds,
            domain.counted_misses(want.search_misses, want.window_misses) + 1,
        ),
        count_attempt=sess.apply and not yt_untried,
    )
    sess.stats.no_candidate += 1
    log.info(
        "no candidate for %s — %s (miss %d, backing off)",
        want.artist,
        want.album,
        want.search_misses + 1,
    )


def _enqueue_slskd_candidates(
    sess: _HuntSession, want: Want, ranked: list[Candidate], tried: set[tuple[str, str]]
) -> None:
    if not sess.apply:
        best = ranked[0]
        log.info(
            "[dry-run] would grab %s — %s from %s (%d files)",
            want.artist,
            want.album,
            best.username,
            best.audio_count,
        )
        _record_would_grab(sess.cfg, sess.state, want)
        sess.stats.would_grab += 1
        return

    def _on_grab(cand: Candidate) -> None:
        sess.state.peers.record_peer_grab(cand.username)
        sess.stats.grabbed += 1
        log.info(
            "GRABBED %s — %s from %s (%d files, ~%dkbps, leaf=%s)",
            want.artist,
            want.album,
            cand.username,
            cand.audio_count,
            cand.avg_bitrate,
            domain.dir_leaf(cand.dir),
        )

    outcome = _claim_and_grab(
        sess.state,
        want,
        ranked[:3],
        key_fn=lambda cand: (cand.username, cand.dir),
        send_fn=lambda cand: sess.slskd.enqueue(cand.username, list(cand.files)),
        error_types=(SlskdError, KeyError),
        on_error=lambda cand, exc: log.warning(
            "enqueue failed %s/%s: %s — trying next candidate", cand.username, cand.dir, exc
        ),
        on_grabbed=_on_grab,
        tried=tried,
        changed_msg="changed during the search — not grabbing",
    )
    if outcome == "failed":
        sess.state.hunt_queue.bump_backoff(
            want,
            domain.backoff_delay(sess.cfg.backoff_seconds, want.attempts + 1),
            count_attempt=False,
        )
        sess.stats.enqueue_error += 1


def hunt(
    cfg: MusicScoutConfig,
    state: MusicScoutState,
    slskd: TransferClient,
    prowlarr: IndexerClient | None,
    apply: bool,
    limit: int,
    deadline: float,
) -> dict[str, int]:
    """Search slskd (and Prowlarr / YouTube Music fallbacks) until *limit* grabs or deadline."""
    sess = _start_hunt_session(cfg, state, slskd, prowlarr, apply, limit, deadline)
    search_cap = max(limit * 3, 20)
    for want in state.hunt_queue.eligible_for_hunt(search_cap):
        if time.time() > deadline:
            log.warning("pass deadline hit — stopping hunt early")
            break
        if sess.done_count() >= limit:
            break
        sess.stats.searched += 1
        tried = state.grabs.tried_candidates(want.id)
        ranked, keep_going = _search_slskd_for_want(sess, want, tried)
        if not keep_going:
            break
        if ranked is None:
            continue
        if not ranked:
            handled, yt_untried = _run_fallbacks(sess, want, tried)
            if not handled:
                _record_miss(sess, want, yt_untried)
            continue
        _enqueue_slskd_candidates(sess, want, ranked, tried)

    return sess.stats.to_dict()


__all__ = [
    "HuntHistory",
    "HuntStats",
    "grab_on_demand",
    "hunt",
    "hunt_history",
    "search_on_demand",
    "search_texts_for_want",
    "ytmusic_grab_wants",
]
