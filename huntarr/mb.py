"""MusicBrainz client — polite (1 req/s, UA, 503 retry), cached, shared.

Used by the web UI's request desk and by the artist-watch pass phase.
MB is the stack's canonical metadata source (beets tags from it), so
requests and imports speak the same language.
"""
from __future__ import annotations

import copy
import logging
import re
import threading
import time
import urllib.parse
from collections import Counter, OrderedDict

from huntarr.config import HuntarrConfig
from huntarr.domain import extract_year
from huntarr.http_client import (
    HttpError,
    HttpSession,
    PoliteClient,
    parse_retry_after,
)

log = logging.getLogger("huntarr.mb")

MB = "https://musicbrainz.org/ws/2"
MB_TIMEOUT = 12
_MIN_INTERVAL = 1.1
_MAX_ATTEMPTS = 4          # MB sheds load with 503 constantly; ride it out
_FRESH_TTL = 600           # a hit newer than this skips the network entirely
_STALE_TTL = 86_400        # older hits still beat a hard failure (served + logged)

_client = PoliteClient(timeout=MB_TIMEOUT, min_interval=_MIN_INTERVAL)
_cache_lock = threading.Lock()
_cache: OrderedDict[str, tuple[float, object]] = OrderedDict()

_LUCENE_SPECIAL_RE = re.compile(r'([+\-!(){}[\]^"~*?:\\/])')
_LUCENE_BOOL_RE = re.compile(r"\b(AND|OR|NOT)\b")
_MBID_RE = re.compile(
    r"\b([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\b"
)


def extract_mbid(text: str | None) -> str | None:
    """Extract a canonical lowercase MusicBrainz UUID from a bare ID or MB URL."""
    m = _MBID_RE.search((text or "").strip())
    return m.group(1).lower() if m else None


def _user_agent(cfg: HuntarrConfig | None = None) -> str:
    return _client.user_agent(cfg)


def _session(cfg: HuntarrConfig | None = None) -> HttpSession:
    """Return a per-thread HttpSession with dynamically computed User-Agent."""
    return _client.session(cfg)


class MBUnavailable(RuntimeError):
    """MB failed AND no cached copy exists — callers degrade gracefully."""


class MBNotFound(LookupError):
    """MB returned HTTP 404 for a specific entity UUID."""


def _escape_lucene(text: str) -> str:
    """Escape Lucene special characters and boolean operators (AND/OR/NOT)."""
    out = _LUCENE_SPECIAL_RE.sub(r"\\\1", text)
    out = out.replace("&&", r"\&\&").replace("||", r"\|\|")
    return _LUCENE_BOOL_RE.sub(lambda m: m.group(1).lower(), out)


def mb_get(path: str, params: dict, *, cfg: HuntarrConfig | None = None) -> dict:
    """Throttled, retried, cache-backed GET. Never raises on a transient MB
    hiccup when a cached copy (even stale) exists. Raises MBUnavailable only
    when there is genuinely nothing to serve after exhausting retries."""
    key = path + "?" + urllib.parse.urlencode(sorted(params.items()))
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < _FRESH_TTL:
            _cache.move_to_end(key)
            return copy.deepcopy(hit[1])                 # type: ignore[return-value]

    last_err = ""
    http = _session(cfg)
    for attempt in range(_MAX_ATTEMPTS):
        _client.limiter.acquire()
        try:
            resp = http.get(
                f"{MB}{path}",
                params={**params, "fmt": "json"},
                timeout=MB_TIMEOUT,
                raise_for_status=False,
            )
        except HttpError as exc:
            last_err = str(exc)
            if attempt + 1 < _MAX_ATTEMPTS:
                delay = min(1.5 * (2 ** attempt), 8.0)
                _client.limiter.push_back(delay)
            continue

        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError as exc:
                last_err = f"bad json: {exc}"
                break
            if not isinstance(data, dict):
                last_err = "unexpected non-object json"
                break
            with _cache_lock:
                _cache[key] = (time.monotonic(), data)
                _cache.move_to_end(key)
                while len(_cache) > 800:
                    _cache.popitem(last=False)
            return copy.deepcopy(data)

        # 502/503/504 (gateway/load-shed) and 429 (rate) are retryable.
        if resp.status_code in (429, 502, 503, 504) and attempt + 1 < _MAX_ATTEMPTS:
            ra = parse_retry_after(resp.headers.get("Retry-After"), default=0.0, cap=30.0)
            delay = max(ra, min(1.5 * (2 ** attempt), 30.0))
            _client.limiter.push_back(delay)
            last_err = f"{resp.status_code}"
            continue

        if resp.status_code == 404:
            raise MBNotFound(f"MusicBrainz entity not found ({path})")

        last_err = f"{resp.status_code} {resp.text[:80]}"
        break

    # Exhausted. Fall back to a stale-but-usable cached copy before failing.
    if hit and (time.monotonic() - hit[0]) < _STALE_TTL:
        log.warning("MB %s failed (%s) — serving stale cache", path, last_err)
        return copy.deepcopy(hit[1])                     # type: ignore[return-value]
    raise MBUnavailable(f"MusicBrainz unavailable ({last_err})")


