"""Web security headers, path redaction, CSRF/token/session authorization (Layer 5)."""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from huntarr import auth as authmod
from huntarr.auth import Auth, Principal
from huntarr.config import HuntarrConfig
from huntarr.throttle import Throttle
from huntarr.web import cookies
from huntarr.web.context import Ctx, Response
from huntarr.web.identity import RequestIdentity, same_origin
from huntarr.web.router import Perm

_CSRF_CHECKED_PUBLIC = ("/api/auth/login", "/api/auth/setup")
_MUST_CHANGE_ALLOW = frozenset({
    "/api/auth/me",
    "/api/auth/password",
    "/api/auth/logout",
})
# Only calendar feeds and browser-initiated file downloads may authenticate via ?token=
_QUERY_TOKEN_PATHS = frozenset({
    "/calendar.ics",
    "/api/downloads/file",
    "/api/dl/track",
})
_TOKEN_REDACT_RE = re.compile(r"([?&]token=)[^&\s]*", re.IGNORECASE)

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data: https:; "
        "style-src 'self' 'unsafe-inline'; "
        "frame-ancestors 'none'; base-uri 'self'"
    ),
}


def sanitize_path(raw: str) -> str:
    """Redact ``?token=`` / ``&token=`` query parameters before logging."""
    return _TOKEN_REDACT_RE.sub(r"\1***", raw or "")


class AuthGuard:
    """Request authentication, role/password-change authorization, and CSRF guard."""

    @staticmethod
    def token_supplied(
        headers: Any, method: str, path: str, query: dict[str, list[str]]
    ) -> str:
        supplied = (
            headers.get("X-Huntarr-Token", "")
            or headers.get("X-Hunter-Token", "")
        )
        if supplied:
            return supplied
        if method in ("GET", "HEAD") and path in _QUERY_TOKEN_PATHS:
            return query.get("token", [""])[0]
        return ""

    @staticmethod
    def refusal(
        headers: Any,
        method: str,
        path: str,
        perm: Perm,
        who: RequestIdentity,
        session: str,
        user: Principal | None,
        auth: Auth,
    ) -> tuple[Response | None, str]:
        """The refusal of *user*'s request, if any, and the reason it is counted
        under ("" when it is not counted). *session* is the session cookie's
        token ("" if none)."""
        action = f"{method} {path}"
        if method == "POST" and (
            (user is not None and user.via == "cookie") or path in _CSRF_CHECKED_PUBLIC
        ):
            allow_absent = user is None and not session and path in _CSRF_CHECKED_PUBLIC
            if not same_origin(headers, who, allow_absent=allow_absent):
                reason = "cross-origin refused" if user is None else f"{action} cross-origin refused"
                return Ctx.error(403, "cross-origin request refused"), reason
        if perm.is_public:
            return None, ""
        if auth.setup_required:
            return Ctx.json(401, {"error": "setup required", "setup_required": True}), ""
        if user is None:
            return Ctx.json(401, {"error": "sign in required", "setup_required": False}), ""
        if not user.can(perm.role):
            return Ctx.error(
                403,
                f"this action needs the {perm.role} role (you are {user.role})",
                role=user.role,
                needs=perm.role,
            ), f"{action} needs {perm.role}"
        if user.must_change_pw and path not in _MUST_CHANGE_ALLOW:
            return Ctx.error(403, "password change required", must_change_pw=True), ""
        return None, ""

    @classmethod
    def authorize(
        cls,
        cfg: HuntarrConfig,
        headers: Any,
        method: str,
        path: str,
        query: dict[str, list[str]],
        perm: Perm,
        who: RequestIdentity,
        *,
        throttle: Throttle,
        note_refusal_fn: Callable[[HuntarrConfig, str, Principal | None], None],
    ) -> tuple[Principal | None, Response | None]:
        """Authenticate and authorize a request, recording tallied refusals."""
        tok = cls.token_supplied(headers, method, path, query)
        matched = False
        if tok:
            matched, locked = throttle.verify_ui_token(who.client_ip, tok, cfg.ui_token)
            if locked:
                note_refusal_fn(cfg, "ui-token 429", None)
                return None, Ctx.error(429, "too many invalid token attempts")
        session = cookies.session_token(headers.get("Cookie", ""))
        with Auth(cfg.state_db, session_lifetime=cfg.session_lifetime) as auth:
            if tok:
                user = authmod.token_principal() if matched else None
            else:
                user = auth.principal_for_token(session, ip=who.client_ip) if session else None
            refusal, tallied = cls.refusal(
                headers, method, path, perm, who, session, user, auth
            )
        if tallied:
            note_refusal_fn(cfg, tallied, user)
        return user, refusal


__all__ = [
    "SECURITY_HEADERS",
    "_CSRF_CHECKED_PUBLIC",
    "_MUST_CHANGE_ALLOW",
    "_QUERY_TOKEN_PATHS",
    "AuthGuard",
    "sanitize_path",
]
