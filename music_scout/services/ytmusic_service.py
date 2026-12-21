"""YouTube Music Tier-3 fallback domain rules and grab preparation (Layer 4)."""
from __future__ import annotations

import re
from typing import Any

from music_scout.clients.ytmusic import ytdlp
from music_scout.core.config import MusicScoutConfig
from music_scout.data.state import MusicScoutState
from music_scout.services.jobs.manager import Jobs, music_scout_argv

_PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")


class YTMusicValidationError(Exception):
    """Raised for invalid YouTube Music grab arguments (HTTP 400)."""


class YTMusicPreconditionError(Exception):
    """Raised when prerequisites (drop dir or yt-dlp) are unavailable."""

    def __init__(self, status: int, message: str) -> None:
        self.status = status
        super().__init__(message)


def ytmusic_grab(
    cfg: MusicScoutConfig,
    *,
    ids: list[int],
    playlist_id: str = "",
    jobs_runner: Jobs | None = None,
) -> tuple[dict[str, Any], int]:
    """Validate wants against lossy-upgrade rules and enqueue ``yt-grab`` job."""
    if not cfg.ytmusic_configured:
        raise YTMusicPreconditionError(
            409,
            "MUSIC_SCOUT_YTMUSIC_DROP_DIR is not configured or not mounted in this container",
        )
    if not ytdlp.ytdlp_available():
        raise YTMusicPreconditionError(503, "yt-dlp is not available in this container")

    clean_ids = [i for i in ids if isinstance(i, int) and not isinstance(i, bool) and i > 0]
    if not clean_ids:
        raise YTMusicValidationError("want id or ids[] required")

    if playlist_id:
        if len(clean_ids) > 1:
            raise YTMusicValidationError("playlist_id can only be passed for a single want")
        if not _PLAYLIST_ID_RE.match(playlist_id):
            raise YTMusicValidationError("invalid playlist_id")

    # Refuse lossless upgrades upfront so the job isn't wasted.
    with MusicScoutState(cfg.state_db) as st:
        valid_ids: list[int] = []
        skipped_upgrades = 0
        for wid in clean_ids:
            want = st.wants.get_want(wid)
            if not want:
                continue
            if want.lossless_only:
                skipped_upgrades += 1
                continue
            valid_ids.append(wid)

    if not valid_ids:
        msg = (
            "lossless upgrade wants cannot use YouTube Music"
            if skipped_upgrades
            else "no matching wants found"
        )
        raise YTMusicValidationError(msg)

    argv = ["yt-grab", *[str(i) for i in valid_ids]]
    if playlist_id:
        argv += ["--playlist-id", playlist_id]
    title = (
        f"YouTube Music grab · want #{valid_ids[0]}"
        if len(valid_ids) == 1
        else f"YouTube Music grab · {len(valid_ids)} wants"
    )
    runner = jobs_runner if jobs_runner is not None else Jobs(cfg)
    res = runner.start_local(
        kind="music_scout",
        title=title,
        argv=music_scout_argv(*argv),
        mode="run",
        exclusive="ytmusic-grab",
    )
    if res.get("ok"):
        res["queued"] = len(valid_ids)
        res["skipped_upgrades"] = skipped_upgrades
    return res, (200 if res.get("ok") else 409)


__all__ = [
    "YTMusicPreconditionError",
    "YTMusicValidationError",
    "ytmusic_grab",
]
