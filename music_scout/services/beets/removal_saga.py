"""The removal saga: library removal and undo jobs, from start to settlement.

A removal runs as a ``kind="library"`` job in the beets container (the
bundled helper, see ``removal_helper``). The music-scout-side bookkeeping that
belongs with it — parking open wants, blocking, unfollowing, writing the
event feed — happens here, so every entry point (UI, CLI) gets identical
semantics. It follows the job's OUTCOME, not its start: reserve when the job
starts (start_removal), then confirm or compensate when it finishes
(on_library_job, the finalizer). Undo jobs start and settle here too. A
removal or undo asked for from the UI starts only once the beets
container's storage passes the preflight, and a removal only if the
library still matches the plan the user confirmed.

Layer 4.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from music_scout.core.config import MusicScoutConfig
from music_scout.core.refusal import Refusal, Refused
from music_scout.data import blocklist_admin
from music_scout.data.removal import (
    helper as removal_helper,
)
from music_scout.data.removal import (
    plan as removal_plan,
)
from music_scout.data.removal import (
    runs as removal_runs,
)
from music_scout.data.removal.library_remove import HUGE, Request, Result
from music_scout.data.state import MusicScoutState
from music_scout.infra.dockerctl import DockerClient
from music_scout.services.beets import cmd as beetcmd

if TYPE_CHECKING:
    from music_scout.services.jobs.manager import Jobs

log = logging.getLogger("music_scout.removal_saga")


def _park_note(job_id: str) -> str:
    return f"parked by removal job {job_id}"


def start_removal(cfg: MusicScoutConfig, jobs: Jobs, plan: dict, *, block: bool,
                  reason: str, requested_by: str, drop_wants: bool = True,
                  unfollow: bool = True, allow_huge: bool = False) -> dict:
    """Start the beets-side job and RESERVE the music-scout-side effects.

    Side effects follow the job's outcome, not its start, so a fast refusal
    never leaves wants dropped or artists logged as removed:

      reserve     now        park open wants under a marker tied to this job
      confirm     on ok      block (if asked), unfollow, log "removed"
      compensate  on refuse  restore the parked wants, log "removal_failed"

    The reserve step exists so no pass can re-download the artist in the
    window between "job started" and "files moved". on_library_job (the
    kind="library" finalizer) does the confirm/compensate half."""
    t = Request.from_record(plan["targets"])
    job_id = jobs.new_id("library")
    extra_args: list[str] = []
    for a in t.artists:
        extra_args.append(f"--artist={a}")
    for aid in t.album_ids:
        extra_args += ["--album-id", str(aid)]
    for iid in t.item_ids:
        extra_args += ["--item-id", str(iid)]
    # the job refuses, before touching anything, if the targets no longer
    # resolve to exactly what this plan showed
    extra_args += ["--apply", f"--requested-by={requested_by or 'ui'}", "--job-id", job_id,
                   "--expect-fingerprint", plan["fingerprint"]]
    if reason:
        extra_args.append(f"--reason={reason[:200]}")
    if allow_huge:
        extra_args.append("--allow-huge")
    argv, env = removal_helper.exec_spec(cfg, extra_args)
    label = removal_plan.label(plan)
    # artist-wide parking ONLY for explicit artist targets — an album
    # removal must not park the artist's other wants
    park_keys = removal_plan.park_keys(plan, backend=cfg.library_backend)
    side_plan = {"drop_wants": bool(drop_wants), "unfollow": bool(unfollow),
                 "artists": t.artists, "park_keys": park_keys,
                 "label": label, "tracks": plan["tracks"],
                 "album_rows": plan["album_rows"], "block": bool(block),
                 "reason": reason, "requested_by": requested_by or "ui"}

    parked = 0
    if drop_wants:
        with MusicScoutState(cfg.state_db) as st:
            parked = st.want_status.park_wants(t.artists, park_keys, _park_note(job_id))

    try:
        res = jobs.start_beets(
            kind="library", title=f"Remove {label}", argv=argv, mode="apply",
            env=env,
            meta={"op": "remove", "artists": t.artists, "album_ids": t.album_ids[:50],
                  "item_ids": t.item_ids[:50], "tracks": plan["tracks"],
                  "album_rows": plan["album_rows"], "block": block, "reason": reason,
                  "requested_by": requested_by, "fingerprint": plan["fingerprint"],
                  "side": side_plan},
            exclusive=beetcmd.LIBRARY_MUTATE, job_id=job_id)
    except BaseException:
        if drop_wants and parked:
            with MusicScoutState(cfg.state_db) as st:
                st.want_status.restore_parked(_park_note(job_id))
        raise
    if not res["ok"]:
        if drop_wants and parked:
            with MusicScoutState(cfg.state_db) as st:
                st.want_status.restore_parked(_park_note(job_id))
        return res

    verb = "queued" if res["job"].get("status") == "queued" else "started"
    with MusicScoutState(cfg.state_db) as st:
        st.events.log_event("removal", label, "",
                     f"{verb} by {requested_by or 'ui'} · {plan['tracks']} tracks"
                     f" · {plan['album_rows']} albums{' · block' if block else ''}"
                     f"{' · ' + reason if reason else ''} · job {job_id}")
    res["side"] = {"wants_parked": parked, "unfollowed": [],
                   "queued": res["job"].get("status") == "queued",
                   "deferred": "unfollow and the event feed land when the job finishes"}
    return res


def _run_for_job(cfg: MusicScoutConfig, job: dict, side: dict) -> dict | None:
    """When a job died without a RESULT line (killed / lost), look for the
    manifest it may have written: exact job_id first, then legacy fallback."""
    if not job.get("started_ts"):
        return None
    runs = removal_runs.removals(cfg, limit=30)
    for s in runs:
        if s.get("broken"):
            continue
        if s.get("job_id") == job["id"]:
            return s
    want = set(side.get("artists") or [])
    for s in runs:
        if s.get("broken") or s.get("job_id"):
            continue
        if (s.get("ts") or 0) < job["started_ts"] - 5:
            continue
        if not s.get("moved_count"):
            continue
        got = set(Request.from_record(s["targets"]).artists)
        if want and got == want:
            return s
        if not want and s.get("requested_by") == side.get("requested_by"):
            return s
    return None


def _block_artists(cfg: MusicScoutConfig, job: dict, artists: list[str]) -> bool:
    """Blocklist the removed artists (native, or the automation directory's).
    Adding a name already listed is a no-op, so a retried finalizer is safe."""
    res = blocklist_admin.edit(cfg, DockerClient(cfg.docker_sock), add=artists, remove=[])
    if not res["ok"]:
        log.warning("blocklist update failed after removal %s: %s", job["id"], res.get("error"))
    return bool(res["ok"])


def _asks_block(side: dict) -> bool:
    return bool(side.get("block") and side.get("artists"))


def _changed_library(result: dict, run: dict | None) -> bool:
    """Whether the run changed beets — moved a file or dropped an album — by
    its RESULT or, when it died without one, by the record it left (*run*).
    Only such a run is confirmed; any other is compensated."""
    if result:
        return bool(result.get(Result.MOVED) or result.get(Result.ALBUMS_REMOVED))
    return bool(run and (run["moved_count"] or run["albums"]))


def _counts(result: dict) -> str:
    missing = int(result.get(Result.MISSING) or 0)
    errors = int(result.get(Result.ERRORS) or 0)
    return (f"{result.get(Result.MOVED, '?')} tracks → quarantine"
            f" · {result.get(Result.ALBUMS_REMOVED, '?')} albums"
            f"{f' · {missing} missing files kept in beets' if missing else ''}"
            f"{f' · {errors} errors' if errors else ''}")


def _removal_detail(result: dict, blocked: bool, unfollowed: list[str], side: dict) -> str:
    """The detail of a confirmed removal's "removed" event."""
    block = " · blocked" if blocked else " · blocklist update failed" if _asks_block(side) else ""
    return (f"{_counts(result)}{block}{' · unfollowed' if unfollowed else ''}"
            f" · by {side.get('requested_by') or 'ui'}{' · ' + side['reason'] if side.get('reason') else ''}")


def _job_label(job: dict, side: dict) -> str:
    return side.get("label") or job.get("title") or job["id"]


def _unfollow(st: MusicScoutState, side: dict) -> list[str]:
    if not (side.get("unfollow") and side.get("artists")):
        return []
    low = {n.casefold() for n in side["artists"]}
    return [row["name"] for row in st.artists.followed_artists()
            if row["name"].casefold() in low and st.artists.unfollow_artist(row["mbid"])]


def _confirm(st: MusicScoutState, job: dict, side: dict, result: dict, blocked: bool) -> None:
    label = _job_label(job, side)
    detail = _removal_detail(result, blocked, _unfollow(st, side), side)
    for name in side.get("artists") or [None]:
        st.events.log_event("removed", name or "", "" if name else label, detail)
    if job["status"] != "ok" or result.get(Result.OK) is False:
        st.events.log_event("removal_incomplete", label, "",
                     f"job {job['id']} ended {job['status']} after moving files"
                     " — wants stay parked; check Library → Removed")
    log.info("removal %s confirmed: %s", job["id"], detail)


def _compensate(st: MusicScoutState, job: dict, side: dict, result: dict) -> None:
    label = _job_label(job, side)
    restored = st.want_status.restore_parked(_park_note(job["id"])) if side.get("drop_wants") else 0
    why = result.get(Result.ERROR) or (_counts(result) if result else (
        f"job {job['status']}"
        + (f" (exit {job.get('exit_code')})" if job.get("exit_code") is not None else "")))
    st.events.log_event("removal_failed", label, "",
                 f"{why} · {restored} parked want(s) restored · by {side.get('requested_by') or 'ui'}")
    log.warning("removal %s failed: %s (%d wants restored)", job["id"], why, restored)


def _finish_removal(jobs: Jobs, job: dict, meta: dict) -> str | None:
    """Confirm or compensate a finished removal. Returns the id of a
    compensated run that may have left files in quarantine (killed between
    moving a track and dropping its beets row), for the caller to undo."""
    cfg = jobs.cfg
    side = meta.get("side") or {}
    result = removal_helper.job_result(job) or {}
    run = None if result else _run_for_job(cfg, job, side)
    confirmed = _changed_library(result, run)
    # before the transaction: it may exec into the beets container
    blocked = confirmed and _asks_block(side) and _block_artists(cfg, job, side["artists"])
    with jobs.complete(job) as st:
        if confirmed:
            _confirm(st, job, side, result, blocked)
        else:
            _compensate(st, job, side, result)
    return run["id"] if run and not confirmed and run.get("unconfirmed_moves") else None


def _put_back(jobs: Jobs, job: dict, run_id: str) -> None:
    """Undo a compensated run that may have moved files: the undo returns
    exactly the files it moved and leaves the rest. If it cannot start, say
    where the files are."""
    res = start_undo(jobs.cfg, jobs, run_id, f"music-scout (job {job['id']} was compensated)")
    if res["ok"]:
        return
    log.warning("removal %s: could not undo run %s: %s", job["id"], run_id, res.get("error"))
    with MusicScoutState(jobs.cfg.state_db) as st:
        st.events.log_event("removal_incomplete", run_id, "",
                     f"job {job['id']} was killed after moving files; they may be in quarantine"
                     f" — undo run {run_id} in Library → Removed ({res.get('error')})")


def _finish_undo(jobs: Jobs, job: dict, meta: dict) -> None:
    result = removal_helper.job_result(job) or {}
    run_id = meta.get("removal") or ""
    who = meta.get("requested_by") or "ui"
    s = removal_runs.removal(jobs.cfg, run_id) or {}
    names = s.get("artists") or [run_id]
    with jobs.complete(job) as st:
        if job["status"] == "ok" and result.get(Result.OK):
            for name in names:
                st.events.log_event("restored", name, "",
                             f"undo of {run_id} · {result.get(Result.FILES, '?')} files"
                             f" · {result.get(Result.ITEMS_RESTORED, '?')} tracks"
                             f" · {result.get(Result.ALBUMS_RESTORED, '?')} albums · by {who}")
        else:
            st.events.log_event("undo_failed", names[0] if names else run_id, "",
                         f"undo of {run_id}: {result.get(Result.ERROR) or job['status']} · by {who}")


def on_library_job(jobs: Jobs, job: dict) -> None:
    """Finalizer for kind="library": the confirm/compensate half of
    start_removal and start_undo. Registered in ``job_finalizers.REGISTRY`` (Layer 4),
    which also drops the library views once the job finishes. Jobs retries a
    finalizer, so its effects go through ``jobs.complete(job)`` and land once; the
    blocklist add before it is idempotent."""
    meta = job.get("meta") or {}
    op = meta.get("op")
    if op == "remove":
        run_id = _finish_removal(jobs, job, meta)
        if run_id:
            _put_back(jobs, job, run_id)
    elif op == "undo":
        _finish_undo(jobs, job, meta)


def start_undo(cfg: MusicScoutConfig, jobs: Jobs, run_id: str, requested_by: str) -> dict:
    s = removal_runs.removal(cfg, run_id)
    if not s:
        return {"ok": False, "error": "unknown removal"}
    if s.get("undone_ts"):
        return {"ok": False, "error": "already undone"}
    argv, env = removal_helper.exec_spec(cfg, ["--undo", s["manifest"], "--apply"])
    res = jobs.start_beets(
        kind="library", title=f"Undo removal · {', '.join(s['artists'][:2]) or run_id}",
        argv=argv,
        mode="apply",
        env=env,
        meta={"op": "undo", "removal": run_id, "requested_by": requested_by},
        exclusive=beetcmd.LIBRARY_MUTATE)
    if res["ok"]:
        # "restored" is logged by the finalizer once the files are back.
        verb = "queued" if res["job"].get("status") == "queued" else "started"
        with MusicScoutState(cfg.state_db) as st:
            st.events.log_event("undo", ", ".join(s["artists"][:3]) or run_id, "",
                         f"undo of {run_id} {verb} by {requested_by or 'ui'} · job {res['job']['id']}")
    return res


def _require_storage(cfg: MusicScoutConfig, need_bytes: int = 0) -> None:
    pf = removal_helper.preflight(cfg, force=True, need_bytes=need_bytes)
    if not pf.get("ok"):
        raise Refused(Refusal.CONFLICT,
                      f"storage is not ready in the beets container — {pf.get('error')}",
                      preflight=pf)


def prepare_removal(cfg: MusicScoutConfig, artists: list[str], album_ids: list[int],
                    item_ids: list[int]) -> dict:
    """The plan of a removal about to be applied: refused when it matches
    nothing or the storage it needs is not ready."""
    from music_scout.data.library.libquery import facade as libquery

    caps = libquery.capabilities(cfg)
    if not caps.supports_mutations:
        raise Refused(
            Refusal.UNSUPPORTED,
            f"library backend '{caps.name}' does not support library removals",
        )
    plan = removal_plan.build(cfg, artists, album_ids, item_ids)
    if plan["empty"]:
        raise Refused(Refusal.INVALID, "nothing matched — exact names/ids only")
    _require_storage(cfg, plan.get("est_bytes", 0))
    return plan


def start_confirmed_removal(cfg: MusicScoutConfig, jobs: Jobs, plan: dict, *,
                            confirm_fingerprint: object, confirm_tracks: int,
                            allow_huge: bool, block: bool, reason: str, requested_by: str,
                            drop_wants: bool, unfollow: bool) -> dict:
    """start_removal, once the user has confirmed exactly this plan (its
    fingerprint and track count) and, past HUGE tracks, its size."""
    if confirm_fingerprint != plan["fingerprint"] or confirm_tracks != plan["tracks"]:
        raise Refused(Refusal.CONFLICT, "the library changed since the preview — review again",
                      plan={k: v for k, v in plan.items() if k != "albums"})
    if plan["too_many"] and not allow_huge:
        raise Refused(Refusal.INVALID,
                      f"{plan['tracks']} tracks exceeds {HUGE}; confirm allow_huge to proceed")
    return start_removal(cfg, jobs, plan, block=block, reason=reason, requested_by=requested_by,
                         drop_wants=drop_wants, unfollow=unfollow, allow_huge=allow_huge)


def undo_removal(cfg: MusicScoutConfig, jobs: Jobs, run_id: str, requested_by: str) -> dict:
    """start_undo, once the storage passes the preflight."""
    from music_scout.data.library.libquery import facade as libquery

    caps = libquery.capabilities(cfg)
    if not caps.supports_mutations:
        raise Refused(
            Refusal.UNSUPPORTED,
            f"library backend '{caps.name}' does not support removal undo",
        )
    _require_storage(cfg)
    return start_undo(cfg, jobs, run_id, requested_by)


def undo_jobs(jobs: Jobs, run_id: str) -> list[dict]:
    """The latest undo jobs of a removal run."""
    return [
        j
        for j in jobs.list(limit=60, kind="library")
        if j["meta"].get("removal") == run_id
    ][:5]


__all__ = [
    "on_library_job",
    "prepare_removal",
    "start_confirmed_removal",
    "start_removal",
    "start_undo",
    "undo_jobs",
    "undo_removal",
]
