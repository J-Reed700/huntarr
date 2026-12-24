"""Interactive Acoustic + MusicBrainz Album Re-Matcher service (Layer 4)."""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from huntarr import beetcmd, libquery
from huntarr import config as huntarr_config
from huntarr.config import HuntarrConfig
from huntarr.dockerctl import DockerClient, DockerError
from huntarr.ports import DockerPort
from huntarr.refusal import Refusal, Refused

if TYPE_CHECKING:
    from huntarr.jobs import Jobs

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)


def _require_rematch(cfg: HuntarrConfig) -> None:
    caps = libquery.capabilities(cfg)
    if not caps.supports_rematch:
        raise Refused(
            Refusal.UNSUPPORTED,
            f"library backend '{caps.name}' does not support interactive album re-matching",
        )
    if not cfg.beets_console_available:
        raise Refused(Refusal.UNAVAILABLE, "beets console / docker socket not mounted")


def preview_album_rematch(
    cfg: HuntarrConfig,
    docker: DockerPort | None,
    album_id: int,
    *,
    query_override: str = "",
    use_acoustid: bool = True,
) -> dict[str, Any]:
    """Run read-only candidate search + track-by-track Before/After diff for *album_id*."""
    _require_rematch(cfg)
    if album_id <= 0:
        raise Refused(Refusal.INVALID, "album_id must be a positive integer")
    dk: DockerPort = docker if docker is not None else DockerClient(cfg.docker_sock)
    script = huntarr_config.beets_job_script(cfg, "studio_rematch.py")
    argv = [cfg.beets_python, script, "--album-id", str(int(album_id)), "--preview", "--json"]
    if query_override.strip():
        argv += ["--query", query_override.strip()]
    if not use_acoustid:
        argv.append("--no-acoustid")
    try:
        res = dk.exec_run(cfg.beets_container, argv, timeout=180)
    except DockerError as exc:
        raise Refused(Refusal.UPSTREAM_FAILED, f"album rematch preview failed: {exc}") from exc
    raw = str(res.get("output") if "output" in res else (res.get("stdout") or "")).strip()
    idx = raw.find("{")
    if idx > 0:
        raw = raw[idx:]
    try:
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        raise Refused(Refusal.UPSTREAM_FAILED, f"invalid JSON from studio_rematch: {exc}") from exc
    exit_code = res.get("exit_code")
    if exit_code is None:
        exit_code = res.get("rc", 1)
    if int(exit_code) != 0 or not payload.get("ok"):
        err = payload.get("error") or (res.get("stderr") or raw or "rematch preview failed").strip()
        raise Refused(Refusal.UPSTREAM_FAILED, str(err)[:300])
    return payload


def apply_album_rematch(
    cfg: HuntarrConfig,
    jobs: Jobs,
    *,
    album_id: int,
    release_id: str,
) -> dict[str, Any]:
    """Apply a user-selected MusicBrainz release to *album_id* as a locked Studio job."""
    _require_rematch(cfg)
    if album_id <= 0:
        raise Refused(Refusal.INVALID, "album_id must be a positive integer")
    rid = (release_id or "").strip()
    if not _UUID_RE.fullmatch(rid):
        raise Refused(Refusal.INVALID, f"invalid MusicBrainz release_id: {release_id!r}")

    alb = libquery.album(cfg, album_id)
    label = f"{alb['artist']} — {alb['album']}" if alb else f"album #{album_id}"
    script = huntarr_config.beets_job_script(cfg, "studio_rematch.py")
    argv = [
        cfg.beets_python,
        script,
        "--album-id",
        str(int(album_id)),
        "--release-id",
        rid,
        "--apply",
    ]
    return jobs.start_beets(
        kind="studio",
        title=f"Re-match · {label}",
        argv=argv,
        mode="apply",
        exclusive=beetcmd.LIBRARY_MUTATE,
        meta={"action": "rematch", "album_id": album_id, "release_id": rid},
    )


__all__ = ["apply_album_rematch", "preview_album_rematch"]