def credit(artist_credit: list | None) -> str:
    """Join an MB artist-credit honoring joinphrases ("A feat. B")."""
    return "".join(
        ((c.get("name") or (c.get("artist") or {}).get("name", ""))
         + (c.get("joinphrase") or ""))
        for c in (artist_credit or [])
        if isinstance(c, dict)
    ).strip()


def rg_year(rg: dict) -> int:
    return extract_year(rg.get("first-release-date"))


def rg_track_count(rgid: str) -> int | None:
    """Most common track total across the release-group's releases."""
    try:
        data = mb_get("/release", {"release-group": rgid, "inc": "media",
                                   "limit": 25})
    except (MBUnavailable, ValueError, KeyError, TypeError):
        return None
    totals = []
    for rel in data.get("releases") or []:
        if not isinstance(rel, dict):
            continue
        n = sum(
            (m.get("track-count") or 0)
            for m in (rel.get("media") or [])
            if isinstance(m, dict)
        )
        if n > 0:
            totals.append(n)
    if not totals:
        return None
    return Counter(totals).most_common(1)[0][0]


_SESSIONISH = ("session", "acoustic", "live", "apple music", "spotify",
               "amazon", "triple j", "radio", "unplugged", "by request", "karaoke", "instrumental")


def _rel_score(rel: dict) -> tuple:
    """Rank a recording's releases toward the canonical studio album."""
    rg = rel.get("release-group") or {}
    title = (rg.get("title") or "").lower()
    return (
        1 if rg.get("secondary-types") else 0,
        0 if (rg.get("primary-type") or "Album") == "Album" else 1,
        0 if rel.get("status") == "Official" else 1,
        1 if any(w in title for w in _SESSIONISH) else 0,
    )


PAGE_SIZE = 20


