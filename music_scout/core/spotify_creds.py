"""The Spotify credential files: the app pair saved in the UI
(``spotify_app.json``) and the token file (``spotify_token.json``: sp_dc
cookie, OAuth refresh token and the app it was issued to). Every write holds
the token file's locks, so web UI and CLI/pass writes never clobber each
other; both files are written ``0o600``.

Layer 0 — imports Layer 0 only (config, domain, lock).
"""
from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from music_scout.core import lock
from music_scout.core.config import (
    SPOTIFY_APP_FILE,
    MusicScoutConfig,
    clear_config_cache,
    env_spotify_app,
    grant_owner,
    read_spotify_app,
)
from music_scout.core.domain import atomic_write_json, read_json_dict

# The Spotify token file's in-process lock, used for nothing else: an OAuth
# refresh holds it across a network call (refreshing_spotify_grant).
_TOKEN_LOCK = threading.Lock()


@contextmanager
def _token_file_lock(token_path: Path) -> Iterator[None]:
    """The in-process and cross-process locks every write to the Spotify
    token file holds, so web UI and CLI/pass writes never clobber each other."""
    with _TOKEN_LOCK, lock.hold(token_path.parent / f".{token_path.name}.lock", blocking=True):
        yield


def _hand_grant_to(token_file: Path, client_id: str) -> None:
    """Drop the stored OAuth refresh token if it records an app other than
    *client_id*, the app pair about to become active: Spotify refreshes a
    token only for the app that obtained it. A token that records no app
    stays (see ``config.grant_owner``), and so does the sp_dc cookie, which belongs
    to no app. Caller holds ``_token_file_lock``."""
    token = read_json_dict(token_file)
    if not token.get("refresh_token") or grant_owner(token, client_id) == client_id:
        return
    rest = {k: v for k, v in token.items() if k not in ("refresh_token", "client_id")}
    if rest:
        atomic_write_json(token_file, rest, mode=0o600, indent=2)
    else:
        token_file.unlink(missing_ok=True)


def save_spotify_app(
    cfg: MusicScoutConfig,
    client_id: str,
    client_secret: str,
) -> None:
    """Atomically persist ``spotify_app.json`` with ``0o600`` permissions,
    dropping a stored OAuth refresh token recorded for another app."""
    cid = (client_id or "").strip()
    sec = (client_secret or "").strip()
    if not cid or not sec:
        raise ValueError("client_id and client_secret must be non-empty")
    target = cfg.state_dir / SPOTIFY_APP_FILE
    with _token_file_lock(cfg.token_file):
        _hand_grant_to(cfg.token_file, cid)
        atomic_write_json(
            target,
            {"client_id": cid, "client_secret": sec},
            mode=0o600,
            indent=2,
        )
        clear_config_cache()


def delete_spotify_app(cfg: MusicScoutConfig) -> None:
    """Remove the UI-saved ``spotify_app.json``, so the env pair (if any)
    applies. When a saved pair was in use, a stored OAuth refresh token
    recorded for another app than the env one is dropped."""
    with _token_file_lock(cfg.token_file):
        # The file, not cfg's snapshot, says whether a pair is saved: decided
        # under the lock save_spotify_app also takes.
        if read_spotify_app(cfg.state_dir)[0]:
            _hand_grant_to(cfg.token_file, env_spotify_app()[0])
        with suppress(FileNotFoundError):
            (cfg.state_dir / SPOTIFY_APP_FILE).unlink()
        clear_config_cache()


def save_spotify_token(
    target: Path | MusicScoutConfig,
    updates: dict[str, Any],
) -> dict[str, Any]:
    """Atomically merge-write ``spotify_token.json`` with ``0o600`` permissions
    under a cross-process flock so ``sp_dc`` and ``refresh_token`` never clobber
    each other across web UI and CLI/pass processes."""
    token_path = target.token_file if isinstance(target, MusicScoutConfig) else Path(target)
    with _token_file_lock(token_path):
        current = read_json_dict(token_path)
        merged = {**current, **updates}
        atomic_write_json(token_path, merged, mode=0o600, indent=2)
        clear_config_cache()
        return merged


def save_spotify_grant(
    target: Path | MusicScoutConfig,
    refresh_token: str,
    client_id: str,
) -> dict[str, Any]:
    """Store a newly obtained OAuth refresh token (the exchange, ``Music Scout
    auth``) with the client id of the app it was issued to, the only app
    that can refresh it."""
    return save_spotify_token(target, {"refresh_token": refresh_token, "client_id": client_id})


@contextmanager
def refreshing_spotify_grant(token_file: Path) -> Iterator[Callable[[str, str, str], None]]:
    """Hold the token file's locks across an OAuth refresh: Spotify may rotate
    the refresh token, so a second process refreshing at the same time would
    post the token the first just replaced. Read the token file inside. Yields
    ``record(refreshed, refresh_token, client_id)``, which records what the
    refresh proved (``_record_refreshed_grant``) under the held locks."""
    with _token_file_lock(token_file):
        yield lambda refreshed, refresh_token, client_id: _record_refreshed_grant(
            token_file, refreshed, refresh_token, client_id
        )


def _record_refreshed_grant(token_file: Path, refreshed: str, refresh_token: str, client_id: str) -> None:
    """Record what a successful OAuth refresh of *refreshed* proved: the app
    *client_id* owns it, and Spotify may have rotated it to *refresh_token*.
    Written only while the file still holds *refreshed*, so a token
    disconnected, relinked or dropped meanwhile stays as that writer left it.
    Caller holds ``_token_file_lock``."""
    current = read_json_dict(token_file)
    if current.get("refresh_token") != refreshed:
        return
    if (refresh_token, client_id) == (refreshed, current.get("client_id")):
        return
    atomic_write_json(
        token_file,
        {**current, "refresh_token": refresh_token, "client_id": client_id},
        mode=0o600,
        indent=2,
    )
    clear_config_cache()


def delete_spotify_token(target: Path | MusicScoutConfig) -> None:
    """Remove ``spotify_token.json`` under the same cross-process flock."""
    token_path = target.token_file if isinstance(target, MusicScoutConfig) else Path(target)
    with _token_file_lock(token_path):
        with suppress(FileNotFoundError):
            token_path.unlink()
        clear_config_cache()
