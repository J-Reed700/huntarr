"""Atomic, tagged YouTube Music album download through yt-dlp.

Layer 3 — imports Layer 0-1 only (config, domain, lock) and the ytmusic modules.

Unlocks 256 kbps AAC (format 141, native `.m4a`, zero re-encode) when signed
into YouTube Premium, falling back to 160 kbps Opus (251) or 128 kbps AAC
(140) on free accounts. Stages downloads inside a dot-prefixed temp folder
inside `ytmusic_drop_dir` and atomically renames into place only after all
tracks finish, so external beets watchers never see half-downloaded folders.
"""
from __future__ import annotations

import os
import re
import secrets
import subprocess
import time
from contextlib import ExitStack, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from music_scout.clients.ytmusic import ytdlp
from music_scout.clients.ytmusic.account import read_probe_cache
from music_scout.clients.ytmusic.errors import (
    YtMusicDeferred,
    YtMusicError,
    YtMusicUnavailable,
)
from music_scout.clients.ytmusic.search import YtAlbumCandidate
from music_scout.core import domain, lock
from music_scout.core.config import MusicScoutConfig

# The longest one album download may run (the yt-dlp timeout).
MAX_DOWNLOAD_SECONDS = 900

_SAFE_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')

# A pass-driven download must end this long before the pass deadline so the
# rest of the pass (sync, artist watch, mirror) still runs.
_DEADLINE_MARGIN_S = 60.0
_STAGING_PREFIX = ".music_scout_yt_"


