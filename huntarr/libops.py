"""Library mutations — the write side of the library manager.

huntarr itself still never touches media or the beets DB. Everything here
is either:

* a **plan**: a read-only walk of musiclibrary.db (libquery) that tells the
  UI exactly what a removal would touch, with a fingerprint the apply call
  must echo back (no "the list changed under me" surprises), or
* a **job** in the beets container running the bundled
  ``helpers/library_remove.py`` (journaled quarantine moves + row removal +
  manifest; it owns the RESULT keys read here), or
* an attached exec of ``jobs/blocklist_ctl.py`` for the blocklist.

The huntarr-side bookkeeping that belongs with a removal — parking open
wants, unfollowing, invalidating the owned-oracle, writing the event feed —
happens here too, so every entry point (UI, CLI) gets identical semantics.
It follows the job's OUTCOME, not its start (a saga: reserve → confirm or
compensate — see start_removal), and the UI asks the executor whether a
removal can run at all BEFORE queuing one (removal_preflight).
"""
from __future__ import annotations

import base64
import json
import logging
import threading
import time
import zlib
from pathlib import Path
from typing import TYPE_CHECKING

from huntarr import beetcmd, blocklist, config as huntarr_config, domain, libquery
from huntarr.config import HuntarrConfig
from huntarr.dockerctl import DockerClient, DockerError
from huntarr.helpers.library_remove import (
    HUGE, MANIFEST_NAME, PRUNE_SUBDIR, RUN_ID_RE, Entry, Manifest, Request, Result, RunPlan, Targets,
    fingerprint, load_run, space_needed,
)

if TYPE_CHECKING:
    from huntarr.jobs import Jobs
    from huntarr.state import HuntarrState

log = logging.getLogger("huntarr.libops")

TYPED_CONFIRM_TRACKS = 30         # UI: ask to type the name above this

_HELPER_BOOTSTRAP = (
    "import base64,os,sys,zlib;"
    "ns={'__name__':'__main__','__file__':'<huntarr:library_remove>'};"
    "exec(compile(zlib.decompress(base64.b64decode(os.environ.pop('_HUNTARR_HELPER_B64'))),ns['__file__'],'exec'),ns)"
)
_BUNDLED_HELPER_B64: str | None = None


def _bundled_removal_b64() -> str:
    global _BUNDLED_HELPER_B64
    if _BUNDLED_HELPER_B64 is None:
        src = (Path(__file__).resolve().parent / "helpers" / "library_remove.py").read_bytes()
        _BUNDLED_HELPER_B64 = base64.b64encode(zlib.compress(src, 9)).decode("ascii")
    return _BUNDLED_HELPER_B64


def _removal_exec_spec(cfg: HuntarrConfig, extra_args: list[str]) -> tuple[list[str], dict[str, str]]:
    """Return ``(argv, env)`` executing the bundled ``library_remove.py`` in
    beets — always this copy, whose flags and RESULT keys this module uses,
    never a same-named script from the automation directory."""
    argv = [
        huntarr_config.beets_python_bin(cfg), "-c", _HELPER_BOOTSTRAP,
        "--music-root", cfg.effective_beets_music_root,
        "--quarantine-root", cfg.effective_beets_quarantine_root,
    ]
    fstype = (getattr(cfg, "storage_fstype", "") or "").strip()
    if fstype:
        argv += ["--required-fstype", fstype]
    argv += extra_args
    return argv, {"_HUNTARR_HELPER_B64": _bundled_removal_b64()}


def _parse_result_json(text: str) -> dict | None:
    """Extract the last ``RESULT {...}`` JSON payload from script/job output."""
    for line in reversed((text or "").splitlines()):
        if line.startswith("RESULT "):
            try:
                parsed = json.loads(line[7:])
                return parsed if isinstance(parsed, dict) else None
            except ValueError:
                return None
    return None


# --------------------------------------------------------------------------
# plan
# --------------------------------------------------------------------------

