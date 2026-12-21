"""A stand-in config for building a service client in a test."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any


def client_cfg(**fields: Any) -> Any:
    """The fields a service client reads from its config: the User-Agent's
    app name and contact, and Spotify's proxy. No contact and no proxy unless
    *fields* say otherwise."""
    return SimpleNamespace(**{"app_name": "MusicScout", "user_agent_contact": "", "spotify_proxy": "", **fields})
