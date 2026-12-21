"""music-scout CLI — thin operator & entrypoint adapter.

    music-scout pass [--apply|--dry-run] [--limit N]
                [--skip-spotify] [--skip-hunt] [--skip-playlists] [--skip-artists]
    music-scout add "Artist" "Album" [--force]
    music-scout drop "Artist" ["Album"] [--source SRC]
    music-scout status
    music-scout seed-gaps / seed-upgrades
    music-scout auth
    music-scout user list|add|passwd|role|enable|disable|delete|revoke
    music-scout health
"""
from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import logging
import os
import sys
import time
from contextlib import closing
from datetime import datetime

from music_scout.clients import spotify
from music_scout.core import domain, spotify_creds, storage
from music_scout.core.config import MusicScoutConfig
from music_scout.core.refusal import Refused
from music_scout.data import blocklist
from music_scout.data.audit import RefusalTally, record_row
from music_scout.data.auth import ROLES, Auth
from music_scout.data.library.library import open_library
from music_scout.data.state import MusicScoutState
from music_scout.infra.http_client import RedactingLogFilter
from music_scout.services import pipeline

log = logging.getLogger("music_scout")


class _PrivateFileHandler(logging.FileHandler):
    """A log file only the service user can read: its lines name accounts,
    services and library paths and quote their errors. Created 0600 whatever
    the umask, and tightened if it already exists with wider permissions.
    Where that is refused (another user's file we may write, a filesystem
    that keeps no modes) it is logged to as it is, and stderr says so, if
    stderr can still be written."""

    def _open(self):
        fd = os.open(self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            self._make_private(fd)
            return os.fdopen(fd, "a", encoding=self.encoding, errors=self.errors)
        except BaseException:
            os.close(fd)
            raise

    def _make_private(self, fd: int) -> None:
        try:
            os.fchmod(fd, 0o600)
        except OSError as exc:
            # sys.stderr is None in a process started without one; print()
            # would then write the warning to stdout.
            if os.fstat(fd).st_mode & 0o077 and sys.stderr is not None:
                with contextlib.suppress(ValueError, OSError):  # stderr closed, or a broken pipe
                    print(
                        f"warning: log file {self.baseFilename} stays open to other users: {exc}",
                        file=sys.stderr,
                    )


def _setup_logging(cfg: MusicScoutConfig, verbose: bool) -> None:
    """stdout + daily file under /state/logs, self-pruned and deduplicated."""
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    # urllib3's DEBUG lines quote each request's path and query (Subsonic's
    # t and s) and the host:port it connects to, which for a malformed proxy
    # URL is its user name and password: -v stops short of them.
    logging.getLogger("urllib3").setLevel(logging.INFO)
    if getattr(root, "_music_scout_configured", False):
        return
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    for h in (
        logging.StreamHandler(sys.stdout),
        _PrivateFileHandler(cfg.log_dir / f"music_scout_{datetime.now():%Y%m%d}.log"),
    ):
        h.setFormatter(fmt)
        h.addFilter(RedactingLogFilter())
        root.addHandler(h)
    setattr(root, "_music_scout_configured", True)  # noqa: B010 - logging.Logger declares no such attribute

    cutoff = time.time() - cfg.log_keep_days * 86_400
    for old in cfg.log_dir.glob("music_scout_*.log"):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass


def cmd_pass(cfg: MusicScoutConfig, args: argparse.Namespace) -> int:
    apply = True if args.apply else (False if args.dry_run else None)
    return pipeline.run_pass(
        cfg,
        apply=apply,
        limit=args.limit or None,
        verbose=args.verbose,
        skip_spotify=args.skip_spotify,
        skip_hunt=args.skip_hunt,
        skip_playlists=args.skip_playlists,
        skip_artists=args.skip_artists,
    )


def cmd_add(cfg: MusicScoutConfig, args: argparse.Namespace) -> int:
    if blocklist.is_blocked(args.artist, cfg):
        print(f"blocked by artist blocklist: {args.artist}")
        return 1

    if not args.force:
        try:
            with closing(open_library(cfg)) as lib:
                hit = lib.already_have(
                    args.artist, args.album, min_coverage=cfg.owned_coverage
                )
            if hit is not None:
                print(
                    f"already owned: {args.artist} — {args.album} "
                    f"({cfg.library_backend} album {hit.album_id}, {hit.item_count} tracks; "
                    "pass --force to queue anyway)"
                )
                return 0
        except Exception as exc:                   # noqa: BLE001
            log.debug("owned-gate skipped (%s)", exc)

    key = domain.manual_key(args.artist, args.album)
    with MusicScoutState(cfg.state_db) as state:
        is_new = state.wants.upsert_want(
            key, args.artist, args.album, 0, None, "manual", resurrect=True, cfg=cfg
        )
        state.events.log_event("request", args.artist, args.album, "added via cli")
        counts = state.want_queries.counts()
    print(
        f"{'added' if is_new else 'already tracked'}: "
        f"{args.artist} — {args.album}\ncounts: {counts}"
    )
    return 0


def cmd_drop(cfg: MusicScoutConfig, args: argparse.Namespace) -> int:
    if not args.artist and not args.album and args.source == "%":
        print('usage: music-scout drop "Artist" ["Album"] [--source SRC] (SQL LIKE patterns)')
        return 2
    with MusicScoutState(cfg.state_db) as state:
        dropped = state.want_status.drop_wants(
            args.artist or "%",
            args.album or "%",
            args.source,
            literal=False,
        )
        counts = state.want_queries.counts()
    print(
        f"dropped {dropped} want(s) matching "
        f"{args.artist!r} — {args.album!r} (source {args.source!r})\ncounts: {counts}"
    )
    return 0


def cmd_seed_gaps(cfg: MusicScoutConfig, args: argparse.Namespace) -> int:
    rows = pipeline.gap_rows(
        cfg,
        args.coverage,
        args.min_missing,
        args.min_expected,
        args.max_expected,
    )
    if args.seed_limit:
        rows = rows[:args.seed_limit]
    missing_total = sum(r[5] - r[4] for r in rows)
    if args.dry_run:
        print(
            f"[dry-run] would seed {len(rows)} partial albums "
            f"({missing_total} missing tracks). Worst 10:"
        )
        for r in rows[:10]:
            print(f"  {r[1]} — {r[2]} ({r[4]}/{r[5]} tracks)")
        return 0
    with MusicScoutState(cfg.state_db) as state:
        new = pipeline.seed_gaps(
            cfg,
            state,
            coverage=args.coverage,
            min_missing=args.min_missing,
            min_expected=args.min_expected,
            max_expected=args.max_expected,
            limit=args.seed_limit,
            apply=True,
            rows=rows,
        )
        counts = state.want_queries.counts()
    print(
        f"seeded {new} new gap-fill wants ({len(rows)} qualifying partial albums, "
        f"{missing_total} missing tracks)\ncounts: {counts}"
    )
    return 0


def cmd_seed_upgrades(cfg: MusicScoutConfig, args: argparse.Namespace) -> int:
    rows = pipeline.lossy_rows(cfg, args.min_tracks)
    if args.seed_limit:
        rows = rows[:args.seed_limit]
    if args.dry_run:
        print(
            f"[dry-run] would seed {len(rows)} lossy-only albums for "
            "lossless upgrade. First 10:"
        )
        for r in rows[:10]:
            print(f"  {r[1]} — {r[2]} ({r[4]} tracks)")
        return 0
    with MusicScoutState(cfg.state_db) as state:
        new = pipeline.seed_upgrades(
            cfg,
            state,
            min_tracks=args.min_tracks,
            limit=args.seed_limit,
            apply=True,
            rows=rows,
        )
        counts = state.want_queries.counts()
    print(f"seeded {new} upgrade wants ({len(rows)} lossy-only albums)\ncounts: {counts}")
    return 0


def cmd_status(cfg: MusicScoutConfig, _args: argparse.Namespace) -> int:
    with MusicScoutState(cfg.state_db) as state:
        print(
            f"apply mode: {cfg.apply}   spotify: "
            f"{'configured' if cfg.spotify_configured else 'NOT CONFIGURED'}   "
            f"slskd: {'configured' if cfg.slskd_configured else 'NOT CONFIGURED'}"
        )
        print(f"counts: {state.want_queries.counts()}")
        for row in state.want_queries.recent_open(limit=40):
            print(
                f"  [{row['status']:>9}] {row['artist']} — {row['album']}"
                f"  (src={row['source']}, attempts={row['attempts']}, {row['upd']})"
            )
    return 0


def cmd_auth(cfg: MusicScoutConfig, _args: argparse.Namespace) -> int:
    """Interactive one-time Spotify refresh-token mint."""
    if not cfg.spotify_client_id or not cfg.spotify_client_secret:
        print(
            "SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET not set — put them in"
            " .env, `docker compose up -d music-scout`, then rerun."
        )
        return 2

    print("\n1. Open this URL in a browser and approve access:\n")
    print(f"   {spotify.oauth_authorize_url(cfg.spotify_client_id)}\n")
    print("2. You'll land on a 127.0.0.1 URL that won't load — that's fine.")
    pasted = input("3. Paste that full redirect URL here: ").strip()
    code = spotify.extract_oauth_code(pasted)
    if not code:
        print("no ?code= found in that URL")
        return 2

    try:
        tok = spotify.oauth_exchange_code(
            cfg.spotify_client_id,
            cfg.spotify_client_secret,
            code,
            cfg=cfg,
        )
    except spotify.SpotifyError as exc:
        print(f"token exchange failed: {exc}")
        return 1
    refresh_token = tok.get("refresh_token") if isinstance(tok, dict) else ""
    if not refresh_token:
        print(f"no refresh_token in response: {tok}")
        return 1

    spotify_creds.save_spotify_grant(cfg.token_file, refresh_token, cfg.spotify_client_id)
    print(f"\nrefresh token saved → {cfg.token_file}")
    print("passes will sync Spotify from here on. Done.")
    return 0


def cmd_user(cfg: MusicScoutConfig, args: argparse.Namespace) -> int:
    """Account recovery + management from the shell."""
    def read_pw() -> str:
        # Never from argv: the command line is visible to every local user.
        if args.password_stdin:
            return sys.stdin.readline().rstrip("\r\n")
        if sys.stdin.isatty():
            a = getpass.getpass("password: ")
            b = getpass.getpass("again: ")
            if a != b:
                print("passwords differ", file=sys.stderr)
                raise SystemExit(2)
            return a
        print(
            "no terminal to prompt on; pipe the password in with --password-stdin",
            file=sys.stderr,
        )
        raise SystemExit(2)

    sub = args.user_cmd
    name = getattr(args, "username", "") or ""
    with Auth(cfg.state_db, session_lifetime=cfg.session_lifetime) as a:
        try:
            if sub == "list":
                rows = a.users()
                if not rows:
                    print("no users — the UI is in setup mode")
                for u in rows:
                    flags = []
                    if u["disabled"]:
                        flags.append("disabled")
                    if u["must_change_pw"]:
                        flags.append("must-change-pw")
                    print(
                        f"{u['id']:>3}  {u['username']:<20} {u['role']:<9}"
                        f" sessions={u['sessions']} {' '.join(flags)}"
                    )
                return 0
            if sub == "add":
                role = args.role or ("admin" if a.setup_required else "viewer")
                u = a.create_user(name, read_pw(), role, created_by="cli")
                row = ("cli.user.add", u["username"], f"role={u['role']}")
                print(f"created {u['username']} ({u['role']})")
            else:
                target = a.user_by_name(name)
                if not target:
                    print(f"no such user {name!r}", file=sys.stderr)
                    return 1
                if sub == "passwd":
                    a.set_password(target["id"], read_pw())
                    print(f"password set for {name}; all sessions revoked")
                elif sub == "role":
                    role = args.role_flag or args.role_pos
                    if role not in ROLES:
                        print(f"role must be one of {', '.join(ROLES)}", file=sys.stderr)
                        return 2
                    a.update_user(target["id"], role=role)
                    print(f"{name} is now {role}")
                elif sub == "enable":
                    a.update_user(target["id"], disabled=False)
                    print(f"{name} enabled")
                elif sub == "disable":
                    a.update_user(target["id"], disabled=True)
                    print(f"{name} disabled; sessions revoked")
                elif sub == "delete":
                    a.delete_user(target["id"])
                    print(f"{name} deleted")
                elif sub == "revoke":
                    n = a.revoke_all(target["id"])
                    print(f"{n} session(s) revoked for {name}")
                row = (f"cli.user.{sub}", name, "via music-scout CLI")
        except Refused as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    # Auth is closed: the row is written on a connection of its own.
    record_row(cfg.state_db, RefusalTally(), None, *row, "cli")  # the CLI counts no refusals
    return 0


# Housekeeping starts a run every 5 s and a run normally takes well under a
# second; the slowest legitimate one (docker calls at their 30 s timeout, a
# backlog of finalizers) takes a few minutes. The stamp read here can also
# lag the last finished run by up to a minute, as the scheduler stores it at
# most that often (scheduler.HOUSEKEEPING_STAMP_EVERY_S). 15 minutes without
# a newer stamp means it is stuck, not slow.
HOUSEKEEPING_STALE_S = 900


def cmd_health(cfg: MusicScoutConfig) -> int:
    """Compose healthcheck (`music-scout health`). Runs BEFORE logging setup.

    Grace window: a freshly booted scheduler records ``status: "starting"``
    with ``starting_until`` (boot + pass deadline + kill/timeout grace, i.e.
    the longest its first pass may take). Until then the heartbeat age is not
    a problem, as there is no fresh heartbeat before the first pass ends;
    every other check still applies. One of them is housekeeping: unhealthy
    when no run has finished for ``HOUSEKEEPING_STALE_S``.
    """
    problems: list[str] = []
    now = time.time()
    try:
        sup = json.loads((cfg.state_dir / "supervisor.json").read_text(encoding="utf-8"))
        if not isinstance(sup, dict):
            sup = {}
    except (OSError, ValueError):
        sup = {}
    try:
        starting_until = float(sup.get("starting_until") or 0)
    except (TypeError, ValueError):
        starting_until = 0.0
    starting = sup.get("status") == "starting" and now <= starting_until

    try:
        hb = json.loads((cfg.state_dir / "heartbeat.json").read_text(encoding="utf-8"))
        if not isinstance(hb, dict):
            hb = {}
    except (OSError, ValueError):
        hb = {}
    limit = 2 * cfg.interval + cfg.pass_deadline
    try:
        hb_ts = float(hb.get("ts") or 0)
    except (TypeError, ValueError):
        hb_ts = 0.0
    age = now - hb_ts
    if age > limit and not starting:
        problems.append(f"heartbeat {int(age)}s old (limit {limit}s)")
    if hb.get("status") == "crashed":
        problems.append(f"last pass crashed: {hb.get('error', 'unknown')}")

    try:
        failures = int(sup.get("consecutive_failures") or 0)
    except (TypeError, ValueError):
        failures = 0
    try:
        busy_streak = int(sup.get("lock_busy_streak") or 0)
    except (TypeError, ValueError):
        busy_streak = 0
    if failures >= pipeline.FAILURE_ALERT_AFTER:
        problems.append(f"{failures} consecutive pass failures (last rc={sup.get('rc')})")
    if busy_streak >= pipeline.FAILURE_ALERT_AFTER + 1:
        problems.append(f"pass lock busy for {busy_streak} consecutive cycles")
    try:
        housekeeping_age = int(now - float(sup["housekeeping_ts"]))
    except (KeyError, TypeError, ValueError):
        # A file from before stamps existed: the scheduler stamps from boot on.
        housekeeping_age = None
    if housekeeping_age is not None and housekeeping_age > HOUSEKEEPING_STALE_S:
        problems.append(f"housekeeping last finished {housekeeping_age}s ago "
                        f"(limit {HOUSEKEEPING_STALE_S}s)")

    st = storage.summary(cfg)
    if not st["ok"]:
        problems.append(st["error"])

    print(
        json.dumps({
            "ok": not problems,
            "problems": problems,
            "heartbeat_age_s": int(age),
            "starting": starting,
            "consecutive_failures": failures,
            "lock_busy_streak": busy_streak,
            "housekeeping_age_s": housekeeping_age,
            "storage": {
                k: v.get("live")
                for k, v in st.items()
                if isinstance(v, dict)
            },
        })
    )
    return 0 if not problems else 1


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="music-scout",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = ap.add_subparsers(dest="command")

    p_pass = sub.add_parser("pass", help="run one orchestration pass")
    mode = p_pass.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="force apply regardless of MUSIC_SCOUT_APPLY")
    mode.add_argument("--dry-run", action="store_true", help="force shadow mode regardless of MUSIC_SCOUT_APPLY")
    p_pass.add_argument("--limit", type=int, default=0, help="max grabs this pass")
    p_pass.add_argument("--skip-spotify", action="store_true")
    p_pass.add_argument("--skip-hunt", action="store_true")
    p_pass.add_argument("--skip-playlists", action="store_true")
    p_pass.add_argument("--skip-artists", action="store_true")
    p_pass.add_argument("-v", "--verbose", action="store_true")

    p_add = sub.add_parser("add", help="add a manual want")
    p_add.add_argument("artist")
    p_add.add_argument("album")
    p_add.add_argument("--force", action="store_true", help="queue even if already owned")
    p_add.add_argument("-v", "--verbose", action="store_true")

    p_drop = sub.add_parser("drop", help="un-want matching SQL LIKE patterns")
    p_drop.add_argument("artist", nargs="?", default="")
    p_drop.add_argument("album", nargs="?", default="")
    p_drop.add_argument("--source", default="%")
    p_drop.add_argument("-v", "--verbose", action="store_true")

    p_gaps = sub.add_parser("seed-gaps", help="seed wants from partial beets albums")
    p_gaps.add_argument("--coverage", type=float, default=None)
    p_gaps.add_argument("--min-missing", type=int, default=2)
    p_gaps.add_argument("--min-expected", type=int, default=4)
    p_gaps.add_argument("--max-expected", type=int, default=40)
    p_gaps.add_argument("--seed-limit", type=int, default=0)
    p_gaps.add_argument("--dry-run", action="store_true")
    p_gaps.add_argument("-v", "--verbose", action="store_true")

    p_upg = sub.add_parser("seed-upgrades", help="seed lossless upgrade wants")
    p_upg.add_argument("--min-tracks", type=int, default=4)
    p_upg.add_argument("--seed-limit", type=int, default=0)
    p_upg.add_argument("--dry-run", action="store_true")
    p_upg.add_argument("-v", "--verbose", action="store_true")

    p_status = sub.add_parser("status", help="print want counts and open wants")
    p_status.add_argument("-v", "--verbose", action="store_true")

    p_auth = sub.add_parser("auth", help="interactive Spotify OAuth refresh-token mint")
    p_auth.add_argument("-v", "--verbose", action="store_true")

    p_health = sub.add_parser("health", help="Docker compose healthcheck JSON")
    p_health.add_argument("-v", "--verbose", action="store_true")

    p_yt = sub.add_parser("yt-grab", help="grab one or more wants via YouTube Music fallback")
    p_yt.add_argument("want_ids", nargs="+", type=int, help="want ID(s) to grab")
    p_yt.add_argument("--playlist-id", default="", help="explicit YouTube Music album playlist ID (single want)")
    p_yt.add_argument("--dry-run", action="store_true", help="match without downloading")
    p_yt.add_argument("-v", "--verbose", action="store_true")

    p_user = sub.add_parser("user", help="manage Web UI user accounts")
    p_user.add_argument("-v", "--verbose", action="store_true")
    usub = p_user.add_subparsers(dest="user_cmd", required=True)
    usub.add_parser("list")
    u_add = usub.add_parser("add")
    u_add.add_argument("username")
    u_add.add_argument("--role", choices=ROLES, default=None)
    u_pw = usub.add_parser("passwd")
    u_pw.add_argument("username")
    for u_cmd in (u_add, u_pw):
        u_cmd.add_argument(
            "--password-stdin",
            action="store_true",
            help="read the password from the first line of stdin (default: prompt)",
        )
    u_role = usub.add_parser("role")
    u_role.add_argument("username")
    u_role.add_argument("role_pos", nargs="?", choices=ROLES, default=None)
    u_role.add_argument("--role", dest="role_flag", choices=ROLES, default=None)
    for verb in ("enable", "disable", "delete", "revoke"):
        u_v = usub.add_parser(verb)
        u_v.add_argument("username")

    return ap


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if not raw_argv or (raw_argv[0].startswith("-") and raw_argv[0] not in ("-h", "--help")):
        raw_argv = ["pass", *raw_argv]

    ap = _build_parser()
    args = ap.parse_args(raw_argv)
    cfg = MusicScoutConfig.from_env()

    if args.command == "health":
        return cmd_health(cfg)

    _setup_logging(cfg, getattr(args, "verbose", False))

    dispatch = {
        "pass": cmd_pass,
        "add": cmd_add,
        "drop": cmd_drop,
        "seed-gaps": cmd_seed_gaps,
        "seed-upgrades": cmd_seed_upgrades,
        "status": cmd_status,
        "auth": cmd_auth,
        "user": cmd_user,
        "yt-grab": lambda c, a: pipeline.ytmusic_grab_wants(
            c, a.want_ids, playlist_id=(a.playlist_id or None), dry_run=a.dry_run
        ),
    }
    return dispatch[args.command](cfg, args)


if __name__ == "__main__":
    sys.exit(main())