def _invalidate_library() -> None:
    from huntarr import library
    fn = getattr(library, "invalidate_library_cache", None)
    if callable(fn):
        fn()


# What removal_plan reads of each track and album a removal touches.
_PLAN_ITEM_COLUMNS = ("album_id", "albumartist", "artist", "album", "length", "bitrate", "format")
_PLAN_ALBUM_COLUMNS = ("albumartist", "album", "year")


def removal_plan(cfg: HuntarrConfig, artists: list[str], album_ids: list[int],
                 item_ids: list[int], *, sample: int = 40) -> dict:
    """What a removal would touch. Pure read (mode=ro). Sizes are estimated
    from bitrate x length — a stat() per file over remote or FUSE storage would
    make a 2000-track artist plan take seconds; the job reports real bytes."""
    request = _removal_request(artists, album_ids, item_ids)
    targets = libquery.removal_targets(cfg, request.artists, request.album_ids, request.item_ids,
                                       item_columns=_PLAN_ITEM_COLUMNS, album_columns=_PLAN_ALBUM_COLUMNS)
    items, full = targets.items, targets.full
    rows = _album_rows(targets)
    artist_names = sorted({str(a["artist"]) for a in rows if a["artist"]} | set(request.artists),
                          key=str.casefold)
    return {
        "targets": request.to_record(),
        "artists": artist_names,
        "tracks": len(items), "album_rows": len(full), "partial_albums": len(targets.partial),
        "lossless": sum(map(_is_lossless, items.values())),
        "est_bytes": int(sum(map(_est_bytes, items.values()))),
        "albums": rows[:sample], "all_album_ids": sorted(full), "all_rgids": _release_groups(targets),
        "albums_total": len(rows),
        "fingerprint": fingerprint(targets),
        "too_many": len(items) > HUGE,
        "typed_confirm": bool(request.artists) or len(items) > TYPED_CONFIRM_TRACKS,
        "blocked": sorted(blocklist.blocked_set(artist_names, cfg), key=str.casefold),
        "empty": not items and not full,
    }


def _removal_request(artists: list[str], album_ids: list[int], item_ids: list[int]) -> Request:
    """A removal request as a plan keeps it: names trimmed, ids positive,
    each list without repeats and capped."""
    return Request([a for a in dict.fromkeys(a.strip() for a in artists) if a][:50],
                   sorted({int(a) for a in album_ids if int(a) > 0})[:2000],
                   sorted({int(i) for i in item_ids if int(i) > 0})[:HUGE + 1])


def _is_lossless(item: dict) -> bool:
    return (item["format"] or "").upper() in domain.LOSSLESS_FORMATS


def _est_bytes(item: dict) -> float:
    """A track's size from its length and bitrate (a typical one when beets has none)."""
    bitrate = item["bitrate"] or (900_000 if _is_lossless(item) else 256_000)
    return (item["length"] or 0) * bitrate / 8.0


def _album_rows(targets: Targets) -> list[dict]:
    """A plan's row per album the removal touches (0: tracks with no album),
    by artist, year and title: the tracks it loses and their estimated
    bytes, whether it goes whole, and if not how many tracks beets has."""
    rows: dict[int, dict] = {}
    for item in targets.items.values():
        aid = item["album_id"] or 0
        if aid not in rows:
            total = targets.counts.get(aid) if aid in targets.partial else None
            rows[aid] = _album_row(targets, aid, item["albumartist"] or item["artist"], item["album"], total)
        rows[aid]["tracks"] += 1
        rows[aid]["bytes"] += _est_bytes(item)
    for aid in targets.full:
        if aid not in rows and aid in targets.albums:
            album = targets.albums[aid]
            rows[aid] = _album_row(targets, aid, album["albumartist"], album["album"], 0)
    ordered = sorted(rows.values(), key=lambda a: (str(a["artist"] or "").casefold(),
                                                    a["year"] or 0, str(a["album"] or "").casefold()))
    for a in ordered:
        a["bytes"] = int(a["bytes"])
    return ordered


