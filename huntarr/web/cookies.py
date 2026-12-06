"""The session cookie: reading its token from a Cookie header, and the
Set-Cookie values that set and clear it. String-level only.

Layer 5 — imports nothing from huntarr.
"""
from __future__ import annotations

SESSION_COOKIE = "huntarr_session"
_LEGACY_SESSION_COOKIE = "hunter_session"  # its name before the rename, still honoured


def _parse_cookies(header: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k:
            out[k] = v
    return out


def session_token(cookie_header: str) -> str:
    """The session token a Cookie header carries, under SESSION_COOKIE or
    its pre-rename name; "" if none."""
    cookies = _parse_cookies(cookie_header)
    return cookies.get(SESSION_COOKIE, "") or cookies.get(_LEGACY_SESSION_COOKIE, "")


def session_cookie(
    token: str, max_age: int | None, *, secure: bool = False
) -> str:
    base = f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax"
    if secure:
        base += "; Secure"
    if max_age is not None:
        base += f"; Max-Age={int(max_age)}"
    return base


def clear_cookie(*, secure: bool = False) -> str:
    base = f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
    if secure:
        base += "; Secure"
    return base


__all__ = [
    "clear_cookie",
    "session_cookie",
    "session_token",
]
