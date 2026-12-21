"""Direct Soulseek discovery browse-and-grab service (Layer 4)."""
from __future__ import annotations

import logging
import sqlite3
from typing import Any

from music_scout.clients import slskd_client
from music_scout.core import domain
from music_scout.core.config import MusicScoutConfig
from music_scout.data.state import MusicScoutState
from music_scout.infra import db

log = logging.getLogger(__name__)


class DiscoverConflictError(Exception):
    """Raised when a browse grab collides with an active or grabbed want."""


def slskd_download(
    cfg: MusicScoutConfig,
    *,
    username: str,
    dir_: str,
    label: str,
    files: list[dict[str, Any]],
) -> dict[str, int]:
    """Claim a tracked browse want, enqueue files on slskd, and record the grab."""

    def enqueue() -> None:
        with slskd_client.SlskdClient(cfg.slskd_url, cfg.slskd_api_key, cfg=cfg) as slskd:
            slskd.enqueue(username, files)

    leaf = domain.dir_leaf(dir_) or "download"
    key = domain.browse_key(username, leaf)
    with MusicScoutState(cfg.state_db) as st:
        with st.transaction():
            st.wants.upsert_want(
                key, label or username, leaf, 0, len(files), "browse", cfg=cfg
            )
            w = st.wants.want_by_key(key)
            if w is not None and w.status == "grabbed":
                raise DiscoverConflictError(
                    f"already grabbed from {w.grabbed_username} — Retry to release it first"
                )
            if w is not None and not st.grabs.claim_grab(
                w.id, username, dir_, from_statuses=(w.status,)
            ):
                raise DiscoverConflictError("want changed meanwhile — reload and try again")

        if w is None:  # blocked artist: downloaded as asked, not tracked
            enqueue()
        else:
            with st.grabs.claim_held(w.id, username, dir_, to_status=w.status):
                enqueue()
        if w is not None:
            st.grabs.record_grab(w.id, username, dir_)
        try:
            st.peers.record_peer_grab(username)
        except sqlite3.OperationalError as exc:
            # Sent already: a busy DB loses only the count; a 503 retry would resend.
            if not db.is_busy(exc):
                raise
            log.warning(
                "browse download from %s sent; peer grab not counted: %s",
                username,
                exc,
            )

    log.info("browse download: %s from %s (%d files)", leaf, username, len(files))
    return {"queued": len(files)}


__all__ = ["DiscoverConflictError", "slskd_download"]
