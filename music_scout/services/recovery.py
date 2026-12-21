"""Recovery — reconciliation between the beets library and the files on disk.

beets is the source of truth for what the library *contains*; the mounted
library directory is the truth for what still *exists*. Every item row whose
file is gone is a loss, and this module is the only place that says so. That
framing matters: diffing raw download history against the library would count
rejected downloads as lost.

Scoping it to the library instead makes the number exact: 0 means 0.

⚠ THE MOUNT GUARD IS LOAD-BEARING. If the library mount is unavailable, every
path stats false and the honest answer becomes "you lost your entire library"
— which a "recover all" would turn into massive re-downloads. So a scan that
can't positively verify the mount, or that finds an implausible share of the
library missing, is reported as UNTRUSTED and cannot be re-requested. Read the
whole subtree before you believe it is empty.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from typing import Any

from music_scout.core import domain, storage
from music_scout.core.config import MusicScoutConfig
from music_scout.core.ports import LibraryBackendError
from music_scout.core.refusal import Refusal, Refused
from music_scout.data.library.libquery import facade as libquery
from music_scout.data.state import MusicScoutState
from music_scout.infra.ttl_cache import TTLCache

log = logging.getLogger(__name__)

_SCAN_CACHE = TTLCache(max_keys=16)
_CACHE = _SCAN_CACHE  # alias for external tests calling _CACHE.clear()
_CACHE_TTL = 300.0
_STALE_TTL = 3600.0
_COLD_WAIT_S = 2.0

# Above this share of the library missing we assume a broken mount, not a
# deletion. A real accident takes a slice; an unmounted disk takes everything.
_SUSPECT_FRACTION = 0.25
_BATCH_SIZE = 2000

_SORTS = {
    "artist": lambda t: (t["albumartist"].lower(), t["album"].lower(), t["disc"], t["track"]),
    "album": lambda t: (t["album"].lower(), t["disc"], t["track"]),
    "title": lambda t: t["title"].lower(),
    "added": lambda t: -t["added"],
    "size": lambda t: -t["bytes"],
}


def _cache_key(cfg: MusicScoutConfig) -> tuple[Any, ...]:
    try:
        lib_key: Any = libquery.cache_key(cfg)
    except Exception:  # noqa: BLE001
        lib_key = str(cfg.beets_db)
    return (lib_key, str(cfg.music_root))


def _est_bytes(length: float, bitrate: int, fmt: str) -> int:
    """beets keeps no size column; reconstruct it from duration x bitrate."""
    if length and bitrate:
        return int(length * bitrate / 8)
    if length:  # unknown bitrate — assume a middling lossless/lossy stream
        return (
            int(length * 900_000 / 8)
            if fmt.upper() in domain.LOSSLESS_FORMATS
            else int(length * 256_000 / 8)
        )
    return 0


def _storage_ok(
    cfg: MusicScoutConfig,
    *,
    storage_summary: Callable[[MusicScoutConfig], dict[str, Any]] | None = None,
) -> tuple[bool, str]:
    """Verify mount liveness and fstype (``storage.summary``, which reads the
    configured mount table), then that the library root has entries."""
    summary_fn = storage_summary or storage.summary
    sg = summary_fn(cfg)
    if not sg.get("ok"):
        return False, str(sg.get("error") or "storage check failed")
    root = cfg.music_root
    try:
        if not root.is_dir():
            return False, f"{root} is not a directory — the library mount is not available"
        if not any(root.iterdir()):
            return False, f"{root} is empty — the library mount is not available"
    except OSError as exc:
        return False, f"{root} is unreadable ({exc}) — the library mount is not available"
    return True, ""


def _stat_path(hp: Any) -> tuple[bool, str]:
    try:
        os.stat(hp)
        return True, ""
    except FileNotFoundError:
        return False, ""
    except OSError as exc:
        return False, f"mount error reading {hp}: {exc}"


def _row_to_missing_track(r: Any) -> dict[str, Any]:
    aid = r[2] or 0
    fmt = libquery.text(r[10])
    artist = libquery.text(r[3])
    return {
        "id": r[0],
        "album_id": aid,
        "artist": artist,
        "albumartist": libquery.text(r[4]) or artist,
        "album": libquery.text(r[5]),
        "title": libquery.text(r[6]) or "(untitled)",
        "track": r[7] or 0,
        "disc": r[8] or 0,
        "year": r[9] or 0,
        "format": fmt,
        "bitrate": r[11] or 0,
        "length": r[12] or 0.0,
        "added": r[13] or 0.0,
        "mb_albumid": libquery.text(r[14]),
        "mb_trackid": libquery.text(r[15]),
        "path": libquery.text(r[1]),
        "bytes": _est_bytes(r[12] or 0.0, r[11] or 0, fmt),
    }


def _evaluate_scan_trust(
    cfg: MusicScoutConfig,
    *,
    ok: bool,
    why: str,
    db_error: str,
    mount_err: str,
    total: int,
    unmapped: int,
    alive: int,
    missing_count: int,
) -> tuple[bool, str]:
    mappable = total - unmapped
    if ok and not db_error and not mount_err and total > 0:
        if mappable == 0:
            mount_err = (
                f"none of {total} library paths map under {cfg.music_root} — "
                "check MUSIC_SCOUT_MUSIC_ROOT / container path prefix"
            )
        elif alive == 0:
            mount_err = (
                f"none of {mappable} library files are readable — "
                "treating this as a mount failure, not a deletion"
            )
    frac = (missing_count / mappable) if mappable else 0.0
    suspect = (
        (not ok)
        or bool(db_error)
        or bool(mount_err)
        or (frac > _SUSPECT_FRACTION and missing_count > 200)
    )
    reason = (
        why
        or (f"beets DB read failed: {db_error}" if db_error else "")
        or mount_err
        or (
            f"{frac * 100:.0f}% of the library is unreadable — that is a mount or "
            "permissions failure, not a deletion"
            if suspect
            else ""
        )
    )
    return suspect, reason


def _run_scan(cfg: MusicScoutConfig) -> dict:
    ok, why = _storage_ok(cfg)
    tracks: list[dict] = []
    album_totals: dict[int, int] = {}
    total = 0
    alive = 0
    unmapped = 0
    db_error = ""
    mount_err = ""

    if ok:
        pool: ThreadPoolExecutor | None = None
        try:
            for batch in libquery.iter_recovery_items(
                cfg, batch_size=_BATCH_SIZE, connect_fn=libquery.connect
            ):
                to_check: list[tuple[Any, Any]] = []
                for r in batch:
                    total += 1
                    aid = r[2] or 0
                    if aid:
                        album_totals[aid] = album_totals.get(aid, 0) + 1
                    hp = domain.container_to_host_path(cfg, r[1])
                    if hp is None:
                        unmapped += 1
                        continue
                    to_check.append((r, hp))

                if len(to_check) >= 64:
                    if pool is None:
                        pool = ThreadPoolExecutor(max_workers=16)
                    results = list(pool.map(lambda item: _stat_path(item[1]), to_check))
                else:
                    results = [_stat_path(hp) for _r, hp in to_check]

                for (r, _hp), (present, err) in zip(to_check, results, strict=True):
                    if err:
                        mount_err = err
                        break
                    if present:
                        alive += 1
                        continue
                    tracks.append(_row_to_missing_track(r))
                if mount_err:
                    break
        except (LibraryBackendError, sqlite3.Error) as exc:
            db_error = str(exc)
            log.warning("recovery: library read failed: %s", exc)
        finally:
            if pool is not None:
                pool.shutdown(wait=True)

    for t in tracks:
        t["album_track_total"] = album_totals.get(t["album_id"], 0) if t["album_id"] else 0

    suspect, reason = _evaluate_scan_trust(
        cfg,
        ok=ok,
        why=why,
        db_error=db_error,
        mount_err=mount_err,
        total=total,
        unmapped=unmapped,
        alive=alive,
        missing_count=len(tracks),
    )
    if suspect:
        log.warning("recovery: %s", reason)

    return {
        "scanned_ts": time.time(),
        "items": total,
        "unmapped": unmapped,
        "missing": 0 if suspect else len(tracks),
        "bytes": 0 if suspect else sum(t["bytes"] for t in tracks),
        "tracks": [] if suspect else tracks,
        "trusted": not suspect,
        "untrusted_reason": reason,
        "music_root": str(cfg.music_root),
    }


def _scanning_payload(cfg: MusicScoutConfig) -> dict[str, Any]:
    return {
        "scanned_ts": 0.0,
        "items": 0,
        "unmapped": 0,
        "missing": 0,
        "bytes": 0,
        "tracks": [],
        "trusted": True,
        "untrusted_reason": "",
        "music_root": str(cfg.music_root),
        "scanning": True,
    }


def scan(
    cfg: MusicScoutConfig,
    *,
    refresh: bool = False,
    wait: bool = True,
    wait_s: float = _COLD_WAIT_S,
) -> dict[str, Any]:
    """Stat every item in the library with bounded single-flight caching."""
    ck = _cache_key(cfg)

    def _produce() -> dict[str, Any]:
        res = _run_scan(cfg)
        if not res.get("trusted"):
            _SCAN_CACHE.drop(ck)
        return res

    if wait:
        return _SCAN_CACHE.get(
            ck,
            _CACHE_TTL,
            _produce,
            stale_ttl=_STALE_TTL,
            force=refresh,
            refresh_name="recovery-refresh",
        )
    ready, res = _SCAN_CACHE.get_or_start_async(
        ck,
        _CACHE_TTL,
        _produce,
        wait_s=wait_s,
        stale_ttl=_STALE_TTL,
        force=refresh,
        refresh_name="recovery-refresh",
    )
    if ready:
        return res
    return _scanning_payload(cfg)


def albums_of(tracks: list[dict]) -> list[dict]:
    """Roll missing tracks up to the album they belong to."""
    by: dict[str, dict] = {}
    for t in tracks:
        key = f"a{t['album_id']}" if t["album_id"] else f"n:{t['albumartist']}|{t['album']}".lower()
        g = by.get(key)
        if g is None:
            g = by[key] = {
                "key": key,
                "album_id": t["album_id"],
                "artist": t["albumartist"],
                "album": t["album"] or "(no album)",
                "year": t["year"],
                "tracks": 0,
                "album_track_total": 0,
                "bytes": 0,
                "item_ids": [],
            }
        g["tracks"] += 1
        g["album_track_total"] = max(
            g["album_track_total"], int(t.get("album_track_total") or 0)
        )
        g["bytes"] += t["bytes"]
        g["item_ids"].append(t["id"])
    return sorted(by.values(), key=lambda g: (g["artist"].lower(), g["album"].lower()))


def _match(t: dict, q: str) -> bool:
    return not q or q in f"{t['albumartist']} {t['artist']} {t['album']} {t['title']}".lower()


def query(cfg: MusicScoutConfig, *, q: str = "", sort: str = "artist", album_id: int = 0,
          artist: str = "", fmt: str = "", offset: int = 0, limit: int = 100,
          refresh: bool = False, wait: bool = False,
          wait_s: float = _COLD_WAIT_S) -> dict:
    """Paged view of the missing tracks, plus their album rollup."""
    res = scan(cfg, refresh=refresh, wait=wait, wait_s=wait_s)
    ql, al = q.strip().lower(), artist.strip().lower()
    hits = [t for t in res["tracks"]
            if _match(t, ql)
            and (not album_id or t["album_id"] == album_id)
            and (not al or t["albumartist"].lower() == al)
            and (not fmt or t["format"].upper() == fmt.upper())]
    hits.sort(key=_SORTS.get(sort, _SORTS["artist"]))
    albums = albums_of(hits)
    return {
        "tracks": hits[offset:offset + limit],
        "albums": albums[:400],
        "total": len(hits),
        "albums_total": len(albums),
        "bytes": sum(t["bytes"] for t in hits),
        "library_items": res["items"],
        "missing": res["missing"],
        "library_bytes": res["bytes"],
        "scanned_ts": res["scanned_ts"],
        "trusted": res["trusted"],
        "untrusted_reason": res["untrusted_reason"],
        "music_root": res["music_root"],
        "formats": sorted({t["format"] for t in res["tracks"] if t["format"]}),
        "scanning": bool(res.get("scanning")),
    }


def keys(cfg: MusicScoutConfig, cap: int = 20000, **kw) -> dict:
    """Every matching item id, for 'select all N matching'."""
    kw.pop("offset", None), kw.pop("limit", None)
    wait = bool(kw.pop("wait", True))
    hits = query(cfg, offset=0, limit=10 ** 9, wait=wait, **kw)
    ids = [t["id"] for t in hits["tracks"]]
    return {"item_ids": ids[:cap], "total": len(ids), "capped": len(ids) > cap}


def verify(
    cfg: MusicScoutConfig,
    item_ids: list[int],
    *,
    storage_summary: Callable[[MusicScoutConfig], dict[str, Any]] | None = None,
) -> list[dict]:
    """Re-stat the chosen ids at request time — never act on a cached absence
    or an unhealthy mount."""
    if not item_ids:
        return []
    ck = _cache_key(cfg)
    ok, why = _storage_ok(cfg, storage_summary=storage_summary)
    if not ok:
        log.warning("recovery verify aborted — mount check failed: %s", why)
        _SCAN_CACHE.drop(ck)
        return []

    try:
        rows, album_totals = libquery.recovery_items_by_ids(
            cfg, item_ids, connect_fn=libquery.connect
        )
    except (LibraryBackendError, sqlite3.Error) as exc:
        log.warning("recovery verify library read failed: %s", exc)
        return []

    out: list[dict] = []
    for r in rows:
        hp = domain.container_to_host_path(cfg, r[1])
        if hp is None:
            continue
        try:
            os.stat(hp)
            continue  # it came back — nothing to recover
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("recovery verify aborted — stat error on %s: %s", hp, exc)
            _SCAN_CACHE.drop(ck)
            return []
        aid = r[2] or 0
        out.append({
            "id": r[0],
            "album_id": aid,
            "albumartist": libquery.text(r[3]) or libquery.text(r[4]),
            "album": libquery.text(r[5]),
            "title": libquery.text(r[6]),
            "year": r[7] or 0,
            "track": r[8] or 0,
            "album_track_total": album_totals.get(aid, 0) if aid else 0,
            "bytes": 0,
            "artist": libquery.text(r[4]),
            "format": "",
            "disc": 0,
        })
    return out


def requeue_albums(cfg: MusicScoutConfig, state, still_gone: list[dict]) -> tuple[int, int]:
    """Transactionally queue missing albums for recovery at operator priority:
    all of them, or — when any fails — none (the error propagates).

    Returns ``(added, skipped)``.
    """
    added = skipped = 0
    with state.transaction():
        for alb in albums_of(still_gone):
            key = f"recovery:{alb['key']}"
            track_total = alb.get("album_track_total") or alb.get("tracks") or None
            if state.wants.upsert_want(
                key,
                alb["artist"],
                alb["album"],
                alb.get("year") or 0,
                track_total,
                "recovery",
                resurrect=True,
                cfg=cfg,
            ):
                state.wants.set_priority(key, domain.PRIORITY_OPERATOR)
                state.events.log_event(
                    "request",
                    alb["artist"],
                    alb["album"],
                    f"recovery: {alb['tracks']} track(s) missing from disk",
                )
                added += 1
            else:
                skipped += 1
    return added, skipped


def requeue_missing(
    cfg: MusicScoutConfig,
    item_ids: list[int],
    *,
    storage_summary: Callable[[MusicScoutConfig], dict[str, Any]] | None = None,
    state_factory: Callable[[MusicScoutConfig], AbstractContextManager[MusicScoutState]] | None = None,
) -> dict[str, Any]:
    """Verify storage health + scan trust, re-stat *item_ids*, and queue missing albums."""
    summary_fn = storage_summary or storage.summary
    st_sum = summary_fn(cfg)
    if not st_sum["ok"]:
        raise Refused(Refusal.CONFLICT, st_sum.get("error") or "storage is not live")

    snapshot = scan(cfg)
    if not snapshot["trusted"]:
        raise Refused(
            Refusal.CONFLICT,
            snapshot["untrusted_reason"]
            or "the library mount is not readable — refusing to re-request",
        )

    still_gone = verify(cfg, item_ids, storage_summary=summary_fn)
    returned = len(item_ids) - len(still_gone)
    if not still_gone:
        return {
            "ok": True,
            "queued": 0,
            "skipped": 0,
            "returned": returned,
            "note": "every selected file is present on disk again",
        }

    open_state = (
        state_factory
        if state_factory is not None
        else lambda c: MusicScoutState(c.state_db)
    )
    # requeue_albums queues all or nothing, so a busy state DB (the router's
    # 503) queued nothing and the client may retry.
    with open_state(cfg) as st:
        added, skipped = requeue_albums(cfg, st, still_gone)
    return {
        "ok": True,
        "queued": added,
        "skipped": skipped,
        "tracks": len(still_gone),
        "returned": returned,
    }