def search(kind: str, query: str, offset: int = 0) -> list[dict]:
    raw_q = (query or "").strip()
    if not raw_q:
        return []
    q_esc = _escape_lucene(raw_q)

    if kind == "artist":
        data = mb_get("/artist", {"query": q_esc, "limit": 8,
                                  "offset": offset})
        return [{
            "id": a["id"], "name": a.get("name", ""),
            "extra": ", ".join(x for x in (
                a.get("type"), a.get("disambiguation"),
                (a.get("area") or {}).get("name")) if x),
        } for a in (data.get("artists") or []) if isinstance(a, dict) and a.get("id")]

    phrase_esc = raw_q.replace("\\", "\\\\").replace('"', '\\"')
    broad = f'({q_esc}) OR artist:"{phrase_esc}" OR creditname:"{phrase_esc}"'

    if kind == "song":
        data = mb_get("/recording", {"query": broad, "limit": PAGE_SIZE,
                                     "offset": offset})
        out, seen = [], set()
        for rec in data.get("recordings") or []:
            if not isinstance(rec, dict) or rec.get("video"):
                continue
            releases = [
                r for r in (rec.get("releases") or [])
                if isinstance(r, dict) and (r.get("release-group") or {}).get("id")
            ]
            if not releases:
                continue
            rel = min(releases, key=_rel_score)
            rg = rel["release-group"]
            if rg["id"] in seen:
                continue
            seen.add(rg["id"])
            out.append({
                "song": rec.get("title", ""), "rgid": rg["id"],
                "album": rg.get("title", rel.get("title", "")),
                "artist": credit(rec.get("artist-credit")),
                "year": rg_year(rg) or extract_year(rel.get("date")),
                "_clean": _rel_score(rel) == (0, 0, 0, 0),
            })
        out.sort(key=lambda e: not e.pop("_clean"))   # studio albums first
        return out

    data = mb_get("/release-group", {"query": broad, "limit": PAGE_SIZE,
                                     "offset": offset})
    return [{
        "rgid": rg["id"], "album": rg.get("title", ""),
        "artist": credit(rg.get("artist-credit")),
        "year": rg_year(rg),
        "type": rg.get("primary-type") or "",
    } for rg in (data.get("release-groups") or [])
        if isinstance(rg, dict) and rg.get("id")
        and (rg.get("primary-type") or "Album") in ("Album", "EP", "Single")]


def artist_release_groups(artist_id: str) -> list[dict]:
    """Album/EP release-groups for an artist (paginated up to 500),
    studio-first then newest."""
    rgs: list[dict] = []
    seen_ids: set[str] = set()
    for offset in range(0, 500, 100):
        data = mb_get(
            "/release-group",
            {"artist": artist_id, "type": "album|ep", "limit": 100, "offset": offset},
        )
        page = data.get("release-groups") or []
        for rg in page:
            if not isinstance(rg, dict):
                continue
            rgid = rg.get("id")
            if not rgid or rgid in seen_ids:
                continue
            seen_ids.add(rgid)
            rgs.append({
                "rgid": rgid,
                "album": rg.get("title", ""),
                "year": rg_year(rg),
                "date": rg.get("first-release-date") or "",
                "type": rg.get("primary-type") or "",
                "secondary": rg.get("secondary-types") or [],
            })
        if len(page) < 100:
            break
    else:
        log.info("MB artist_release_groups(%s) hit 500-RG cap", artist_id)
    rgs.sort(key=lambda r: (bool(r["secondary"]), -(r["year"] or 0)))
    return rgs


def _release_summary(rel: dict) -> dict:
    rg = rel.get("release-group") or {}
    media = [m for m in (rel.get("media") or []) if isinstance(m, dict)]
    formats = []
    tracks = 0
    for m in media:
        tracks += int(m.get("track-count") or len(m.get("tracks") or []) or 0)
        fmt = (m.get("format") or "").strip()
        if fmt and fmt not in formats:
            formats.append(fmt)
    if not tracks:
        tracks = int(rel.get("track-count") or 0)
    labels = []
    for li in rel.get("label-info") or []:
        if isinstance(li, dict):
            name = ((li.get("label") or {}).get("name") or "").strip()
            if name and name not in labels:
                labels.append(name)
    date = (rel.get("date") or rg.get("first-release-date") or "").strip()
    return {
        "id": rel.get("id", ""),
        "rgid": rg.get("id", ""),
        "album": rel.get("title", ""),
        "artist": credit(rel.get("artist-credit")),
        "date": date,
        "year": extract_year(date),
        "country": (rel.get("country") or "").strip(),
        "status": (rel.get("status") or "").strip(),
        "format": " + ".join(formats),
        "tracks": tracks,
        "discs": len(media) or 1,
        "label": ", ".join(labels[:2]),
        "type": (rg.get("primary-type") or "").strip(),
        "disambiguation": (rel.get("disambiguation") or "").strip(),
        "score": int(rel.get("score") or 0),
    }


