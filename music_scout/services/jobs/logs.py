"""Job log tailing, heuristic progress parsing, and local log retention.

Layer 4 helper extracted from ``music_scout.jobs``.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from music_scout.core.domain import tail_file

_LOG_KEEP_DAYS = 14

_PROGRESS_RES = (
    re.compile(r"\[(\d+)/(\d+)\]"),
    re.compile(r"\b(\d+)\s*/\s*(\d+)\b(?!\s*[km]?b)", re.IGNORECASE),
    re.compile(r"\b(\d{1,3}(?:\.\d)?)\s*%"),
)


def parse_progress(text: str) -> dict:
    """Best-effort {pct, done, total, last} from a log tail."""
    out: dict = {"pct": None, "done": None, "total": None, "last": ""}
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return out
    out["last"] = lines[-1][-240:]
    for ln in reversed(lines[-40:]):
        if ln.startswith("exit=") or ln.startswith("#"):
            continue
        m = _PROGRESS_RES[0].search(ln) or _PROGRESS_RES[1].search(ln)
        if m:
            done, total = int(m.group(1)), int(m.group(2))
            if 0 < total < 10_000_000 and done <= total:
                out.update(done=done, total=total, pct=round(100.0 * done / total, 1))
                return out
        m = _PROGRESS_RES[2].search(ln)
        if m:
            pct = float(m.group(1))
            if 0 <= pct <= 100:
                out["pct"] = pct
                return out
    return out


class JobLogStore:
    """Log tailing, exit-footer parsing, and retention for Music Scout job logs."""

    def __init__(self, local_log_dir: Path, *, keep_days: int = _LOG_KEEP_DAYS) -> None:
        self.local_log_dir = local_log_dir
        self.keep_days = keep_days

    @staticmethod
    def exit_from_log(path: str) -> int | None:
        tail = tail_file(path, lines=3)
        for line in reversed(tail.splitlines()):
            if line.startswith("exit="):
                try:
                    return int(line[5:].strip())
                except ValueError:
                    return None
        return None

    @staticmethod
    def tail_job(job: dict, *, lines: int = 200) -> dict:
        text = "" if job["status"] == "queued" else tail_file(job["log"], lines=lines)
        return {"job": job, "text": text, "progress": parse_progress(text)}

    def prune_logs(self, *, now: float | None = None) -> int:
        """Prune old writable local job logs (never touch ro beets logs)."""
        n = 0
        cur_now = time.time() if now is None else now
        cutoff = cur_now - self.keep_days * 86_400
        try:
            entries = list(self.local_log_dir.iterdir())
        except OSError:
            return 0
        for p in entries:
            if p.suffix != ".log":
                continue
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
                    n += 1
            except OSError:
                continue
        return n


__all__ = ["JobLogStore", "parse_progress"]
