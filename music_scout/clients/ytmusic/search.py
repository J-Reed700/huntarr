"""YouTube Music catalogue search: official Albums & Singles, strictly matched.

Layer 3 — imports Layer 0-1 only (config, domain, http_client, matching).

Searches YouTube Music official Albums & Singles (never arbitrary YouTube
videos) and verifies normalized artist + album + track-count fit. Never
satisfies lossless upgrade wants (callers enforce `Want.lossless_only`).
"""
from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass
from typing import Any

from music_scout.clients.ytmusic.errors import YtMusicError
from music_scout.core import domain, matching
from music_scout.core.config import MusicScoutConfig
from music_scout.infra import http_client

log = logging.getLogger("music_scout.ytmusic")

_JUNK_WORDS = frozenset({
    "karaoke",
    "nightcore",
    "slowed",
    "reverb",
    "8d",
    "tribute",
    "lullaby",
    "ringtone",
    "backing",
})

# Artist points of an album match: the wanted artist alone, or among the
# credited artists of a collaboration (``matching.credit_match``).
_CREDIT_SCORES = {"same": 40.0, "collab": 32.0}


@dataclass(frozen=True)
class YtAlbumCandidate:
    browse_id: str
    playlist_id: str
    title: str
    credits: tuple[str, ...]  # one entry per credited artist, as YouTube Music lists them
    year: int | None
    track_count: int
    kind: str  # "album" | "single" | "ep"
    url: str
    score: float
    thumbnail: str = ""
    tracks: tuple[str, ...] = ()

    @property
    def artist(self) -> str:
        """The credits as one display name ("Tony Bennett, Lady Gaga")."""
        return ", ".join(self.credits)

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "artist": self.artist}


def _make_ytm_client(cfg: MusicScoutConfig):
    try:
        from ytmusicapi import YTMusic
    except ImportError as exc:
        raise YtMusicError("ytmusicapi is not installed in this image") from exc
    sess = http_client.build_requests_session(
        timeout=20.0,
        proxy=cfg.ytmusic_proxy or None,
    )
    return YTMusic(requests_session=sess)


def _raw_words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def _has_unwanted_junk(want_album: str, cand_title: str) -> bool:
    extra_junk = (_raw_words(cand_title) & _JUNK_WORDS) - _raw_words(want_album)
    return bool(extra_junk)


def score_album_match(
    want_artist: str,
    want_album: str,
    cand_credits: tuple[str, ...],
    cand_title: str,
    *,
    want_year: int | None = None,
    cand_year: int | None = None,
    expected_tracks: int | None = None,
    cand_tracks: int | None = None,
) -> float:
    """Pure deterministic match score in [0.0, 100.0]; returns 0.0 for
    mismatches. *cand_credits* are the album's credited artists, one entry
    each (see ``matching.credit_match``)."""
    if _has_unwanted_junk(want_album, cand_title):
        return 0.0

    credit = matching.credit_match(want_artist, cand_credits)
    if credit is None:
        return 0.0
    artist_score = _CREDIT_SCORES[credit]

    walb = domain.norm_album(want_album)
    calb = domain.norm_album(cand_title)
    if not walb or not calb:
        return 0.0

    if walb == calb:
        album_score = 45.0
    else:
        wt = set(domain.extract_match_tokens(walb)) or set(walb.split())
        ct = set(domain.extract_match_tokens(calb)) or set(calb.split())
        if not wt or not ct:
            return 0.0
        jacc = len(wt & ct) / len(wt | ct)
        recall = len(wt & ct) / len(wt)
        if recall < 0.75 or jacc < 0.5:
            return 0.0
        album_score = 42.0 * (0.6 * recall + 0.4 * jacc)

    bonus = 0.0
    if want_year and cand_year:
        diff = abs(int(want_year) - int(cand_year))
        if diff == 0:
            bonus += 8.0
        elif diff == 1:
            bonus += 5.0
        elif diff > 5:
            bonus -= 6.0

    if expected_tracks and cand_tracks and expected_tracks > 0:
        ratio = cand_tracks / expected_tracks
        if 0.85 <= ratio <= 1.15:
            bonus += 7.0
        elif 0.5 <= ratio <= 1.5:
            bonus += 3.0
        elif ratio < 0.4 or ratio > 2.5:
            return 0.0

    return round(max(0.0, min(100.0, artist_score + album_score + bonus)), 2)


def _extract_artists(entry: dict[str, Any]) -> tuple[str, ...]:
    """The credited artists of a ytmusicapi result, one entry each. A result
    with no ``artists`` list but an ``artist`` string is credited to that
    whole string."""
    arts = entry.get("artists") or []
    names = tuple(str(a.get("name") or "").strip() for a in arts if isinstance(a, dict) and a.get("name"))
    whole = entry.get("artist")
    if not names and isinstance(whole, str) and whole.strip():
        return (whole.strip(),)
    return names


def _extract_year(raw: Any) -> int | None:
    if raw is None:
        return None
    y = domain.extract_year(str(raw))
    return y if y else None


