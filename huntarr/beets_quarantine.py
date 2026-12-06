"""Read-only beets quarantine browser (symlink-confined, bounded walks).

Layer 4 — shares ``beets_watcher.cache`` for TTL invalidation parity.
"""
from __future__ import annotations

import contextlib
import os
import re
from pathlib import Path
from typing import Any

from huntarr import domain
from huntarr.beets_watcher import cache
from huntarr.config import HuntarrConfig

_Q_CAP = 500
_AUDIO = domain.AUDIO_EXTENSIONS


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


def quarantine_tree(cfg: HuntarrConfig, ttl: int = 120) -> dict:
    def produce():
        root = quarantine_root(cfg)
        if not root.is_dir():
            return {"ok": False, "error": f"{root} not mounted", "buckets": []}
        try:
            with os.scandir(root) as it:
                tops = [
                    e for e in it
                    if e.is_dir(follow_symlinks=False)
                    and domain.resolve_under(root, Path(e.path)) is not None
                ]
        except OSError as exc:
            return {"ok": False, "error": str(exc), "buckets": []}
        tops.sort(key=lambda e: e.name, reverse=True)
        buckets, total = [], 0
        for top in tops[:40]:
            reasons = []
            try:
                with os.scandir(top.path) as it_top:
                    children = [
                        c for c in it_top
                        if c.is_dir(follow_symlinks=False)
                        and domain.resolve_under(root, Path(c.path)) is not None
                    ]
            except OSError:
                children = []
            for child in sorted(children, key=lambda c: c.name):
                n, capped = _count(child.path)
                reasons.append({"name": child.name, "count": n, "capped": capped})
                total += n
            own = 0
            if not children:
                own, _ = _count(top.path)
                total += own
            try:
                top_mtime = top.stat().st_mtime
            except OSError:
                continue
            buckets.append({
                "name": top.name, "reasons": reasons,
                "total": sum(r["count"] for r in reasons) + own,
                "mtime": top_mtime,
                "is_date": bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", top.name)),
            })
        by_reason: dict[str, int] = {}
        for b in buckets:
            for r in b["reasons"]:
                by_reason[r["name"]] = by_reason.get(r["name"], 0) + r["count"]
        return {
            "ok": True, "buckets": buckets, "total": total,
            "by_reason": by_reason, "path": str(root),
            "all_buckets": len(tops),
        }
    return cache.get("quarantine_tree", ttl, produce)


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