def _album_row(targets: Targets, aid: int, artist: str | None, name: str | None, total: int | None) -> dict:
    album = targets.albums.get(aid, {})
    return {"album_id": aid, "artist": artist or "", "album": name, "year": album.get("year"),
            "rgid": album.get("rgid"), "has_art": album.get("has_art"),
            "tracks": 0, "bytes": 0.0, "full": aid in targets.full, "total": total}


def _release_groups(targets: Targets) -> list[str]:
    """The release groups of the albums a removal empties."""
    return sorted({str(targets.albums[aid]["rgid"]) for aid in targets.full
                   if targets.albums.get(aid, {}).get("rgid")})


# --------------------------------------------------------------------------
# apply
# --------------------------------------------------------------------------

def _park_note(job_id: str) -> str:
    return f"parked by removal job {job_id}"


def plan_park_keys(plan: dict) -> list[str]:
    """Canonical want keys associated with the full albums in a removal plan."""
    all_album_ids = plan.get("all_album_ids")
    if all_album_ids is None:
        all_album_ids = [
            a["album_id"] for a in plan.get("albums", []) if a.get("full") and a.get("album_id")
        ]
    keys = [
        f"{k}:beets:{aid}"
        for aid in all_album_ids
        if aid
        for k in ("gapfill", "upgrade")
    ]
    keys += [f"recovery:a{aid}" for aid in all_album_ids if aid]
    all_rgids = plan.get("all_rgids")
    if all_rgids is None:
        all_rgids = [
            a["rgid"] for a in plan.get("albums", []) if a.get("full") and a.get("rgid")
        ]
    for rgid in all_rgids:
        if rgid:
            keys.append(f"request:rg:{rgid}")
            keys.append(f"release:rg:{rgid}")
    return keys