def _collect_raw_hits(ytm: Any, query: str) -> list[tuple[str, dict[str, Any]]]:
    raw_hits: list[tuple[str, dict[str, Any]]] = []
    seen_browse: set[str] = set()
    try:
        for item in (ytm.search(query, filter="albums", limit=8) or []):
            bid = str(item.get("browseId") or "").strip()
            if not bid or bid in seen_browse:
                continue
            seen_browse.add(bid)
            raw_hits.append(("album", item))
    except Exception as exc:  # noqa: BLE001 - ytmusicapi raises anything; one failed filter must not end the search
        log.warning("ytmusic search (albums) failed for %r: %s", query, exc)

    # Singles and niche Release Radar drops often surface under `songs` with an
    # official `album.id` (MPREb_...) even when `albums` search omits them.
    try:
        for item in (ytm.search(query, filter="songs", limit=8) or []):
            alb = item.get("album") or {}
            bid = str(alb.get("id") or "").strip()
            if not bid or bid in seen_browse:
                continue
            seen_browse.add(bid)
            raw_hits.append(
                (
                    "single",
                    {
                        "browseId": bid,
                        "title": alb.get("name") or item.get("title") or "",
                        "artists": item.get("artists") or [],
                        "year": item.get("year"),
                        "thumbnails": item.get("thumbnails") or [],
                    },
                )
            )
    except Exception as exc:  # noqa: BLE001 - ytmusicapi raises anything; one failed filter must not end the search
        log.warning("ytmusic search (songs) failed for %r: %s", query, exc)
    return raw_hits


def _hydrate_candidate(
    ytm: Any,
    artist: str,
    album: str,
    filt: str,
    item: dict[str, Any],
    *,
    year: int | None,
    expected_tracks: int | None,
) -> YtAlbumCandidate | None:
    bid = str(item["browseId"])
    try:
        detail = ytm.get_album(bid) or {}
    except Exception as exc:  # noqa: BLE001 - ytmusicapi raises anything; skip this candidate
        log.debug("ytmusic get_album(%s) failed: %s", bid, exc)
        return None
    pl_id = str(detail.get("audioPlaylistId") or "").strip()
    if not pl_id:
        return None
    c_title = str(detail.get("title") or item.get("title") or "").strip()
    c_credits = _extract_artists(detail) or _extract_artists(item)
    c_year = _extract_year(detail.get("year") or item.get("year"))
    tracks_raw = detail.get("tracks") or []
    track_titles = tuple(str(t.get("title") or "").strip() for t in tracks_raw if t.get("title"))
    track_count = int(detail.get("trackCount") or len(tracks_raw) or 0)
    final_score = score_album_match(
        artist,
        album,
        c_credits,
        c_title,
        want_year=year,
        cand_year=c_year,
        expected_tracks=expected_tracks,
        cand_tracks=track_count or None,
    )
    if final_score < 60.0:
        return None
    thumbs = detail.get("thumbnails") or item.get("thumbnails") or []
    thumb = str(thumbs[-1].get("url") or "") if thumbs and isinstance(thumbs[-1], dict) else ""
    kind = str(detail.get("type") or filt).lower()
    return YtAlbumCandidate(
        browse_id=bid,
        playlist_id=pl_id,
        title=c_title,
        credits=c_credits,
        year=c_year,
        track_count=track_count,
        kind=kind,
        url=f"https://music.youtube.com/playlist?list={pl_id}",
        score=final_score,
        thumbnail=thumb,
        tracks=track_titles[:40],
    )


def search_albums(
    cfg: MusicScoutConfig,
    artist: str,
    album: str,
    *,
    year: int | None = None,
    expected_tracks: int | None = None,
    limit: int = 6,
    ytm_client: Any = None,
) -> list[YtAlbumCandidate]:
    """Search YouTube Music official Albums & Singles and return scored, verified candidates."""
    ytm = ytm_client or _make_ytm_client(cfg)
    query = f"{artist} {album}".strip()
    if not query:
        return []

    raw_hits = _collect_raw_hits(ytm, query)
    prelim: list[tuple[float, str, dict[str, Any]]] = []
    for filt, item in raw_hits:
        sc = score_album_match(
            artist,
            album,
            _extract_artists(item),
            str(item.get("title") or "").strip(),
            want_year=year,
            cand_year=_extract_year(item.get("year")),
        )
        if sc >= 55.0:
            prelim.append((sc, filt, item))

    prelim.sort(key=lambda x: x[0], reverse=True)
    candidates: list[YtAlbumCandidate] = []
    for _, filt, item in prelim[: max(limit, 4)]:
        cand = _hydrate_candidate(
            ytm,
            artist,
            album,
            filt,
            item,
            year=year,
            expected_tracks=expected_tracks,
        )
        if cand is not None:
            candidates.append(cand)

    candidates.sort(key=lambda c: (-c.score, abs((c.track_count or 0) - (expected_tracks or c.track_count or 0))))
    return candidates[:limit]
