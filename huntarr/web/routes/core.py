"""Status, pulse, transfers, pass history, events, art proxy, apply switch."""
from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import time
from typing import Any

import requests

from huntarr import domain, http_client, libquery, storage, ui_settings, ytmusic_account
from huntarr.ports import LibraryBackendError
from huntarr.web import common
from huntarr.web.context import Ctx
from huntarr.web.router import get, post

_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
_ART_MAX_BYTES = 5 * 1024 * 1024
_ART_ALLOWED_TYPES = frozenset({"image/jpeg", "image/jpg", "image/png", "image/webp", "image/gif"})


@get("/api/status")
def status(ctx: Ctx):
    from huntarr import __version__

    cfg = ctx.cfg
    is_op = bool(ctx.user and ctx.user.can("operator"))
    with common.state(cfg) as st:
        counts = st.want_queries.counts()
    heartbeat = None
    raw: dict = {}
    hb_file = cfg.state_dir / "heartbeat.json"
    if hb_file.exists():
        try:
            raw = json.loads(hb_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if isinstance(raw, dict):
            heartbeat = {"ts": raw.get("ts"), "status": raw.get("status")}
        else:
            raw = {}
    sync = raw.get("sync")
    if not isinstance(sync, dict):
        sync = {}
    sync_err = sync.get("error", "") or ""
    spotify = {
        **cfg.spotify_readiness,
        "ok": bool(cfg.spotify_configured) and not sync_err,
        "error": sync_err if is_op else ("sync error" if sync_err else ""),
    }
    jobs = common.jobs(cfg)
    running = jobs.running()
    queued = jobs.list_queued()
    return ctx.json(
        200,
        {
            "apply": cfg.apply,
            "counts": counts,
            # The statuses counted as open (still wanted) everywhere: queue, Spotify views, CLI.
            "open_statuses": list(domain.OPEN_STATUSES),
            "heartbeat": heartbeat,
            "spotify": spotify,
            "interval": cfg.interval,
            "version": __version__,
            "jobs_running": len(running),
            "jobs_queued": len(queued),
            "jobs": [
                {
                    "id": j["id"],
                    "title": j["title"],
                    "kind": j["kind"],
                    "status": j["status"],
                    "started_ts": j["started_ts"],
                }
                for j in running[:8]
            ] if is_op else [],
            "queued_jobs": [
                {
                    "id": j["id"],
                    "title": j["title"],
                    "kind": j["kind"],
                    "status": j["status"],
                    "started_ts": j["started_ts"],
                    "queued_ts": j["queued_ts"],
                    "queue_position": j["queue_position"],
                }
                for j in queued[:8]
            ] if is_op else [],
            "console": cfg.beets_console_available if is_op else False,
            "storage": storage.summary(cfg),
            "slskd": cfg.slskd_configured,
            "prowlarr": cfg.prowlarr_configured,
            "navidrome": bool(cfg.navidrome_user),
            "audiomuse": bool(cfg.audiomuse_token),
            "music_root": str(cfg.music_root) if is_op else "",
            "quarantine_dir": (
                str(cfg.quarantine_dir)
                if is_op and cfg.quarantine_enabled
                else None
            ),
        },
    )


def _without_error_text(value: Any) -> Any:
    """*value* with every ``error`` text reduced to "error": a viewer sees
    that a stage failed, not what it said, which may name hosts and paths."""
    if isinstance(value, dict):
        return {k: "error" if k == "error" and v else _without_error_text(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_without_error_text(v) for v in value]
    return value


def _passes_for(ctx: Ctx, passes: list[dict]) -> list[dict]:
    """The pass history as *ctx*'s user may see it: operators get it whole."""
    if ctx.user and ctx.user.can("operator"):
        return passes
    return [{**p, "stats": _without_error_text(p.get("stats"))} for p in passes]


@get("/api/pulse")
def pulse(ctx: Ctx):
    """Everything the dashboard needs in one read."""
    cfg = ctx.cfg
    is_op = bool(ctx.user and ctx.user.can("operator"))
    with common.state(cfg) as st:
        counts = st.want_queries.counts()
        sc = st.sources.source_counts()
        passes = _passes_for(ctx, st.events.recent_passes_parsed(12))
        events = [dict(r) for r in st.events.events(limit=12)]
        recent_done = [
            dict(r)
            for r in st.want_queries.wants_query(
                statuses=["done"], source="", text="", sort="updated", limit=8
            )
        ]

    try:
        lib = libquery.pulse_counts(cfg)
    except (LibraryBackendError, sqlite3.Error, OSError) as exc:
        common.log.debug("pulse library counts unavailable: %s", exc)
        lib = None

    oracle = common.library(cfg)
    for r in recent_done:
        want_rgid = (
            r.get("ident_rgid")
            or domain.extract_rgid_from_key(r.get("spotify_album_id") or "")
            or ""
        )
        r["rgid"] = want_rgid
        if oracle is None:
            continue
        res = oracle.lookup_owned(
            r.get("artist") or "",
            r.get("album") or "",
            rgid=want_rgid or None,
            expected_tracks=r.get("track_count"),
            min_coverage=cfg.owned_coverage,
        )
        if res.album_id is not None:
            r["album_id"] = res.album_id
            meta = common.owned_album_summary(cfg, res.album_id)
            if meta:
                r["has_art"] = meta["has_art"]
                r["rgid"] = meta["rgid"] or want_rgid
                r["formats"] = meta["formats"]
                r["lossless"] = meta["lossless"]
                r["lossless_share"] = meta["lossless_share"]
                r["tracks"] = meta["tracks"]
                r["max_bitrate"] = meta["max_bitrate"]
                r["max_bitdepth"] = meta["max_bitdepth"]

    jobs_out = common.jobs(cfg).list(limit=6) if is_op else []
    return ctx.json(
        200,
        {
            "counts": counts,
            "sources": sc,
            "passes": passes,
            "events": events,
            "recent_done": recent_done,
            "library": lib,
            "jobs": jobs_out,
            "apply": cfg.apply,
            "interval": cfg.interval,
        },
    )


@get("/api/transfers")
def transfers(ctx: Ctx):
    cfg = ctx.cfg
    want_raw = ctx.q("raw") == "1"
    if want_raw and not (ctx.user and ctx.user.can("operator")):
        return ctx.error(403, "raw transfer data needs the operator role")
    with common.state(cfg) as st:
        grabbed = [
            dict(r)
            for r in st.want_queries.wants_query(
                statuses=["grabbed"], source="", text="", sort="updated", limit=200, offset=0
            )
        ]
    queue_active = 0
    slskd_ok = False
    raw_dl: list = []
    if cfg.slskd_configured:
        from huntarr.slskd_client import SlskdClient, SlskdError, norm_dir

        try:
            with SlskdClient(cfg.slskd_url, cfg.slskd_api_key, cfg=cfg) as client:
                dl = client.download_states()
                slskd_ok = True
                queue_active = sum(s["active"] for s in dl.values())
                for w in grabbed:
                    user_k = w.get("grabbed_username") or ""
                    raw_d = w.get("grabbed_dir") or ""
                    w["dl"] = dl.get((user_k, norm_dir(raw_d))) or dl.get((user_k, raw_d))
                if want_raw:
                    raw_dl = client.raw_download_summaries(limit=60)
        except SlskdError as exc:
            common.log.warning("transfers fetch failed: %s", exc)
    return ctx.json(
        200,
        {
            "grabbed": grabbed,
            "queue_active": queue_active,
            "slskd_ok": slskd_ok,
            "raw": raw_dl,
        },
    )


@get("/api/pass_history")
def pass_history(ctx: Ctx):
    with common.state(ctx.cfg) as st:
        rows = _passes_for(ctx, st.events.recent_passes_parsed(ctx.qi("limit", 40, 1, 200)))
    return ctx.json(200, {"passes": rows})


@get("/api/events")
def events(ctx: Ctx):
    kind = ctx.q("kind")
    limit = ctx.qi("limit", 100, 1, 500)
    offset = ctx.qi("offset", 0, 0)
    with common.state(ctx.cfg) as st:
        rows = st.events.events(limit=limit, offset=offset, kind=kind)
        kinds = st.events.event_kinds()
    return ctx.json(200, {"events": [dict(r) for r in rows], "kinds": kinds})


def _detect_image_mime(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


@get("/api/art/", prefix=True)
def art(ctx: Ctx):
    cfg = ctx.cfg
    rgid = ctx.path.rsplit("/", 1)[1].lower()
    if not _UUID_RE.fullmatch(rgid):
        return ctx.error(400, "bad rgid")
    art_dir = cfg.state_dir / "art"
    art_dir.mkdir(parents=True, exist_ok=True)
    cached = art_dir / f"{rgid}.jpg"
    miss = art_dir / f"{rgid}.miss"
    if not cached.exists():
        try:
            if time.time() - miss.stat().st_mtime < 604_800:
                return ctx.error(404, "no art")
        except OSError:
            pass
    if not cached.exists():
        got = False
        sess = common.ART_CLIENT.session(cfg)
        for size in ("250", "500"):
            try:
                resp = sess.get(
                    f"https://coverartarchive.org/release-group/{rgid}/front-{size}",
                    timeout=10.0,
                    stream=True,
                    raise_for_status=False,
                )
            except (http_client.HttpError, requests.RequestException):
                continue
            try:
                if resp.status_code == 404:
                    break
                if resp.status_code != 200:
                    continue
                ct = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ct not in _ART_ALLOWED_TYPES:
                    continue
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit() and int(cl) > _ART_MAX_BYTES:
                    continue
                buf = bytearray()
                too_big = False
                for chunk in resp.iter_content(65536):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > _ART_MAX_BYTES:
                        too_big = True
                        break
                if too_big or not buf:
                    continue
                raw_bytes = bytes(buf)
                if _detect_image_mime(raw_bytes) is None:
                    continue
                domain.atomic_write_bytes(cached, raw_bytes)
                got = True
                break
            finally:
                resp.close()
        if not got:
            with contextlib.suppress(OSError):
                miss.touch()
            return ctx.error(404, "no art")
    try:
        cached_bytes = cached.read_bytes()
    except OSError:
        return ctx.error(404, "no art")
    return ctx.send(
        200,
        cached_bytes,
        _detect_image_mime(cached_bytes) or "image/jpeg",
        {"Cache-Control": "private, max-age=86400"},
    )


@post("/api/pass")
@common.reports_pass_request
def run_pass(ctx: Ctx, ask_for_pass: common.PassAsker):
    """Run a pass now: plain -> ask the scheduler (it runs one promptly, or
    right after the current one); with flags -> a tracked job with a log."""
    flags = []
    for f in (
        "skip-spotify",
        "skip-hunt",
        "skip-playlists",
        "skip-artists",
        "dry-run",
        "apply",
    ):
        if ctx.bb(f.replace("-", "_")) or ctx.bb(f):
            flags.append(f"--{f}")
    if "--dry-run" in flags and "--apply" in flags:
        return ctx.error(400, "cannot combine dry_run and apply")
    limit = ctx.bi("limit")
    if limit:
        flags += ["--limit", str(max(1, min(limit, 50)))]
    if ctx.bb("track") or flags:
        from huntarr.jobs import PASS_EXCLUSIVE, huntarr_argv

        res = common.jobs(ctx.cfg).start_local(
            kind="huntarr",
            title="huntarr pass " + " ".join(flags),
            argv=huntarr_argv("pass", *flags),
            mode="run",
            exclusive=PASS_EXCLUSIVE,
        )
        if not res["ok"]:
            return ctx.json(409, {"error": res["error"], "detail": res["error"]})
        ask_for_pass.started()
        if res["job"].get("status") == "queued":
            return ctx.json(200, {"detail": "pass queued", "job": res["job"], "queued": True})
        return ctx.json(200, {"detail": "pass started", "job": res["job"]})
    if ask_for_pass() is common.PassRequest.FAILED:
        return ctx.error(503, "pass request could not be recorded")
    return ctx.json(200, {"detail": "pass requested (runs now or right after the current pass)"})


@post("/api/apply")
def set_apply(ctx: Ctx):
    if "apply" not in ctx.body:
        return ctx.error(400, "apply boolean required")
    target = ctx.bb("apply")
    ui_settings.save_apply_override(ctx.cfg, target)
    common.log.info("apply mode set to %s via UI", target)
    return ctx.json(200, {"apply": target})


@get("/api/settings", role="operator")
def settings(ctx: Ctx):
    cfg = ctx.cfg
    last_sync = None
    try:
        hb = json.loads((cfg.state_dir / "heartbeat.json").read_text(encoding="utf-8"))
        if isinstance(hb, dict):
            last_sync = hb.get("sync")
    except (OSError, ValueError):
        pass
    has_spdc = False
    try:
        tok = json.loads(cfg.token_file.read_text(encoding="utf-8"))
        if isinstance(tok, dict):
            has_spdc = bool(tok.get("sp_dc"))
    except (OSError, ValueError):
        pass
    yt_stat = ytmusic_account.status_summary(cfg)
    yt_probe = yt_stat.get("probe") or {}
    yt_cookies = yt_stat.get("cookies") or {}
    try:
        lib_caps = libquery.capabilities(cfg).to_dict()
    except LibraryBackendError as exc:
        lib_caps = {"name": cfg.library_backend, "error": str(exc)}
    return ctx.json(
        200,
        {
            "library_backend": {
                **lib_caps,
                "available": list(libquery.available_backends()),
            },
            "spotify": {
                "creds_set": bool(cfg.spotify_client_id and cfg.spotify_client_secret),
                "creds_saved": cfg.spotify_creds_saved,
                **cfg.spotify_readiness,
                "cookie_auth": has_spdc,
                "last_sync": last_sync,
                "proxy": bool(cfg.spotify_proxy),
            },
            "ytmusic": {
                "configured": bool(yt_stat["configured"]),
                "enabled": bool(yt_stat["enabled"]),
                "connected": bool(yt_cookies.get("connected")),
                "premium": bool(yt_probe.get("premium")) if yt_probe.get("ok") else False,
                "max_audio": yt_probe.get("max_audio"),
                "ytdlp_available": bool(yt_stat["ytdlp_available"]),
                "drop_dir": yt_stat["drop_dir"],
                "drop_dir_writable": bool(yt_stat["drop_dir_writable"]),
            },
            "navidrome": {
                "configured": bool(cfg.navidrome_user),
                "url": cfg.navidrome_url,
            },
            "slskd": {"configured": cfg.slskd_configured, "url": cfg.slskd_url},
            "prowlarr": {"configured": cfg.prowlarr_configured},
            "audiomuse": {"configured": bool(cfg.audiomuse_token)},
            "webhook": bool(cfg.webhook_url),
            "ui_token": bool(cfg.ui_token),
            "console": cfg.beets_console_available,
            "paths": {
                "state": str(cfg.state_dir),
                "beets_db": str(cfg.beets_db),
                "automation": str(cfg.beets_automation_dir),
                "music_root": str(cfg.music_root),
                "quarantine": str(cfg.quarantine_dir),
                "ytmusic_drop_dir": str(cfg.ytmusic_drop_dir) if cfg.ytmusic_drop_dir else "",
            },
        },
    )


@get("/api/services", role="operator")
def services(ctx: Ctx):
    """Container health of the pipeline neighbours (docker socket)."""
    from huntarr.dockerctl import DockerClient

    cfg = ctx.cfg
    d = DockerClient(cfg.docker_sock)
    if not d.available:
        return ctx.json(200, {"available": False, "services": []})

    if cfg.services:
        return ctx.json(
            200, {"available": True, "services": [d.state(n) for n in cfg.services]}
        )

    huntarr_name = cfg.huntarr_container
    candidates = list(dict.fromkeys([
        huntarr_name,
        cfg.beets_container,
        cfg.slskd_container,
        cfg.navidrome_container,
        cfg.prowlarr_container,
    ]))
    out = []
    for name in candidates:
        st = d.state(name)
        if st.get("exists") or name == huntarr_name:
            out.append(st)
    return ctx.json(200, {"available": True, "services": out})
