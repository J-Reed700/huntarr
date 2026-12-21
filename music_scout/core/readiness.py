"""Filesystem-probing integration readiness helpers decoupled from pure config.

Layer 0 — inspects ``token_file``, ``docker_sock``, and ``ytmusic_drop_dir`` on
behalf of ``MusicScoutConfig`` and upper layers without adding FS I/O to config
data classes themselves.
"""
from __future__ import annotations

import os
from typing import Any

from music_scout.core import domain


def grant_owner(token: dict[str, Any], active_client_id: str) -> str:
    """Return the Spotify app client_id owning *token*, falling back to active."""
    owner = token.get("client_id")
    return owner if isinstance(owner, str) and owner else active_client_id


def beets_console_available(cfg: Any) -> bool:
    """True when the Docker socket path configured on *cfg* exists."""
    return os.path.exists(cfg.docker_sock)


def spotify_configured(cfg: Any) -> bool:
    """True when Spotify sync can run via a stored ``sp_dc`` cookie."""
    return bool(domain.read_json_dict(cfg.token_file).get("sp_dc"))


def spotify_api_ready(cfg: Any) -> bool:
    """True when the Spotify Web API can be called (cookie or app + refresh token)."""
    state = domain.read_json_dict(cfg.token_file)
    if state.get("sp_dc"):
        return True
    return bool(
        state.get("refresh_token")
        and cfg.spotify_client_id
        and cfg.spotify_client_secret
        and grant_owner(state, cfg.spotify_client_id) == cfg.spotify_client_id
    )


def spotify_readiness(cfg: Any) -> dict[str, bool]:
    """Return ``{"sync_ready": ..., "api_ready": ...}`` for API status views."""
    return {
        "sync_ready": spotify_configured(cfg),
        "api_ready": spotify_api_ready(cfg),
    }


def ytmusic_configured(cfg: Any) -> bool:
    """True when the optional YouTube Music drop directory exists."""
    return cfg.ytmusic_drop_dir is not None and cfg.ytmusic_drop_dir.is_dir()


__all__ = [
    "beets_console_available",
    "grant_owner",
    "spotify_api_ready",
    "spotify_configured",
    "spotify_readiness",
    "ytmusic_configured",
]