def _build_lucene_query(raw_q: str, *, primary_field: str, **fields: str) -> str:
    """Build a cross-entity Lucene query from structured fields and/or free text.

    In MusicBrainz Lucene, unfielded tokens only match the endpoint's default
    title field (e.g. ``release`` on ``/release``, ``recording`` on ``/recording``),
    so free-text queries like ``Taylor Swift Red`` would otherwise return only
    releases literally titled *Taylor Swift Red* (karaoke albums). Expanding each
    free-text token across ``(primary_field:tok OR artist:tok OR creditname:tok)``
    matches both artist and title tokens cleanly.
    """
    clauses: list[str] = [
        f'{field}:"{_escape_lucene(val.strip())}"'
        for field, val in fields.items()
        if (val or "").strip()
    ]
    q = (raw_q or "").strip()
    if q:
        raw_tokens = q.split()
        # Skip standalone punctuation separators ("-", "—") unless the whole query
        # is punctuation-only (preserving band names like "!!!" or "†††").
        tokens = [t for t in raw_tokens if any(ch.isalnum() for ch in t)] or raw_tokens
        for tok in tokens:
            esc = _escape_lucene(tok)
            if esc:
                clauses.append(
                    f"({primary_field}:{esc} OR artist:{esc} OR creditname:{esc})"
                )
    return " AND ".join(clauses)


def search_releases(
    query: str = "",
    *,
    artist: str = "",
    album: str = "",
    limit: int = 15,
    cfg: HuntarrConfig | None = None,
) -> list[dict]:
    """Search MusicBrainz releases (or fetch by release / release-group MBID/URL)."""
    raw_q = (query or "").strip()
    mbid = extract_mbid(raw_q)
    cap = max(1, min(limit, 25))
    if mbid:
        if "release-group/" in raw_q.lower():
            try:
                data = mb_get(
                    "/release",
                    {
                        "release-group": mbid,
                        "inc": "artist-credits+release-groups+media+labels",
                        "limit": cap,
                    },
                    cfg=cfg,
                )
            except MBNotFound:
                return []
            return [
                _release_summary(rel)
                for rel in (data.get("releases") or [])
                if isinstance(rel, dict) and rel.get("id")
            ]
        try:
            data = mb_get(
                f"/release/{mbid}",
                {"inc": "artist-credits+release-groups+media+labels"},
                cfg=cfg,
            )
            return [_release_summary(data)] if data.get("id") else []
        except MBNotFound:
            return []

    lucene = _build_lucene_query(raw_q, primary_field="release", release=album, artist=artist)
    if not lucene:
        return []
    data = mb_get("/release", {"query": lucene, "limit": max(cap, 25)}, cfg=cfg)
    raw_rels = [
        rel for rel in (data.get("releases") or [])
        if isinstance(rel, dict) and rel.get("id")
    ]
    # Demote karaoke/session/secondary/unofficial releases so canonical studio
    # editions surface first even when Lucene TF-IDF favors multi-field repeats.
    raw_rels.sort(key=lambda r: (_rel_score(r), -int(r.get("score") or 0)))
    return [_release_summary(rel) for rel in raw_rels[:cap]]


def release_detail(release_id: str, *, cfg: HuntarrConfig | None = None) -> dict:
    """Fetch a MusicBrainz release including its full disc/track listing."""
    mbid = extract_mbid(release_id)
    if not mbid:
        raise ValueError("invalid MusicBrainz release id")
    data = mb_get(
        f"/release/{mbid}",
        {"inc": "recordings+artist-credits+release-groups+labels+media"},
        cfg=cfg,
    )
    summary = _release_summary(data)
    tracks: list[dict] = []
    for disc_idx, m in enumerate(data.get("media") or [], start=1):
        if not isinstance(m, dict):
            continue
        disc_pos = int(m.get("position") or disc_idx)
        for tr in m.get("tracks") or []:
            if not isinstance(tr, dict):
                continue
            rec = tr.get("recording") or {}
            ac = tr.get("artist-credit") or rec.get("artist-credit")
            tracks.append({
                "disc": disc_pos,
                "number": str(tr.get("number") or tr.get("position") or ""),
                "position": int(tr.get("position") or 0),
                "title": tr.get("title") or rec.get("title") or "",
                "artist": credit(ac) or summary["artist"],
                "length_ms": int(tr.get("length") or rec.get("length") or 0),
                "recording_id": rec.get("id", ""),
            })
    summary["tracklist"] = tracks
    if tracks and not summary["tracks"]:
        summary["tracks"] = len(tracks)
    return summary


