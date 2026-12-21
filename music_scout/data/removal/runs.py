"""Removal runs: the manifests the removal helper leaves in quarantine.

Each run the helper starts journals itself in ``<quarantine>/<PRUNE_SUBDIR>/
<run id>/<MANIFEST_NAME>``; this module lists those runs and reads one in
full, through the helper's own record names. Read-only.

Layer 2.
"""
from __future__ import annotations

from pathlib import Path

from music_scout.core.config import MusicScoutConfig
from music_scout.data.removal.library_remove import (
    MANIFEST_NAME,
    PRUNE_SUBDIR,
    RUN_ID_RE,
    Entry,
    Manifest,
    Result,
    RunPlan,
    load_run,
)


def prune_root(cfg: MusicScoutConfig) -> Path:
    return cfg.quarantine_dir / PRUNE_SUBDIR


def removals(cfg: MusicScoutConfig, limit: int = 60) -> list[dict]:
    root = prune_root(cfg)
    out: list[dict] = []
    if not root.is_dir():
        return out
    try:
        runs = sorted((d for d in root.iterdir() if d.is_dir() and RUN_ID_RE.match(d.name)),
                      key=lambda d: d.name, reverse=True)
    except OSError:
        return out
    for d in runs[:limit]:
        m = load_run(d / MANIFEST_NAME)
        if not m:
            out.append({"id": d.name, "broken": True})
            continue
        out.append(_summary(m))
    return out


def _summary(m: dict) -> dict:
    res = m.get(Manifest.RESULT) or {}
    plan = RunPlan.from_record(m[Manifest.PLAN])
    moved_count = res.get(Result.MOVED)
    if moved_count is None:
        moved_count = sum(1 for e in m.get(Entry.ITEMS, []) if e.get(Entry.DONE))
    # Recorded and not failed, but its row never dropped: the file may be in quarantine.
    unconfirmed = sum(1 for e in m.get(Entry.ITEMS, []) if e.get(Entry.MOVED) and not e.get(Entry.DONE))
    return {
        "id": m.get(Manifest.ID), "job_id": m.get(Manifest.JOB_ID) or "",
        "ts": m.get(Manifest.TS), "requested_by": m.get(Manifest.REQUESTED_BY),
        "reason": m.get(Manifest.REASON), "artists": plan.artists or [],
        "tracks": moved_count,
        "moved_count": moved_count,
        "unconfirmed_moves": unconfirmed,
        "albums": res.get(Result.ALBUMS_REMOVED,
                          sum(1 for a in m.get(Entry.ALBUMS, []) if a.get(Entry.DONE))),
        "bytes": res.get(Result.BYTES, plan.bytes), "errors": len(m.get(Entry.ERRORS, [])),
        "undone_ts": m.get(Manifest.UNDONE_TS),
        "complete": bool(res), "targets": m.get(Manifest.TARGETS),
    }


def removal(cfg: MusicScoutConfig, run_id: str) -> dict | None:
    if not RUN_ID_RE.match(run_id or ""):
        return None
    m = load_run(prune_root(cfg) / run_id / MANIFEST_NAME)
    if not m:
        return None
    s = _summary(m)
    s["items"] = [{"item_id": e.get(Entry.ITEM_ID), "src": e.get(Entry.SRC), "dst": e.get(Entry.DST),
                   "moved": e.get(Entry.MOVED), "error": e.get(Entry.ERROR),
                   "title": (e.get(Entry.ROW) or {}).get("title"),
                   "artist": (e.get(Entry.ROW) or {}).get("artist"),
                   "album": (e.get(Entry.ROW) or {}).get("album")}
                  for e in m.get(Entry.ITEMS, [])[:2000]]
    s["album_rows"] = [{"album_id": a.get(Entry.ALBUM_ID),
                        "artist": (a.get(Entry.ROW) or {}).get("albumartist"),
                        "album": (a.get(Entry.ROW) or {}).get("album"),
                        "year": (a.get(Entry.ROW) or {}).get("year"),
                        "art": bool(a.get(Entry.ART_DST))} for a in m.get(Entry.ALBUMS, [])]
    s["extras"] = len(m.get(Entry.EXTRAS, []))
    s["errors_detail"] = m.get(Entry.ERRORS, [])[:50]
    q_root = cfg.effective_beets_quarantine_root
    s["manifest"] = f"{q_root}/{PRUNE_SUBDIR}/{run_id}/{MANIFEST_NAME}"
    s["run_dir"] = f"{q_root}/{PRUNE_SUBDIR}/{run_id}"
    return s


__all__ = ["prune_root", "removal", "removals"]
