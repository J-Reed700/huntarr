"""Sign-in, sessions, own account, user management (admin) and the audit trail."""
from __future__ import annotations

from music_scout.core.refusal import Refusal, Refused
from music_scout.data import auth as authmod
from music_scout.data.audit import note_refusal, open_audit_log, summarize_body
from music_scout.web import common, cookies
from music_scout.web.context import Ctx, refusal_status
from music_scout.web.router import get, post

log = common.log


def _raw_pw(ctx: Ctx, key: str = "password") -> str:
    val = ctx.body.get(key)
    if val is None:
        return ""
    if not isinstance(val, str):
        raise Refused(Refusal.INVALID, f"{key} must be a string")
    return val


# ---- session -----------------------------------------------------------------

@get("/api/auth/me", role="public")
def me(ctx: Ctx):
    with ctx.auth() as a:
        setup = a.setup_required
    return ctx.json(
        200,
        {
            "user": ctx.user.public() if ctx.user else None,
            "setup_required": setup,
            "roles": list(authmod.ROLES),
            "token_configured": bool(ctx.cfg.ui_token),
        },
    )


@post("/api/auth/setup", role="public", audit=False)
def setup(ctx: Ctx):
    """First run: create the admin atomically. Refused once any user exists.

    Needs the one-time ``setup_token`` (server log / ``<state>/setup-token``).
    It is read before ``setup_required`` so that a request racing a finished
    setup (token file already gone) still gets 409, never 403.
    """
    setup_token = authmod.SetupToken(ctx.cfg.state_dir)
    token_ok = setup_token.matches(ctx.b("setup_token"))
    with ctx.auth() as a:
        if not a.setup_required:
            return ctx.error(409, "setup already completed")
        if not token_ok:
            return ctx.error(
                403, "invalid setup token — see the server log or <state>/setup-token"
            )
        pw = _raw_pw(ctx, "password")
        u = a.create_first_admin(
            ctx.b("username"), pw, ctx.b("display")
        )
        setup_token.discard()  # the admin exists: the token has done its job
        p, token, max_age = a.authenticate(
            u["username"],
            pw,
            throttle=ctx.throttle,
            ip=ctx.ip,
            ua=ctx.header.get("User-Agent", ""),
            remember=True,
        )
    ctx.record(p, "auth.setup", u["username"], "admin account created")
    log.info("setup complete: admin %s created from %s", u["username"], ctx.ip)
    return ctx.json(
        200,
        {"user": p.public()},
        {"Set-Cookie": cookies.session_cookie(token, max_age, secure=ctx.is_https)},
    )


@post("/api/auth/login", role="public", audit=False)
def login(ctx: Ctx):
    username = ctx.b("username")
    try:
        with ctx.auth() as a:
            if a.setup_required:
                return ctx.json(
                    401, {"error": "setup required", "setup_required": True}
                )
            pw = _raw_pw(ctx, "password")
            p, token, max_age = a.authenticate(
                username,
                pw,
                throttle=ctx.throttle,
                ip=ctx.ip,
                ua=ctx.header.get("User-Agent", ""),
                remember=ctx.bb("remember"),
            )
    except Refused as exc:  # Auth is closed: a row or a closed window opens a connection of its own
        if exc.kind is Refusal.UNAUTHENTICATED:  # a password checked under the throttle: a row each
            ctx.record(None, "auth.login", username[:64], str(exc), ok=False)
        else:  # malformed, throttled or busy, free to repeat: counted
            note_refusal(ctx.cfg.state_db, ctx.refusals,
                         f"auth.login {refusal_status(exc.kind)}")
        raise
    ctx.record(p, "auth.login", p.username, "remember" if ctx.bb("remember") else "")
    return ctx.json(
        200,
        {"user": p.public()},
        {"Set-Cookie": cookies.session_cookie(token, max_age, secure=ctx.is_https)},
    )


@post("/api/auth/logout", role="viewer", audit=False)
def logout(ctx: Ctx):
    if ctx.user and ctx.user.session_id:
        with ctx.auth() as a:
            a.logout(ctx.user.session_id)
        ctx.record(ctx.user, "auth.logout")
    return ctx.json(
        200,
        {"ok": True},
        {"Set-Cookie": cookies.clear_cookie(secure=ctx.is_https)},
    )


@post("/api/auth/logout_all", role="viewer", audit=False)
def logout_all(ctx: Ctx):
    if not ctx.user or ctx.user.via != "cookie":
        return ctx.error(400, "cookie session required")
    with ctx.auth() as a:
        n = a.revoke_all(ctx.user.id, except_session=ctx.user.session_id)
    ctx.record(ctx.user, "auth.logout_all", "", f"{n} sessions revoked")
    return ctx.json(200, {"revoked": n})


@post("/api/auth/password", role="viewer", audit=False)
def password(ctx: Ctx):
    if not ctx.user or ctx.user.via != "cookie":
        return ctx.error(400, "cookie session required")
    try:
        with ctx.auth() as a:
            cur_pw = _raw_pw(ctx, "current")
            new_pw = _raw_pw(ctx, "new")
            a.change_own_password(
                ctx.user.id,
                cur_pw,
                new_pw,
                keep_session=ctx.user.session_id,
                throttle=ctx.throttle,
                ip=ctx.ip,
            )
    except Refused as exc:
        ctx.record(ctx.user, "auth.password", "", str(exc), ok=False)
        raise
    ctx.record(ctx.user, "auth.password", "", "changed")
    return ctx.json(200, {"ok": True})