def start_removal(cfg: HuntarrConfig, jobs: Jobs, plan: dict, *, block: bool,
                  reason: str, requested_by: str, drop_wants: bool = True,
                  unfollow: bool = True, allow_huge: bool = False) -> dict:
    """Start the beets-side job and RESERVE the huntarr-side effects.

    Side effects follow the job's outcome, not its start, so a fast refusal
    never leaves wants dropped or artists logged as removed:

      reserve     now        park open wants under a marker tied to this job
      confirm     on ok      block (if asked), unfollow, log "removed", invalidate caches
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
    argv, env = _removal_exec_spec(cfg, extra_args)
    label = _label(plan)
    # artist-wide parking ONLY for explicit artist targets — an album
    # removal must not park the artist's other wants
    park_keys = plan_park_keys(plan)
    side_plan = {"drop_wants": bool(drop_wants), "unfollow": bool(unfollow),
                 "artists": t.artists, "park_keys": park_keys,
                 "label": label, "tracks": plan["tracks"],
                 "album_rows": plan["album_rows"], "block": bool(block),
                 "reason": reason, "requested_by": requested_by or "ui"}

    from huntarr.state import HuntarrState
    parked = 0
    if drop_wants:
        with HuntarrState(cfg.state_db) as st:
            parked = st.park_wants(t.artists, park_keys, _park_note(job_id))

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
            with HuntarrState(cfg.state_db) as st:
                st.restore_parked(_park_note(job_id))
        raise
    if not res["ok"]:
        if drop_wants and parked:
            with HuntarrState(cfg.state_db) as st:
                st.restore_parked(_park_note(job_id))
        return res

    with HuntarrState(cfg.state_db) as st:
        st.log_event("removal", label, "",
                     f"started by {requested_by or 'ui'} · {plan['tracks']} tracks"
                     f" · {plan['album_rows']} albums{' · block' if block else ''}"
                     f"{' · ' + reason if reason else ''} · job {job_id}")
    res["side"] = {"wants_parked": parked, "unfollowed": [],
                   "deferred": "unfollow and the event feed land when the job finishes"}
    return res


def _run_for_job(cfg: HuntarrConfig, job: dict, side: dict) -> dict | None:
    """When a job died without a RESULT line (killed / lost), look for the
    manifest it may have written: exact job_id first, then legacy fallback."""
    runs = removals(cfg, limit=30)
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


def _finalized_key(job_id: str) -> str:
    return f"library_job_finalized:{job_id}"


def _claim_finalization(st: HuntarrState, job_id: str) -> bool:
    """Inside the finalizer's transaction: True only for the first run for
    *job_id*. Jobs may run a finalizer more than once; its effects land once."""
    key = _finalized_key(job_id)
    if st.get_meta(key):
        return False
    st.set_meta(key, str(int(time.time())))
    return True


def _block_artists(cfg: HuntarrConfig, job: dict, artists: list[str]) -> bool:
    """Blocklist the removed artists (native, or the automation directory's).
    Adding a name already listed is a no-op, so a retried finalizer is safe."""
    res = blocklist_edit(cfg, DockerClient(cfg.docker_sock), add=artists, remove=[])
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


def _unfollow(st: HuntarrState, side: dict) -> list[str]:
    if not (side.get("unfollow") and side.get("artists")):
        return []
    low = {n.casefold() for n in side["artists"]}
    return [row["name"] for row in st.followed_artists()
            if row["name"].casefold() in low and st.unfollow_artist(row["mbid"])]


def _confirm(st: HuntarrState, job: dict, side: dict, result: dict, blocked: bool) -> None:
    label = _job_label(job, side)
    detail = _removal_detail(result, blocked, _unfollow(st, side), side)
    for name in side.get("artists") or [None]:
        st.log_event("removed", name or "", "" if name else label, detail)
    if job["status"] != "ok" or result.get(Result.OK) is False:
        st.log_event("removal_incomplete", label, "",
                     f"job {job['id']} ended {job['status']} after moving files"
                     " — wants stay parked; check Library → Removed")
    log.info("removal %s confirmed: %s", job["id"], detail)


def _compensate(st: HuntarrState, job: dict, side: dict, result: dict) -> None:
    label = _job_label(job, side)
    restored = st.restore_parked(_park_note(job["id"])) if side.get("drop_wants") else 0
    why = result.get(Result.ERROR) or (_counts(result) if result else (
        f"job {job['status']}"
        + (f" (exit {job.get('exit_code')})" if job.get("exit_code") is not None else "")))
    st.log_event("removal_failed", label, "",
                 f"{why} · {restored} parked want(s) restored · by {side.get('requested_by') or 'ui'}")
    log.warning("removal %s failed: %s (%d wants restored)", job["id"], why, restored)


def _finish_removal(cfg: HuntarrConfig, job: dict, meta: dict) -> str | None:
    """Confirm or compensate a finished removal. Returns the id of a
    compensated run that may have left files in quarantine (killed between
    moving a track and dropping its beets row), for the caller to undo."""
    side = meta.get("side") or {}
    result = job_result(job) or {}
    run = None if result else _run_for_job(cfg, job, side)
    confirmed = _changed_library(result, run)
    from huntarr.state import HuntarrState
    with HuntarrState(cfg.state_db) as st:
        if st.get_meta(_finalized_key(job["id"])):
            return None
        # outside the transaction: it may exec into the beets container
        blocked = confirmed and _asks_block(side) and _block_artists(cfg, job, side["artists"])
        with st.transaction():
            if not _claim_finalization(st, job["id"]):
                return None
            if confirmed:
                _confirm(st, job, side, result, blocked)
            else:
                _compensate(st, job, side, result)
    _invalidate_library()
    blocklist.invalidate()
    return run["id"] if run and not confirmed and run.get("unconfirmed_moves") else None


def _put_back(jobs: Jobs, job: dict, run_id: str) -> None:
    """Undo a compensated run that may have moved files: the undo returns
    exactly the files it moved and leaves the rest. If it cannot start, say
    where the files are."""
    res = start_undo(jobs.cfg, jobs, run_id, f"huntarr (job {job['id']} was compensated)")
    if res["ok"]:
        return
    log.warning("removal %s: could not undo run %s: %s", job["id"], run_id, res.get("error"))
    from huntarr.state import HuntarrState
    with HuntarrState(jobs.cfg.state_db) as st:
        st.log_event("removal_incomplete", run_id, "",
                     f"job {job['id']} was killed after moving files; they may be in quarantine"
                     f" — undo run {run_id} in Library → Removed ({res.get('error')})")


def _finish_undo(cfg: HuntarrConfig, job: dict, meta: dict) -> None:
    result = job_result(job) or {}
    run_id = meta.get("removal") or ""
    who = meta.get("requested_by") or "ui"
    s = removal(cfg, run_id) or {}
    names = s.get("artists") or [run_id]
    from huntarr.state import HuntarrState
    with HuntarrState(cfg.state_db) as st, st.transaction():
        if not _claim_finalization(st, job["id"]):
            return
        if job["status"] == "ok" and result.get(Result.OK):
            for name in names:
                st.log_event("restored", name, "",
                             f"undo of {run_id} · {result.get(Result.FILES, '?')} files"
                             f" · {result.get(Result.ITEMS_RESTORED, '?')} tracks"
                             f" · {result.get(Result.ALBUMS_RESTORED, '?')} albums · by {who}")
        else:
            st.log_event("undo_failed", names[0] if names else run_id, "",
                         f"undo of {run_id}: {result.get(Result.ERROR) or job['status']} · by {who}")
    _invalidate_library()
    blocklist.invalidate()


def on_library_job(jobs: Jobs, job: dict) -> None:
    """Finalizer for kind="library": the confirm/compensate half of
    start_removal and start_undo. Wired into Jobs from Layer 5 composition roots."""
    meta = job.get("meta") or {}
    op = meta.get("op")
    if op == "remove":
        run_id = _finish_removal(jobs.cfg, job, meta)
        if run_id:
            _put_back(jobs, job, run_id)
    elif op == "undo":
        _finish_undo(jobs.cfg, job, meta)


# --------------------------------------------------------------------------
# preflight — ask the executor, don't guess
# --------------------------------------------------------------------------

_PREFLIGHT_LOCK = threading.Lock()
_PREFLIGHT: dict[tuple[str, str], tuple[float, dict]] = {}


def removal_preflight(cfg: HuntarrConfig, *, max_age: float = 30.0,
                      force: bool = False, need_bytes: int = 0) -> dict:
    """Can a removal run RIGHT NOW, according to the container that would run
    it? `library_remove.py --preflight` checks that both storage roots are
    live mounts of the union, the quarantine is writable and has room."""
    cache_key = (
        str(getattr(cfg, "beets_container", "beets")),
        cfg.effective_beets_quarantine_root,
    )
    with _PREFLIGHT_LOCK:
        now_mono = time.monotonic()
        cached = _PREFLIGHT.get(cache_key)
        if not force and cached and (now_mono - cached[0]) < max_age:
            res = dict(cached[1])
        else:
            docker = DockerClient(cfg.docker_sock)
            if not docker.available:
                res = {"ok": False, "error": "docker socket not mounted — beets console offline"}
            else:
                try:
                    pf_argv, pf_env = _removal_exec_spec(cfg, ["--preflight"])
                    r = docker.exec_run(
                        cfg.beets_container,
                        pf_argv,
                        user=huntarr_config.beets_exec_user_str(cfg),
                        timeout=25,
                        env=pf_env,
                    )
                    parsed = _parse_result_json(r["output"])
                    res = parsed if parsed is not None else {
                        "ok": False,
                        "error": f"preflight gave no RESULT (rc={r['exit_code']}): {r['output'][-200:]}",
                    }
                except DockerError as exc:
                    res = {"ok": False, "error": f"preflight failed: {exc}"}
            done_mono = time.monotonic()
            res["checked_ts"] = int(time.time())
            if res.get("ok"):
                _PREFLIGHT[cache_key] = (done_mono, dict(res))
    if res.get("ok") and need_bytes > 0:
        free = (res.get(Result.QUARANTINE) or {}).get(Result.FREE_BYTES)
        need = space_needed(need_bytes)
        if free is not None and free < need:
            return {**res, "ok": False,
                    "error": f"insufficient free space on quarantine ({free} < {need} bytes needed)"}
    return res


def _label(plan: dict) -> str:
    names = Request.from_record(plan["targets"]).artists
    if names:
        return names[0] if len(names) == 1 else f"{names[0]} +{len(names) - 1} artists"
    if plan["albums"]:
        a = plan["albums"][0]
        head = f"{a['artist']} — {a['album']}"
        if len(plan["albums"]) > 1 or plan["albums_total"] > 1:
            head += f" +{plan['albums_total'] - 1} albums"
        return head if plan["album_rows"] else f"{plan['tracks']} tracks ({head})"
    return f"{plan['tracks']} tracks"


# --------------------------------------------------------------------------
# removals (manifests) + undo
# --------------------------------------------------------------------------

def prune_root(cfg: HuntarrConfig) -> Path:
    return cfg.quarantine_dir / PRUNE_SUBDIR


def removals(cfg: HuntarrConfig, limit: int = 60) -> list[dict]:
    root = prune_root(cfg)
    out: list[dict] = []
    if not root.is_dir():
        return out
    try:
        runs = sorted((d for d in root.iterdir() if d.is_dir() and RUN_ID_RE.match(d.name)),
                      key=lambda d: d.name, reverse=True)
    except OSError:
        return out
    for d in runs[:limit]:
        m = load_run(d / MANIFEST_NAME)
        if not m:
            out.append({"id": d.name, "broken": True})
            continue
        out.append(_summary(m))
    return out


def _summary(m: dict) -> dict:
    res = m.get(Manifest.RESULT) or {}
    plan = RunPlan.from_record(m[Manifest.PLAN])
    moved_count = res.get(Result.MOVED)
    if moved_count is None:
        moved_count = sum(1 for e in m.get(Entry.ITEMS, []) if e.get(Entry.DONE))
    # Recorded and not failed, but its row never dropped: the file may be in quarantine.
    unconfirmed = sum(1 for e in m.get(Entry.ITEMS, []) if e.get(Entry.MOVED) and not e.get(Entry.DONE))
    return {
        "id": m.get(Manifest.ID), "job_id": m.get(Manifest.JOB_ID) or "",
        "ts": m.get(Manifest.TS), "requested_by": m.get(Manifest.REQUESTED_BY),
        "reason": m.get(Manifest.REASON), "artists": plan.artists or [],
        "tracks": moved_count,
        "moved_count": moved_count,
        "unconfirmed_moves": unconfirmed,
        "albums": res.get(Result.ALBUMS_REMOVED,
                          sum(1 for a in m.get(Entry.ALBUMS, []) if a.get(Entry.DONE))),
        "bytes": res.get(Result.BYTES, plan.bytes), "errors": len(m.get(Entry.ERRORS, [])),
        "undone_ts": m.get(Manifest.UNDONE_TS),
        "complete": bool(res), "targets": m.get(Manifest.TARGETS),
    }


def removal(cfg: HuntarrConfig, run_id: str) -> dict | None:
    if not RUN_ID_RE.match(run_id or ""):
        return None
    m = load_run(prune_root(cfg) / run_id / MANIFEST_NAME)
    if not m:
        return None
    s = _summary(m)
    s["items"] = [{"item_id": e.get(Entry.ITEM_ID), "src": e.get(Entry.SRC), "dst": e.get(Entry.DST),
                   "moved": e.get(Entry.MOVED), "error": e.get(Entry.ERROR),
                   "title": (e.get(Entry.ROW) or {}).get("title"),
                   "artist": (e.get(Entry.ROW) or {}).get("artist"),
                   "album": (e.get(Entry.ROW) or {}).get("album")}
                  for e in m.get(Entry.ITEMS, [])[:2000]]
    s["album_rows"] = [{"album_id": a.get(Entry.ALBUM_ID),
                        "artist": (a.get(Entry.ROW) or {}).get("albumartist"),
                        "album": (a.get(Entry.ROW) or {}).get("album"),
                        "year": (a.get(Entry.ROW) or {}).get("year"),
                        "art": bool(a.get(Entry.ART_DST))} for a in m.get(Entry.ALBUMS, [])]
    s["extras"] = len(m.get(Entry.EXTRAS, []))
    s["errors_detail"] = m.get(Entry.ERRORS, [])[:50]
    q_root = cfg.effective_beets_quarantine_root
    s["manifest"] = f"{q_root}/{PRUNE_SUBDIR}/{run_id}/{MANIFEST_NAME}"
    s["run_dir"] = f"{q_root}/{PRUNE_SUBDIR}/{run_id}"
    return s


def start_undo(cfg: HuntarrConfig, jobs: Jobs, run_id: str, requested_by: str) -> dict:
    s = removal(cfg, run_id)
    if not s:
        return {"ok": False, "error": "unknown removal"}
    if s.get("undone_ts"):
        return {"ok": False, "error": "already undone"}
    argv, env = _removal_exec_spec(cfg, ["--undo", s["manifest"], "--apply"])
    res = jobs.start_beets(
        kind="library", title=f"Undo removal · {', '.join(s['artists'][:2]) or run_id}",
        argv=argv,
        mode="apply",
        env=env,
        meta={"op": "undo", "removal": run_id, "requested_by": requested_by},
        exclusive=beetcmd.LIBRARY_MUTATE)
    if res["ok"]:
        # "restored" is logged by the finalizer once the files are back.
        from huntarr.state import HuntarrState
        with HuntarrState(cfg.state_db) as st:
            st.log_event("undo", ", ".join(s["artists"][:3]) or run_id, "",
                         f"undo of {run_id} started by {requested_by or 'ui'} · job {res['job']['id']}")
    return res


def job_result(job: dict) -> dict | None:
    """The `RESULT {...}` line a finished library job printed, if any."""
    if not job or job.get("status") == "running":
        return None
    return _parse_result_json(domain.tail_file(job["log"], lines=6))


# --------------------------------------------------------------------------
# blocklist
# --------------------------------------------------------------------------

def blocklist_view(q: str = "", cfg: HuntarrConfig | None = None) -> dict:
    names = blocklist.entries(cfg)
    if q:
        ql = q.casefold()
        names = [n for n in names if ql in n.casefold()]
    return {"entries": names, "count": blocklist.size(cfg), "available": blocklist.available(cfg),
            "path": str(blocklist.path(cfg))}


def blocklist_edit(cfg: HuntarrConfig, docker: DockerClient, *, add: list[str],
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
                        huntarr_config.beets_python_bin(cfg),
                        huntarr_config.beets_job_script(cfg, "blocklist_ctl.py"),
                        "--json", op, "--", *names,
                    ],
                    user=huntarr_config.beets_exec_user_str(cfg),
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


def blocklist_delta_for_wants(cfg: HuntarrConfig, names: list[str]) -> int:
    """Park open wants for freshly-blocked artists using normalized keys."""
    norm_keys = {domain.blocklist_norm(n) for n in names if domain.blocklist_norm(n)}
    if not norm_keys:
        return 0
    from huntarr.state import HuntarrState
    with HuntarrState(cfg.state_db) as st:
        return st.drop_wants_for_blocked(norm_keys)


__all__ = [
    "HUGE",
    "TYPED_CONFIRM_TRACKS",
    "blocklist_delta_for_wants",
    "blocklist_edit",
    "blocklist_view",
    "job_result",
    "on_library_job",
    "plan_park_keys",
    "removal",
    "removal_preflight",
    "removal_plan",
    "removals",
    "start_removal",
    "start_undo",
]
