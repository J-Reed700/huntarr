"""Read-only beets quarantine browser (symlink-confined, bounded walks).

Layer 4 — shares ``beets_watcher.cache`` for TTL invalidation parity.
"""
from __future__ import annotations

import contextlib
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from huntarr import domain
from huntarr.beets_watcher import cache
from huntarr.config import HuntarrConfig

_Q_CAP = 500
_AUDIO = domain.AUDIO_EXTENSIONS
_STALE_LOCK = threading.Lock()
_STALE_TREES: dict[str, dict[str, Any]] = {}
_REFRESHING_TREES: set[str] = set()
_SYNC_SCAN_BUDGET_S = 3.5


def quarantine_root(cfg: HuntarrConfig) -> Path:
    return cfg.quarantine_dir / "music"


def _count(path: str) -> tuple[int, bool]:
    n = 0
    try:
        with os.scandir(path) as it:
            for _e in it:
                n += 1
                if n >= _Q_CAP:
                    return n, True
    except OSError:
        return 0, False
    return n, False


def _scan_bucket(top: os.DirEntry[str]) -> dict[str, Any] | None:
    reasons: list[dict[str, Any]] = []
    try:
        with os.scandir(top.path) as it_top:
            children = [
                c
                for c in it_top
                if c.is_dir(follow_symlinks=False) and not c.is_symlink()
            ]
    except OSError:
        children = []
    for child in sorted(children, key=lambda c: c.name):
        n, capped = _count(child.path)
        reasons.append({"name": child.name, "count": n, "capped": capped})
    own = 0
    if not children:
        own, _ = _count(top.path)
    try:
        top_mtime = top.stat(follow_symlinks=False).st_mtime
    except OSError:
        return None
    return {
        "name": top.name,
        "reasons": reasons,
        "total": sum(r["count"] for r in reasons) + own,
        "mtime": top_mtime,
        "is_date": bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", top.name)),
    }


def _build_quarantine_tree(cfg: HuntarrConfig, *, deadline: float | None = None) -> dict[str, Any]:
    root = quarantine_root(cfg)
    if not root.is_dir():
        return {"ok": False, "error": f"{root} not mounted", "buckets": []}
    try:
        with os.scandir(root) as it:
            tops = [
                e
                for e in it
                if e.is_dir(follow_symlinks=False) and not e.is_symlink()
            ]
    except OSError as exc:
        return {"ok": False, "error": str(exc), "buckets": []}
    tops.sort(key=lambda e: e.name, reverse=True)
    selected = tops[:40]
    buckets: list[dict[str, Any]] = []
    partial = False
    if len(selected) <= 4:
        for top in selected:
            if deadline is not None and buckets and time.monotonic() > deadline:
                partial = True
                break
            b = _scan_bucket(top)
            if b is not None:
                buckets.append(b)
    else:
        pool = ThreadPoolExecutor(max_workers=8)
        timed_out = False
        try:
            futures = [pool.submit(_scan_bucket, top) for top in selected]
            for fut in futures:
                rem = None if deadline is None else max(0.05, deadline - time.monotonic())
                try:
                    b = fut.result(timeout=rem)
                except Exception:  # noqa: BLE001
                    partial = True
                    timed_out = True
                    break
                if b is not None:
                    buckets.append(b)
                if deadline is not None and time.monotonic() > deadline and len(buckets) < len(selected):
                    partial = True
                    timed_out = True
                    break
        finally:
            pool.shutdown(wait=not timed_out, cancel_futures=timed_out)
    buckets.sort(key=lambda b: str(b["name"]), reverse=True)
    total = sum(int(b["total"]) for b in buckets)
    by_reason: dict[str, int] = {}
    for b in buckets:
        for r in b["reasons"]:
            by_reason[r["name"]] = by_reason.get(r["name"], 0) + r["count"]
    return {
        "ok": True,
        "buckets": buckets,
        "total": total,
        "by_reason": by_reason,
        "path": str(root),
        "all_buckets": len(tops),
        "partial": partial,
    }


def _trigger_bg_tree_refresh(cfg: HuntarrConfig, cache_key: str, ttl: int) -> None:
    root_key = str(quarantine_root(cfg))
    with _STALE_LOCK:
        if root_key in _REFRESHING_TREES:
            return
        _REFRESHING_TREES.add(root_key)

    def _work() -> None:
        try:
            full = _build_quarantine_tree(cfg, deadline=None)
            if full.get("ok"):
                with _STALE_LOCK:
                    _STALE_TREES[root_key] = full
                now_m = time.monotonic()
                with cache._lock:
                    cache._d[cache_key] = (now_m, float(ttl), full)
                    cache._evict_locked(now_m)
        finally:
            with _STALE_LOCK:
                _REFRESHING_TREES.discard(root_key)

    threading.Thread(target=_work, daemon=True, name="beets-quarantine-refresh").start()


