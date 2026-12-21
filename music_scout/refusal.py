"""Service refusals: how a service turns a request down without speaking HTTP.

A service raises ``Refused`` with the kind of refusal and a message for the
user; the web layer maps the kind to a status and the detail into the body.

Layer 0 — imports stdlib only.
"""
from __future__ import annotations

import enum
from typing import Any


class Refusal(enum.Enum):
    """Why a request was turned down."""
    INVALID = "invalid"                  # it asks for something the rules do not allow
    NOT_FOUND = "not_found"              # what it names does not exist
    CONFLICT = "conflict"                # the current state forbids it
    UNAUTHENTICATED = "unauthenticated"  # who is asking is not proven
    DENIED = "denied"                    # the asker may not do it
    OVER_QUOTA = "over_quota"            # the asker has used up an allowance; wait
    TOO_LARGE = "too_large"              # it asks for more than one request may hold
    NO_SPACE = "no_space"                # there is no room to store what it makes
    UNAVAILABLE = "unavailable"          # something it needs is busy or missing now
    UNSUPPORTED = "unsupported"          # the active backend does not support this action
    UPSTREAM_FAILED = "upstream_failed"  # a service it relies on failed


class Refused(Exception):
    """A request a service turned down. The message is for the user;
    *detail* holds whatever else the caller should show with it."""

    def __init__(self, kind: Refusal, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.kind = kind
        self.detail = detail


__all__ = ["Refusal", "Refused"]
