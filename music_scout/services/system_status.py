"""System status, dashboard pulse, live transfers, settings summary, and services (Layer 4)."""
from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from typing import Any

from music_scout.clients import slskd_client
from music_scout.clients.ytmusic import account as ytmusic_account
from music_scout.core import domain, storage, ui_settings
from music_scout.core.config import MusicScoutConfig
from music_scout.core.ports import LibraryBackendError, LibraryOracle
from music_scout.data.library import library as library_mod
from music_scout.data.library.libquery import facade as libquery
from music_scout.data.state import MusicScoutState
from music_scout.infra.dockerctl import DockerClient
from music_scout.services.jobs.manager import Jobs

log = logging.getLogger("music_scout.webui")


def _without_error_text(value: Any) -> Any:
    """Reduce ``error`` values to ``"error"`` for non-operator views."""
    if isinstance(value, dict):
        return {
            k: "error" if k == "error" and v else _without_error_text(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_without_error_text(v) for v in value]
    return value


def sanitize_passes(passes: list[dict], *, is_op: bool) -> list[dict]:
    """Return *passes* redacted for viewers or whole for operators."""
    if is_op:
        return passes
    return [{**p, "stats": _without_error_text(p.get("stats"))} for p in passes]


def owned_album_summary(cfg: MusicScoutConfig, album_id: int) -> dict[str, Any] | None:
    """Compact library metadata + art fields for an imported album, or None if unavailable."""
    try:
        alb = libquery.album(cfg, album_id)
    except (LibraryBackendError, sqlite3.Error, OSError):
        return None
    if not alb:
        return None
    return {
        "has_art": bool(alb.get("has_art")),
        "rgid": alb.get("rgid") or "",
        "formats": alb.get("formats") or "",
        "lossless": int(alb.get("lossless") or 0),
        "lossless_share": float(alb.get("lossless_share") or 0.0),
        "tracks": int(alb.get("tracks") or 0),
        "max_bitrate": int(alb.get("max_bitrate") or 0),
        "max_bitdepth": int(alb.get("max_bitdepth") or 0),
        "label": alb.get("label") or "",
        "genre": alb.get("genre") or "",
        "year": int(alb.get("year") or 0),
        "albumtype": alb.get("albumtype") or "",
        "mb_albumid": alb.get("mb_albumid") or "",
    }


def _read_heartbeat(cfg: MusicScoutConfig) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    heartbeat = None
    raw: dict[str, Any] = {}
    hb_file = cfg.state_dir / "heartbeat.json"
    if hb_file.exists():
        try:
            parsed = json.loads(hb_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            parsed = {}
        if isinstance(parsed, dict):
            raw = parsed
            heartbeat = {"ts": raw.get("ts"), "status": raw.get("status")}
    return heartbeat, raw


def build_status(
    cfg: MusicScoutConfig,
    *,
    is_op: bool,
    version: str,
    jobs_view: Jobs,
) -> dict[str, Any]:
    """Assemble ``/api/status`` payload."""
    with MusicScoutState(cfg.state_db) as st:
        counts = st.want_queries.counts()
    heartbeat, raw = _read_heartbeat(cfg)
    sync = raw.get("sync")
    if not isinstance(sync, dict):
        sync = {}
    sync_err = sync.get("error", "") or ""
    spotify = {
        **cfg.spotify_readiness,
        "ok": bool(cfg.spotify_configured) and not sync_err,
        "error": sync_err if is_op else ("sync error" if sync_err else ""),
    }
    running = jobs_view.running()
    queued = jobs_view.list_queued()
    return {
        "apply": cfg.apply,
        "counts": counts,
        "open_statuses": list(domain.OPEN_STATUSES),
        "heartbeat": heartbeat,
        "spotify": spotify,
        "interval": cfg.interval,
        "version": version,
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
    }


def build_pulse(
    cfg: MusicScoutConfig,
    *,
    is_op: bool,
    jobs_view: Jobs,
    oracle: LibraryOracle | None = None,
    album_summary_fn: Callable[[MusicScoutConfig, int], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Assemble ``/api/pulse`` dashboard snapshot."""
    with MusicScoutState(cfg.state_db) as st:
        counts = st.want_queries.counts()
        sc = st.sources.source_counts()
        passes = sanitize_passes(st.events.recent_passes_parsed(12), is_op=is_op)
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
        log.debug("pulse library counts unavailable: %s", exc)
        lib = None

    lib_oracle = oracle if oracle is not None else library_mod.get_cached_library(cfg)
    summarize = album_summary_fn or owned_album_summary
    for r in recent_done:
        want_rgid = (
            r.get("ident_rgid")
            or domain.extract_rgid_from_key(r.get("spotify_album_id") or "")
            or ""
        )
        r["rgid"] = want_rgid
        if lib_oracle is None:
            continue
        res = lib_oracle.lookup_owned(
            r.get("artist") or "",
            r.get("album") or "",
            rgid=want_rgid or None,
            expected_tracks=r.get("track_count"),
            min_coverage=cfg.owned_coverage,
        )
        if res.album_id is not None:
            r["album_id"] = res.album_id
            meta = summarize(cfg, res.album_id)
            if meta:
                r["has_art"] = meta["has_art"]
                r["rgid"] = meta["rgid"] or want_rgid
                r["formats"] = meta["formats"]
                r["lossless"] = meta["lossless"]
                r["lossless_share"] = meta["lossless_share"]
                r["tracks"] = meta["tracks"]
                r["max_bitrate"] = meta["max_bitrate"]
                r["max_bitdepth"] = meta["max_bitdepth"]

    jobs_out = jobs_view.list(limit=6) if is_op else []
    return {
        "counts": counts,
        "sources": sc,
        "passes": passes,
        "events": events,
        "recent_done": recent_done,
        "library": lib,
        "jobs": jobs_out,
        "apply": cfg.apply,
        "interval": cfg.interval,
    }


def fetch_transfers(cfg: MusicScoutConfig, *, want_raw: bool = False) -> dict[str, Any]:
    """Read grabbed wants and enrich with live slskd download progress."""
    with MusicScoutState(cfg.state_db) as st:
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
        try:
            with slskd_client.SlskdClient(cfg.slskd_url, cfg.slskd_api_key, cfg=cfg) as client:
                dl = client.download_states()
                slskd_ok = True
                queue_active = sum(s["active"] for s in dl.values())
                for w in grabbed:
                    user_k = w.get("grabbed_username") or ""
                    raw_d = w.get("grabbed_dir") or ""
                    w["dl"] = dl.get((user_k, slskd_client.norm_dir(raw_d))) or dl.get((user_k, raw_d))
                if want_raw:
                    raw_dl = client.raw_download_summaries(limit=60)
        except slskd_client.SlskdError as exc:
            log.warning("transfers fetch failed: %s", exc)
    return {
        "grabbed": grabbed,
        "queue_active": queue_active,
        "slskd_ok": slskd_ok,
        "raw": raw_dl,
    }


def recent_passes(cfg: MusicScoutConfig, *, limit: int, is_op: bool) -> list[dict]:
    with MusicScoutState(cfg.state_db) as st:
        return sanitize_passes(st.events.recent_passes_parsed(limit), is_op=is_op)


def list_events(
    cfg: MusicScoutConfig, *, limit: int, offset: int, kind: str
) -> dict[str, Any]:
    with MusicScoutState(cfg.state_db) as st:
        rows = st.events.events(limit=limit, offset=offset, kind=kind)
        kinds = st.events.event_kinds()
    return {"events": [dict(r) for r in rows], "kinds": kinds}


def set_apply_mode(cfg: MusicScoutConfig, target: bool) -> dict[str, Any]:
    ui_settings.save_apply_override(cfg, target)
    log.info("apply mode set to %s via UI", target)
    return {"apply": target}


def build_settings(cfg: MusicScoutConfig) -> dict[str, Any]:
    """Assemble ``/api/settings`` diagnostics payload."""
    _, hb = _read_heartbeat(cfg)
    last_sync = hb.get("sync") if isinstance(hb, dict) else None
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
    return {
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
    }


def list_services(cfg: MusicScoutConfig) -> dict[str, Any]:
    """Query container health of pipeline neighbours via ``DockerClient``."""
    d = DockerClient(cfg.docker_sock)
    if not d.available:
        return {"available": False, "services": []}
    if cfg.services:
        return {"available": True, "services": [d.state(n) for n in cfg.services]}
    music_scout_name = cfg.music_scout_container
    candidates = list(dict.fromkeys([
        music_scout_name,
        cfg.beets_container,
        cfg.slskd_container,
        cfg.navidrome_container,
        cfg.prowlarr_container,
    ]))
    out = []
    for name in candidates:
        st = d.state(name)
        if st.get("exists") or name == music_scout_name:
            out.append(st)
    return {"available": True, "services": out}


__all__ = [
    "build_pulse",
    "build_settings",
    "build_status",
    "fetch_transfers",
    "list_events",
    "list_services",
    "owned_album_summary",
    "recent_passes",
    "sanitize_passes",
    "set_apply_mode",
]
