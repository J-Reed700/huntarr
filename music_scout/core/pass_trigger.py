"""Coalesced "run a pass now" requests from the UI to the scheduler.

Layer 0 — stdlib only. A request is a durable marker file in the state dir:
any number of requests before the scheduler looks collapse into one, and a
request survives a restart. The scheduler is the only pass spawner; it
consumes the marker as it starts a pass that can serve it, and requests
again when that pass could not run.
"""
from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger("music_scout.pass_trigger")

MARKER = "pass_requested"


def request(state_dir: Path) -> bool:
    """Ask for a pass; False (logged) if the marker cannot be written."""
    try:
        (Path(state_dir) / MARKER).touch()
    except OSError as exc:
        log.warning("pass request not recorded: %s", exc)
        return False
    return True


def pending(state_dir: Path) -> bool:
    """True while a request is waiting (does not take it)."""
    return (Path(state_dir) / MARKER).exists()


def consume(state_dir: Path) -> bool:
    """Take the pending request, if any: True when one was waiting."""
    try:
        (Path(state_dir) / MARKER).unlink()
    except FileNotFoundError:
        return False
    except OSError as exc:
        log.warning("pass request not consumed: %s", exc)
        return False
    return True


__all__ = ["MARKER", "consume", "pending", "request"]