def quarantine_tree(cfg: HuntarrConfig, ttl: int = 120, *, force: bool = False) -> dict:
    root_key = str(quarantine_root(cfg))
    ttl_f = max(0.0, float(ttl))
    if not force:
        now = time.monotonic()
        with cache._lock:
            hit = cache._d.get("quarantine_tree")
            if hit is not None:
                effective_ttl = min(ttl_f, float(hit[1]))
                if (now - hit[0]) < effective_ttl:
                    return hit[2]
        if ttl > 0:
            with _STALE_LOCK:
                stale = _STALE_TREES.get(root_key)
            if stale is not None and stale.get("ok"):
                _trigger_bg_tree_refresh(cfg, "quarantine_tree", ttl)
                return stale

    def produce() -> dict[str, Any]:
        res = _build_quarantine_tree(cfg, deadline=time.monotonic() + _SYNC_SCAN_BUDGET_S)
        if res.get("ok"):
            if res.get("partial"):
                _trigger_bg_tree_refresh(cfg, "quarantine_tree", ttl)
            else:
                with _STALE_LOCK:
                    _STALE_TREES[root_key] = res
        return res

    if force:
        cache.drop("quarantine_tree")
    res = cache.get("quarantine_tree", ttl, produce)
    if res.get("partial"):
        with cache._lock:
            entry = cache._d.get("quarantine_tree")
            if entry is not None:
                cache._d["quarantine_tree"] = (entry[0], 5.0, entry[2])
    return res


def quarantine_entries(
    cfg: HuntarrConfig,
    bucket: str,
    reason: str,
    offset: int = 0,
    limit: int = 100,
    q: str = "",
) -> dict | None:
    if not (domain.is_safe_segment(bucket) and domain.is_safe_segment(reason)):
        return None
    qroot = quarantine_root(cfg)
    d = domain.resolve_under(qroot, qroot / bucket / reason)
    if d is None or not d.is_dir():
        return None
    rows: list[dict[str, Any]] = []
    try:
        with os.scandir(d) as it:
            for e in it:
                if q and q.lower() not in e.name.lower():
                    continue
                if domain.resolve_under(d, Path(e.path)) is None:
                    continue
                try:
                    st = e.stat()
                except OSError:
                    continue
                rows.append({
                    "name": e.name, "is_dir": e.is_dir(),
                    "mtime": st.st_mtime,
                    "size": 0 if e.is_dir() else st.st_size,
                })
    except OSError:
        return None
    rows.sort(key=lambda r: r["mtime"], reverse=True)
    total = len(rows)
    page = rows[offset:offset + limit]
    for r in page:
        if r["is_dir"]:
            p = d / r["name"]
            audio = 0
            reason_txt = ""
            try:
                with os.scandir(p) as it_p:
                    for f in it_p:
                        if f.is_file() and os.path.splitext(f.name)[1].lower() in _AUDIO:
                            audio += 1
                rt = p / "_reason.txt"
                if rt.is_file() and domain.resolve_under(p, rt) is not None:
                    reason_txt = rt.read_text(errors="replace")[:600]
            except OSError:
                pass
            r["audio"] = audio
            r["reason_txt"] = reason_txt
    q_root = cfg.effective_beets_quarantine_root
    return {
        "bucket": bucket, "reason": reason, "total": total, "entries": page,
        "container_path": f"{q_root}/music/{bucket}/{reason}",
    }


def quarantine_entry(
    cfg: HuntarrConfig, bucket: str, reason: str, name: str
) -> dict | None:
    if not (domain.is_safe_segment(bucket) and domain.is_safe_segment(reason) and domain.is_safe_segment(name)):
        return None
    qroot = quarantine_root(cfg)
    p = domain.resolve_under(qroot, qroot / bucket / reason / name)
    if p is None or not p.exists():
        return None
    files = []
    reason_txt = ""
    if p.is_dir():
        files = domain.walk_confined(p)
        rt = p / "_reason.txt"
        if rt.is_file() and domain.resolve_under(p, rt) is not None:
            with contextlib.suppress(OSError):
                reason_txt = rt.read_text(errors="replace")[:4000]
    else:
        try:
            sz = p.stat().st_size
        except OSError:
            sz = 0
        files.append({"name": p.name, "size": sz, "audio": p.suffix.lower() in _AUDIO})
    q_root = cfg.effective_beets_quarantine_root
    return {
        "bucket": bucket, "reason": reason, "name": name, "is_dir": p.is_dir(),
        "files": files, "reason_txt": reason_txt,
        "container_path": f"{q_root}/music/{bucket}/{reason}/{name}",
    }


__all__ = [
    "quarantine_entries",
    "quarantine_entry",
    "quarantine_root",
    "quarantine_tree",
]