def _recording_summary(rec: dict) -> dict:
    ac = rec.get("artist-credit") or []
    first_artist_id = ""
    for c in ac:
        if isinstance(c, dict) and isinstance(c.get("artist"), dict) and c["artist"].get("id"):
            first_artist_id = c["artist"]["id"]
            break
    releases = [
        r for r in (rec.get("releases") or [])
        if isinstance(r, dict) and r.get("id")
    ]
    best = min(releases, key=_rel_score) if releases else {}
    rg = best.get("release-group") or {}
    return {
        "id": rec.get("id", ""),
        "title": rec.get("title", ""),
        "artist": credit(ac),
        "artist_id": first_artist_id,
        "length_ms": int(rec.get("length") or 0),
        "album": rg.get("title") or best.get("title") or "",
        "year": rg_year(rg) or extract_year(best.get("date")),
        "rgid": rg.get("id", ""),
        "release_id": best.get("id", ""),
        "disambiguation": (rec.get("disambiguation") or "").strip(),
        "score": int(rec.get("score") or 0),
    }


def search_recordings(
    query: str = "",
    *,
    artist: str = "",
    title: str = "",
    limit: int = 15,
    cfg: HuntarrConfig | None = None,
) -> list[dict]:
    """Search MusicBrainz recordings (or fetch one directly if query is an MBID/URL)."""
    mbid = extract_mbid(query)
    if mbid:
        try:
            data = mb_get(
                f"/recording/{mbid}",
                {"inc": "artist-credits+releases+release-groups"},
                cfg=cfg,
            )
            return [_recording_summary(data)] if data.get("id") else []
        except MBNotFound:
            return []

    lucene = _build_lucene_query(query, primary_field="recording", recording=title, artist=artist)
    if not lucene:
        return []
    data = mb_get("/recording", {"query": lucene, "limit": max(1, min(limit, 25))}, cfg=cfg)
    return [
        _recording_summary(rec)
        for rec in (data.get("recordings") or [])
        if isinstance(rec, dict) and rec.get("id") and not rec.get("video")
    ]


def _artist_summary(a: dict) -> dict:
    area = (a.get("area") or {}).get("name") or ""
    extra = ", ".join(
        x for x in (a.get("type"), a.get("disambiguation"), area) if x
    )
    return {
        "id": a.get("id", ""),
        "name": a.get("name", ""),
        "sort_name": a.get("sort-name") or a.get("name", ""),
        "type": (a.get("type") or "").strip(),
        "country": (a.get("country") or area or "").strip(),
        "disambiguation": (a.get("disambiguation") or "").strip(),
        "extra": extra,
        "score": int(a.get("score") or 0),
    }


def search_artists(
    query: str,
    *,
    limit: int = 12,
    cfg: HuntarrConfig | None = None,
) -> list[dict]:
    """Search MusicBrainz artists (or fetch one directly if query is an MBID/URL)."""
    raw_q = (query or "").strip()
    if not raw_q:
        return []
    mbid = extract_mbid(raw_q)
    if mbid:
        try:
            data = mb_get(f"/artist/{mbid}", {}, cfg=cfg)
            return [_artist_summary(data)] if data.get("id") else []
        except MBNotFound:
            return []
    data = mb_get(
        "/artist",
        {"query": _escape_lucene(raw_q), "limit": max(1, min(limit, 25))},
        cfg=cfg,
    )
    return [
        _artist_summary(a)
        for a in (data.get("artists") or [])
        if isinstance(a, dict) and a.get("id")
    ]
