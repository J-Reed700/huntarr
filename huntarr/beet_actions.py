"""The library page's beet commands: one-click actions on an album, a track
or an artist, and the guarded ``beet modify``.

Each builds its command through ``beetcmd``'s policy, passes the blast-radius
guard (``beetsops.guard_mutation``) before it applies anything, and runs
as a ``kind="beet"`` job. Like the guard, each answers ``(status, body)``.

Layer 4.
"""
from __future__ import annotations

import shlex
from typing import TYPE_CHECKING, Any

from huntarr import beetcmd, beetsops, libquery
from huntarr.config import HuntarrConfig
from huntarr.dockerctl import DockerClient

if TYPE_CHECKING:
    from huntarr.jobs import Jobs

# The beet commands the library page offers as one-click actions.
ACTIONS = frozenset({
    "fetchart",
    "embedart",
    "write",
    "mbsync",
    "move",
    "update",
    "replaygain",
    "lyrics",
    "lastgenre",
    "scrub",
    "fingerprint",
    "clearart",
    "ftintitle",
})


def _error(status: int, msg: str) -> tuple[int, dict[str, Any]]:
    return status, {"error": msg}


def _started(res: dict) -> tuple[int, dict[str, Any]]:
    return (200 if res["ok"] else 409), res


def start_action(cfg: HuntarrConfig, jobs: Jobs, action: str, *, album_id: int, item_id: int,
                 artist: str, force: bool, allow_all: bool,
                 confirm_count: int) -> tuple[int, dict[str, Any]]:
    """Run one of ACTIONS on an album, a track or every album of an artist."""
    if action not in ACTIONS:
        return _error(400, f"action must be one of {sorted(ACTIONS)}")
    if album_id:
        query, label = f"album_id:{album_id}", f"album {album_id}"
        a = libquery.album(cfg, album_id)
        if a:
            label = f"{a['artist']} — {a['album']}"
    elif item_id:
        query, label = f"id:{item_id}", f"track {item_id}"
    elif artist:
        # Quote safely so apostrophes/spaces (e.g. Guns N' Roses) stay one token.
        query, label = shlex.quote(f"albumartist:{artist}"), artist
    else:
        return _error(400, "album_id, item_id or artist required")
    opts: dict = {}
    if force:
        opts["-f"] = True
    if not item_id and action in ("lastgenre", "replaygain"):
        opts["-a"] = True
    try:
        argv = beetcmd.build(action, query=query, options=opts, apply=True)
    except beetcmd.PolicyError as exc:
        return _error(400, str(exc))
    if cfg.beets_console_available:
        err = beetsops.guard_mutation(
            cfg,
            DockerClient(cfg.docker_sock),
            argv,
            allow_all=allow_all,
            confirm_count=confirm_count,
        )
        if err is not None:
            return err
    return _started(jobs.start_beets(
        kind="beet",
        title=f"{action} · {label}",
        argv=beetcmd.beet_argv(cfg) + argv,
        mode="apply",
        meta={
            "album_id": album_id or None,
            "item_id": item_id or None,
            "artist": artist or None,
            "query": query,
            "cmd": action,
        },
        exclusive=beetcmd.LIBRARY_MUTATE,
    ))


def start_modify(cfg: HuntarrConfig, jobs: Jobs, *, album_id: int, item_ids: list[int] | None,
                 query: str, mods: object, album: bool, no_move: bool, no_write: bool,
                 apply: bool, allow_all: bool, confirm_count: int) -> tuple[int, dict[str, Any]]:
    """Guarded `beet modify`: enforces blast-radius count + confirm_count on apply.
    The tracks are *album_id*'s, else *item_ids* (None when not given), else *query*'s."""
    if album_id:
        query = f"album_id:{album_id}"
    elif item_ids is not None:
        query = " , ".join(f"id:{i}" for i in item_ids)
    if not query:
        return _error(400, "query, album_id or item_ids required")
    if not isinstance(mods, dict) or not mods:
        return _error(400, "mods {field: value} required")
    positional = []
    for k, v in mods.items():
        if not str(k).replace("_", "").isalnum():
            return _error(400, f"bad field {k!r}")
        if v is None or v == "":
            positional.append(f"{k}!")
        else:
            positional.append(f"{k}={v}")
    opts = {
        "-a": album,
        "-M": no_move,
        "-W": no_write,
    }
    try:
        argv = beetcmd.build(
            "modify", query=query, options=opts, positional=positional, apply=apply
        )
    except (beetcmd.PolicyError, ValueError) as exc:
        return _error(400, str(exc))

    if apply:
        if not cfg.beets_console_available:
            return _error(503, "docker socket not mounted")
        err = beetsops.guard_mutation(
            cfg,
            DockerClient(cfg.docker_sock),
            argv,
            allow_all=allow_all,
            confirm_count=confirm_count,
        )
        if err is not None:
            return err

    label = query if len(query) < 60 else query[:57] + "…"
    return _started(jobs.start_beets(
        kind="beet",
        title=f"modify · {label}",
        argv=beetcmd.beet_argv(cfg) + argv,
        mode="apply" if apply else "dry-run",
        meta={
            "album_id": album_id or None,
            "query": query,
            "mods": mods,
            "cmd": "modify",
        },
        exclusive=beetcmd.LIBRARY_MUTATE if apply else f"beet:modify:{query}",
    ))


def album_jobs(jobs: Jobs, album_id: int) -> list[dict]:
    """The latest jobs these commands ran on an album."""
    return [
        j for j in jobs.list(limit=30) if j["meta"].get("album_id") == album_id
    ][:6]


__all__ = ["ACTIONS", "album_jobs", "start_action", "start_modify"]