@dataclass(frozen=True)
class YtGrabResult:
    playlist_id: str
    artist: str
    album: str
    dir_path: str
    track_count: int
    files: tuple[str, ...]
    premium_audio: bool
    format_note: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _safe_folder_component(text: str, fallback: str) -> str:
    """*text* made safe as part of a folder name, at most 90 UTF-8 bytes so
    the whole name stays under the usual 255-byte NAME_MAX."""
    cleaned = _SAFE_NAME_RE.sub(" ", (text or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned.encode()[:90].decode(errors="ignore") if cleaned else fallback


def _download_timeout_s(track_count: int) -> float:
    """yt-dlp's own time limit for an album: 45 s a track, from 3 minutes up to
    ``MAX_DOWNLOAD_SECONDS``."""
    return float(min(MAX_DOWNLOAD_SECONDS, max(180, max(track_count, 1) * 45)))


def _validate_download_env(cfg: MusicScoutConfig) -> Path:
    """Verify yt-dlp and the drop directory are usable before staging a download."""
    if not ytdlp.ytdlp_available():
        raise YtMusicUnavailable("yt-dlp is not installed in this container")
    drop = cfg.ytmusic_drop_dir
    if drop is None or not drop.is_dir():
        raise YtMusicUnavailable(
            "MUSIC_SCOUT_YTMUSIC_DROP_DIR is not configured or not mounted — "
            "mount your beets incoming downloads folder to enable YouTube Music grabs"
        )
    if not os.access(str(drop), os.W_OK):
        raise YtMusicUnavailable(f"drop directory {drop} is not writable")
    return drop


def _target_album_dir(drop: Path, artist: str, album: str, year: int | None) -> Path:
    year_tag = f" ({year})" if year else ""
    folder_name = (
        f"{_safe_folder_component(artist, 'Artist')}"
        f" - {_safe_folder_component(album, 'Album')}{year_tag} [YTMusic]"
    )
    final_dir = drop / folder_name
    if final_dir.exists():
        final_dir = drop / f"{folder_name}_{secrets.token_hex(2)}"
    return final_dir


def _compute_download_timeout(track_count: int, deadline: float | None) -> tuple[float, bool]:
    timeout_s = _download_timeout_s(track_count)
    if deadline is None:
        return timeout_s, False
    budget = deadline - time.time() - _DEADLINE_MARGIN_S
    if budget <= 0:
        raise YtMusicDeferred("too close to the pass deadline to start a YouTube Music download")
    if budget < timeout_s:
        return budget, True
    return timeout_s, False


def _build_ytdlp_args(staging: Path, url: str, sleep_seconds: float) -> list[str]:
    # Prefer 141 (YouTube Premium 256k AAC native m4a) -> 251 (160k Opus) -> 140 (128k AAC) -> bestaudio.
    # Extract audio with `--audio-format best` so native m4a/opus are kept without lossy transcoding!
    args = [
        "-f", "141/251/140/bestaudio[ext=m4a]/bestaudio",
        "--extract-audio",
        "--audio-format", "best",
        "--embed-metadata",
        "--embed-thumbnail",
        "--convert-thumbnails", "jpg",
        "--parse-metadata", "playlist_index:%(track_number)s",
        "--print", "after_move:%(format_id)s\t%(abr)s\t%(ext)s\t%(filepath)s",
        "--no-overwrites",
        "--yes-playlist",
        "-o", str(staging / "%(playlist_index)02d - %(title).120B.%(ext)s"),
    ]
    sleep_s = max(0.0, float(sleep_seconds))
    if sleep_s > 0:
        args.extend(["--sleep-interval", f"{sleep_s:.1f}", "--max-sleep-interval", f"{sleep_s + 2.0:.1f}"])
    args.append(url)
    return args


def _parse_format_summary(stdout: str | None) -> tuple[bool, str]:
    """Parse format lines emitted by ``--print after_move:...``."""
    fmt_ids: set[str] = set()
    exts: set[str] = set()
    for line in (stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) >= 4:
            fmt_ids.add(parts[0].strip())
            exts.add(parts[2].strip())
    premium = "141" in fmt_ids
    fmt_note = (
        "256k AAC (Premium format 141)"
        if premium
        else f"formats={','.join(sorted(fmt_ids)) or ','.join(sorted(exts)) or 'bestaudio'}"
    )
    return premium, fmt_note


def _run_staged_ytdlp(
    cfg: MusicScoutConfig,
    args: list[str],
    *,
    timeout_s: float,
    capped: bool,
) -> subprocess.CompletedProcess[str]:
    try:
        return ytdlp.run_ytdlp(cfg, args, timeout=timeout_s, die_with_parent=True)
    except subprocess.TimeoutExpired as exc:
        if capped:
            raise YtMusicDeferred(
                f"yt-dlp stopped after {timeout_s:.0f}s to honour the pass deadline"
            ) from exc
        raise YtMusicError(f"yt-dlp timed out after {timeout_s:.0f}s") from exc
    except (FileNotFoundError, PermissionError) as exc:
        raise YtMusicUnavailable(f"could not run yt-dlp: {exc}") from exc
    except OSError as exc:
        raise YtMusicDeferred(f"could not run yt-dlp: {exc}") from exc


def download_album(
    cfg: MusicScoutConfig,
    candidate: YtAlbumCandidate,
    *,
    artist_override: str | None = None,
    album_override: str | None = None,
    dry_run: bool = False,
    deadline: float | None = None,
) -> YtGrabResult:
    """Download a verified YouTube Music album/single into `cfg.ytmusic_drop_dir` atomically.

    Downloads into a dot-prefixed temp folder first so external beets watchers
    cannot pick up half-finished albums; renames into place once complete.
    With a pass *deadline* (epoch seconds) the download is capped to end
    ``_DEADLINE_MARGIN_S`` before it; a cut-short or never-started download
    raises ``YtMusicDeferred``, as does a local failure before the download
    (no staging folder, yt-dlp cannot start). ``YtMusicUnavailable`` (a
    deferral) means no download can work until the setup is fixed. A local
    failure after the download is a ``YtMusicError``, so the album is not
    downloaded again on every pass.
    """
    drop = _validate_download_env(cfg)
    eff_artist = (artist_override or candidate.artist or "Unknown Artist").strip()
    eff_album = (album_override or candidate.title or "Unknown Album").strip()
    final_dir = _target_album_dir(drop, eff_artist, eff_album, candidate.year)

    if dry_run:
        return YtGrabResult(
            playlist_id=candidate.playlist_id,
            artist=eff_artist,
            album=eff_album,
            dir_path=str(final_dir),
            track_count=candidate.track_count,
            files=(),
            premium_audio=bool((read_probe_cache(cfg) or {}).get("premium")),
            format_note="dry-run",
        )

    timeout_s, capped = _compute_download_timeout(candidate.track_count, deadline)
    ytdlp.sweep_orphans(drop, f"{_STAGING_PREFIX}*")
    staging_folder = ExitStack()
    try:
        staging = staging_folder.enter_context(ytdlp.run_folder(drop, _STAGING_PREFIX, mode=0o777))
    except (OSError, lock.LockBusy) as exc:
        raise YtMusicDeferred(f"could not create a staging folder in {drop}: {exc}") from exc

    args = _build_ytdlp_args(staging, candidate.url, cfg.ytmusic_sleep_seconds)
    try:
        proc = _run_staged_ytdlp(cfg, args, timeout_s=timeout_s, capped=capped)
        audio_files = sorted(
            p.name
            for p in staging.iterdir()
            if p.is_file() and p.suffix.lower() in domain.AUDIO_EXTENSIONS
        )
        if proc.returncode != 0 and not audio_files:
            err_lines = (proc.stderr or proc.stdout or "yt-dlp failed").strip().splitlines()
            raise YtMusicError(err_lines[-1][:260] if err_lines else "yt-dlp download failed")
        if not audio_files:
            raise YtMusicError("yt-dlp finished with zero audio files")
        # The same rule reconcile uses to call an album owned: a download
        # below it would land in the library and never count as owned. A
        # non-zero exit with enough tracks means some were unavailable.
        if candidate.track_count and len(audio_files) / candidate.track_count < cfg.owned_coverage:
            raise YtMusicError(
                f"incomplete YouTube Music download ({len(audio_files)}/{candidate.track_count} tracks)"
            )

        premium, fmt_note = _parse_format_summary(proc.stdout)
        # Drop the run lock before the rename, so a process killed in between
        # never leaves it in the album folder. The unlink refreshes the staging
        # folder's mtime, so the sweep's age guard covers the moment it is
        # unlocked.
        with suppress(OSError):
            (staging / ytdlp.RUN_LOCK).unlink()
        # Atomically expose the finished album folder to beets' watcher
        os.replace(str(staging), str(final_dir))
        return YtGrabResult(
            playlist_id=candidate.playlist_id,
            artist=eff_artist,
            album=eff_album,
            dir_path=str(final_dir),
            track_count=len(audio_files),
            files=tuple(audio_files),
            premium_audio=premium,
            format_note=fmt_note,
        )
    except OSError as exc:
        raise YtMusicError(f"could not finish the downloaded album locally: {exc}") from exc
    finally:
        staging_folder.close()