@get("/api/auth/sessions", role="viewer")
def sessions(ctx: Ctx):
    if not ctx.user or ctx.user.via != "cookie":
        return ctx.json(200, {"sessions": []})
    with ctx.auth() as a:
        return ctx.json(
            200, {"sessions": a.sessions(ctx.user.id, ctx.user.session_id)}
        )


@post("/api/auth/session/revoke", role="viewer", audit=False)
def session_revoke(ctx: Ctx):
    if not ctx.user or ctx.user.via != "cookie":
        return ctx.error(400, "cookie session required")
    with ctx.auth() as a:
        n = a.revoke_session(ctx.b("id"), user_id=ctx.user.id)
    ctx.record(ctx.user, "auth.session.revoke", ctx.b("id")[:12], f"{n} revoked")
    return ctx.json(200, {"revoked": n})


# ---- user management (admin) ---------------------------------------------------

@get("/api/users", role="admin")
def users(ctx: Ctx):
    with ctx.auth() as a:
        return ctx.json(200, {"users": a.users(), "roles": list(authmod.ROLES)})


@post("/api/users/create", role="admin", audit=False)
def users_create(ctx: Ctx):
    with ctx.auth() as a:
        pw = _raw_pw(ctx, "password")
        u = a.create_user(
            ctx.b("username"),
            pw,
            ctx.b("role") or "viewer",
            ctx.b("display"),
            created_by=ctx.username,
            must_change_pw=ctx.bb("must_change_pw"),
        )
    ctx.record(ctx.user, "users.create", u["username"], f"role={u['role']}")
    return ctx.json(200, {"user": u})


@post("/api/users/update", role="admin", audit=False)
def users_update(ctx: Ctx):
    uid = ctx.bi("id")
    if uid <= 0:
        return ctx.error(400, "id required")
    role = ctx.b("role") or None
    display = ctx.body.get("display")
    disabled = ctx.body.get("disabled")
    if ctx.user and uid == ctx.user.id:
        if role and role != ctx.user.role:
            return ctx.error(409, "you cannot change your own role")
        if disabled:
            return ctx.error(409, "you cannot disable yourself")
    with ctx.auth() as a:
        u = a.update_user(
            uid,
            role=role,
            display=display if isinstance(display, str) else None,
            disabled=disabled if isinstance(disabled, bool) else None,
        )
    ctx.record(
        ctx.user,
        "users.update",
        u["username"],
        summarize_body({k: v for k, v in ctx.body.items() if k != "id"}),
    )
    return ctx.json(200, {"user": u})


@post("/api/users/password", role="admin", audit=False)
def users_password(ctx: Ctx):
    uid = ctx.bi("id")
    if uid <= 0:
        return ctx.error(400, "id required")
    if ctx.user and uid == ctx.user.id:
        return ctx.error(
            400, "use /api/auth/password to change your own password"
        )
    with ctx.auth() as a:
        u = a.user(uid)
        if not u:
            return ctx.error(404, "unknown user")
        new_pw = _raw_pw(ctx, "new")
        a.set_password(
            uid,
            new_pw,
            must_change=True,
            keep_session="",
        )
    ctx.record(ctx.user, "users.password", u["username"], "reset")
    return ctx.json(200, {"ok": True})


@post("/api/users/delete", role="admin", audit=False)
def users_delete(ctx: Ctx):
    uid = ctx.bi("id")
    if uid <= 0:
        return ctx.error(400, "id required")
    if ctx.user and uid == ctx.user.id:
        return ctx.error(409, "you cannot delete yourself")
    with ctx.auth() as a:
        u = a.user(uid)
        if not u:
            return ctx.error(404, "unknown user")
        a.delete_user(uid)
    ctx.record(ctx.user, "users.delete", u["username"])
    return ctx.json(200, {"ok": True})


@get("/api/users/sessions", role="admin")
def users_sessions(ctx: Ctx):
    with ctx.auth() as a:
        return ctx.json(200, {"sessions": a.sessions(ctx.qi("id"))})


@post("/api/users/revoke", role="admin", audit=False)
def users_revoke(ctx: Ctx):
    uid = ctx.bi("id")
    if uid <= 0:
        return ctx.error(400, "id required")
    with ctx.auth() as a:
        u = a.user(uid)
        if not u:
            return ctx.error(404, "unknown user")
        keep = ctx.user.session_id if (ctx.user and uid == ctx.user.id) else ""
        n = a.revoke_all(uid, except_session=keep)
    ctx.record(ctx.user, "users.revoke", u["username"], f"{n} sessions")
    return ctx.json(200, {"revoked": n})


# ---- audit trail ---------------------------------------------------------------

@get("/api/audit", role="admin")
def audit(ctx: Ctx):
    with open_audit_log(ctx.cfg.state_db, ctx.refusals) as trail:
        return ctx.json(
            200,
            trail.rows(
                user=ctx.q("user"),
                action=ctx.q("action"),
                q=ctx.q("q"),
                limit=ctx.qi("limit", 100, 1, 500),
                offset=ctx.qi("offset", 0, 0),
            ),
        )
