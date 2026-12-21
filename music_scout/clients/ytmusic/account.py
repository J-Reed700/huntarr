"""YouTube Music account: the Premium probe, its cache, and the status the
Settings UI shows.

Layer 3 — imports Layer 0-1 only (config, domain) and the ytmusic modules.

Probes whether the signed-in account unlocks 256 kbps AAC (format 141,
YouTube Premium) or only the free 160 kbps Opus (251) / 128 kbps AAC (140).
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from music_scout.clients.ytmusic import ytdlp
from music_scout.clients.ytmusic.cookies import cookies_status
from music_scout.clients.ytmusic.errors import YtMusicError
from music_scout.core import domain
from music_scout.core.config import MusicScoutConfig

# Reliable, always-available official YouTube Music audio track used ONLY for
# read-only format-availability probing (detects whether Premium format 141 is unlocked).
_PROBE_TRACK_URL = "https://music.youtube.com/watch?v=dQw4w9WgXcQ"


def probe_cache_path(cfg: MusicScoutConfig) -> Path:
    return cfg.state_dir / "yt_probe.json"


def read_probe_cache(cfg: MusicScoutConfig) -> dict[str, Any] | None:
    p = probe_cache_path(cfg)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _probe_fail(cfg: MusicScoutConfig, error: str, signed_in: bool) -> dict[str, Any]:
    res = {
        "ok": False,
        "premium": False,
        "max_audio": None,
        "best_format_id": None,
        "error": error,
        "checked_ts": int(time.time()),
        "signed_in": signed_in,
    }
    domain.atomic_write_json(probe_cache_path(cfg), res)
    return res


def probe_account(cfg: MusicScoutConfig, *, test_url: str = _PROBE_TRACK_URL) -> dict[str, Any]:
    """Verify yt-dlp connectivity and whether YouTube Premium 256k AAC (format 141) is unlocked."""
    c_stat = cookies_status(cfg.ytmusic_cookies_file)
    signed_in = bool(c_stat["connected"])
    if not ytdlp.ytdlp_available():
        return _probe_fail(cfg, "yt-dlp binary is not installed in this container", signed_in)

    args = [
        "--dump-single-json",
        "--no-download",
        "--no-playlist",
        test_url,
    ]
    try:
        # Runs inside PID 1 (the web UI).
        proc = ytdlp.run_ytdlp(cfg, args, timeout=45, die_with_parent=False)
    except subprocess.TimeoutExpired:
        return _probe_fail(cfg, "yt-dlp probe timed out (45s)", signed_in)
    except OSError as exc:
        return _probe_fail(cfg, f"could not run yt-dlp: {exc}", signed_in)

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "yt-dlp probe failed").strip().splitlines()
        msg = err[-1][:240] if err else "yt-dlp probe failed"
        return _probe_fail(cfg, msg, signed_in)

    try:
        info = json.loads(proc.stdout)
    except ValueError as exc:
        raise YtMusicError(f"yt-dlp returned invalid JSON: {exc}") from exc

    formats = info.get("formats") or []
    audio_only = [
        f
        for f in formats
        if (f.get("vcodec") in (None, "none")) and (f.get("acodec") not in (None, "none"))
    ]
    has_141 = any(
        str(f.get("format_id") or "") == "141"
        or (str(f.get("ext") or "") == "m4a" and float(f.get("abr") or 0) >= 240.0)
        for f in audio_only
    )
    best = max(
        audio_only,
        key=lambda f: (
            1 if str(f.get("format_id") or "") == "141" else 0,
            float(f.get("abr") or f.get("tbr") or 0),
        ),
        default=None,
    )
    if has_141:
        max_audio = "256 kbps AAC (YouTube Premium · format 141)"
        best_id = "141"
    elif best:
        abr = round(float(best.get("abr") or best.get("tbr") or 0))
        ext = best.get("ext") or best.get("acodec") or "audio"
        best_id = str(best.get("format_id") or "")
        max_audio = f"{abr} kbps {ext} (free tier · format {best_id})"
    else:
        max_audio = "unknown"
        best_id = None

    res = {
        "ok": True,
        "premium": has_141,
        "max_audio": max_audio,
        "best_format_id": best_id,
        "error": None,
        "checked_ts": int(time.time()),
        "signed_in": c_stat["connected"],
    }
    domain.atomic_write_json(probe_cache_path(cfg), res)
    return res


def status_summary(cfg: MusicScoutConfig) -> dict[str, Any]:
    """Full sanitized YouTube Music status for Settings UI and /api/ytmusic/status."""
    c_stat = cookies_status(cfg.ytmusic_cookies_file)
    probe = read_probe_cache(cfg)
    drop = cfg.ytmusic_drop_dir
    drop_writable = bool(drop and drop.is_dir() and os.access(str(drop), os.W_OK))
    return {
        "enabled": cfg.ytmusic_fallback,
        "configured": cfg.ytmusic_configured,
        "ytdlp_available": ytdlp.ytdlp_available(),
        "drop_dir": str(drop) if drop else "",
        "drop_dir_writable": drop_writable,
        "after_misses": cfg.ytmusic_after_misses,
        "max_per_pass": cfg.ytmusic_max_per_pass,
        "proxy_configured": bool(cfg.ytmusic_proxy),
        "cookies": c_stat,
        "probe": probe,
    }
