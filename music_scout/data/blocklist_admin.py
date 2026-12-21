"""Blocklist administration: the blocklist as the UI views and edits it.

``blocklist`` reads the list and writes the native one; this module edits
whichever list is live — natively in ``/state``, or through
``blocklist_ctl.py`` in the beets container when an external automation
directory is mounted — parks the open wants of newly blocked artists, and
records an operator's edit in the event feed.

Layer 2.
"""
from __future__ import annotations

import json

from music_scout.core import config as music_scout_config
from music_scout.core import domain
from music_scout.core.config import MusicScoutConfig
from music_scout.data import blocklist
from music_scout.data.state import MusicScoutState
from music_scout.infra.dockerctl import DockerClient, DockerError


def view(cfg: MusicScoutConfig, q: str = "") -> dict:
    names = blocklist.entries(cfg)
    if q:
        ql = q.casefold()
        names = [n for n in names if ql in n.casefold()]
    return {"entries": names, "count": blocklist.size(cfg), "available": blocklist.available(cfg),
            "path": str(blocklist.path(cfg))}


def edit(cfg: MusicScoutConfig, docker: DockerClient, *, add: list[str],
         remove: list[str]) -> dict:
    """Update the artist blocklist — natively in ``/state`` when no external
    beets automation directory is mounted, or via ``blocklist_ctl.py`` inside
    the beets container when one is present."""
    out: dict = {"ok": True, "added": [], "skipped": [], "removed": [], "missing": []}
    if not blocklist.uses_external(cfg):
        try:
            add_clean = [n.strip() for n in add if n and n.strip()][:200]
            rem_clean = [n.strip() for n in remove if n and n.strip()][:200]
            if add_clean:
                added, skipped, total = blocklist.add_entries(add_clean, cfg)
                out["added"] = added
                out["skipped"] = skipped
                out["count"] = total
            if rem_clean:
                removed, missing, total = blocklist.remove_entries(rem_clean, cfg)
                out["removed"] = removed
                out["missing"] = missing
                out["count"] = total
            if "count" not in out:
                out["count"] = blocklist.size(cfg)
            return out
        except OSError as exc:
            return {**out, "ok": False, "error": str(exc)}

    if not docker.available:
        return {"ok": False, "error": "docker socket not mounted"}
    changed = False
    try:
        for op, names in (("add", add), ("remove", remove)):
            names = [n.strip() for n in names if n and n.strip()][:200]
            if not names:
                continue
            try:
                res = docker.exec_run(
                    cfg.beets_container,
                    [
                        cfg.beets_python,
                        music_scout_config.beets_job_script(cfg, "blocklist_ctl.py"),
                        "--json", op, "--", *names,
                    ],
                    user=cfg.beets_exec_user,
                    timeout=30,
                )
            except DockerError as exc:
                out["ok"] = False
                out["error"] = str(exc)
                return out
            try:
                payload = json.loads(res["output"].strip().splitlines()[-1])
            except (ValueError, IndexError):
                out["ok"] = False
                out["error"] = (
                    f"blocklist_ctl {op} rc={res['exit_code']}: {res['output'][:200]}"
                )
                return out
            if not payload.get("ok"):
                out["ok"] = False
                out["error"] = payload.get("error", "blocklist edit failed")
                return out
            changed = True
            for k in ("added", "skipped", "removed", "missing"):
                out[k] += payload.get(k, [])
            out["count"] = payload.get("count")
    finally:
        if changed:
            blocklist.invalidate()
    return out


def park_wants(cfg: MusicScoutConfig, names: list[str]) -> int:
    """Park open wants for freshly-blocked artists using normalized keys."""
    norm_keys = {domain.blocklist_norm(n) for n in names if domain.blocklist_norm(n)}
    if not norm_keys:
        return 0
    with MusicScoutState(cfg.state_db) as st:
        return st.want_status.drop_wants_for_blocked(norm_keys)


def apply_edit(cfg: MusicScoutConfig, *, add: list[str], remove: list[str], by: str) -> dict:
    """An operator's edit: change the list, park the wants of the artists it
    blocks and log who blocked or unblocked whom. A failed edit is returned
    as is (``ok`` false) and does nothing else."""
    res = edit(cfg, DockerClient(cfg.docker_sock), add=add, remove=remove)
    if not res.get("ok"):
        return res
    res["wants_parked"] = park_wants(cfg, res.get("added", []))
    with MusicScoutState(cfg.state_db) as st:
        for n in res.get("added", []):
            st.events.log_event(
                "blocked",
                n,
                "",
                f"added to the import blocklist by {by}",
            )
        for n in res.get("removed", []):
            st.events.log_event(
                "unblocked",
                n,
                "",
                f"removed from the import blocklist by {by}",
            )
    return res


__all__ = ["apply_edit", "edit", "park_wants", "view"]
