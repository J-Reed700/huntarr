"""Curated beets automation script catalogue, runners, rescan, and mutation guards.

Layer 4 — launches allowlisted scripts and guarded ``beet`` commands via ``Jobs``.
"""
from __future__ import annotations

import json
import re

from huntarr import beetcmd
from huntarr import config as huntarr_config
from huntarr.beets_watcher import resolve_source_dir
from huntarr.config import HuntarrConfig
from huntarr.dockerctl import DockerClient, DockerError
from huntarr.jobs import Jobs
from huntarr.refusal import Refusal, Refused


def _cfg_from_jobs(jobs: Jobs, cfg: HuntarrConfig | None = None) -> HuntarrConfig:
    return cfg if cfg is not None else jobs.cfg


def _exec_argv(script: str, cfg: HuntarrConfig) -> list[str]:
    """Prefix the configured interpreter so script file modes never matter."""
    path = huntarr_config.beets_job_script(cfg, script)
    if script.endswith(".py"):
        return [cfg.beets_python, path]
    if script.endswith(".sh"):
        return ["sh", path]
    return [path]


SCRIPTS: dict[str, dict] = {
    "maintenance": {
        "title": "Nightly maintenance (now)",
        "blurb": "DB backup → duplicates report → corrupt check → missing report → orphan prune → move → write → rescans → prune logs. flock-guarded; hours long.",
        "script": "maintenance.sh", "apply_flag": None, "tier": "maint",
    },
    "daily_summary": {
        "title": "Push daily summary",
        "blurb": "Send the daily library stats notification now.",
        "script": "daily_summary.sh", "apply_flag": None, "tier": "safe", "read_only": True,
    },
    "sweep_empty_dirs": {
        "title": "Sweep empty album dirs",
        "blurb": "Remove leaf dirs under the music library holding no audio (cover-only leftovers). Never touches a dir with a track.",
        "script": "sweep_empty_album_dirs.py", "apply_flag": "--apply", "tier": "safe",
    },
    "recover_quarantine": {
        "title": "Recover quarantine",
        "blurb": "Album-aware resolver over <date>/unverified: relocate into existing albums, import genuinely new ones, park verified duplicates. Never singletons.",
        "script": "recover_quarantine.py", "apply_flag": "--apply", "tier": "recovery",
        "accepts_date": True, "accepts_limit": True,
    },
    "quarantine_retry": {
        "title": "Retry autotag on quarantine",
        "blurb": "Move a bounded batch back into the live pipeline for another AcoustID/MusicBrainz pass (the weekly job, on demand).",
        "script": "quarantine_retry.sh", "apply_flag": None, "tier": "recovery",
        "accepts_date": True, "date_env": "RETRY_DATE",
    },
    "dedup_masters": {
        "title": "Collapse duplicate masters",
        "blurb": "Keep the best master per track (24-bit > 16-bit > bitrate), move the rest to quarantine recovery with a manifest. Skips ambiguous groups.",
        "script": "dedup_masters.py", "apply_flag": "--apply", "tier": "recovery",
        "accepts_limit": True,
    },
    "fix_missing_art": {
        "title": "Fill missing album art",
        "blurb": "fetchart + embedart for albums with no cover, time-boxed, through the HTTP-timeout wrapper (ImageMagick capped). Never overwrites existing art.",
        "script": "fix_missing_art.py", "apply_flag": "--apply", "tier": "safe",
        "accepts_limit": True,
    },
    "import_untracked": {
        "title": "Import untracked album dirs",
        "blurb": "beet import -A over album dirs on disk beets doesn't know about (skips /Singles/). duplicate_action: merge keeps it non-destructive.",
        "script": "batch_import_untracked.py", "apply_flag": "--apply", "tier": "safe",
        "accepts_limit": True,
    },
    "prune_orphan_rows": {
        "title": "Prune orphan DB rows",
        "blurb": "Rows whose file is gone. Journaled, mount + blast-radius circuit breakers; rows only, never files.",
        "script": "prune_orphan_rows.py", "apply_flag": "--apply", "tier": "safe",
    },
    "normalize_genres": {
        "title": "Normalize genres",
        "blurb": "Collapse casing/accent duplicates and 'X Music' suffixes into canonical genre spellings (in-process Library API; reversible).",
        "script": "normalize_genres.py", "apply_flag": "--apply", "tier": "safe",
        "accepts_limit": True,
    },
    "cleanup_lonetrack_comps": {
        "title": "Clean lone-track V/A comps",
        "blurb": "Move 1-track 'Various Artists' compilation rows to recovery on demand.",
        "script": "cleanup_lonetrack_comps.py", "apply_flag": "--apply", "tier": "recovery",
    },
    "consolidate_collab_artists": {
        "title": "Consolidate collab artists",
        "blurb": "Retag 'A & B' / 'A × B' ghost albumartists to the lead established artist. Never deletes.",
        "script": "consolidate_collab_artists.py", "apply_flag": "--apply", "tier": "safe",
        "accepts_limit": True,
    },
    "tag_from_audiomuse": {
        "title": "Tag BPM/mood from AudioMuse",
        "blurb": "Write BPM, mood and key from AudioMuse's analysis into file tags (provider-agnostic).",
        "script": "tag_from_audiomuse.py", "apply_flag": "--apply", "tier": "safe",
        "accepts_limit": True,
    },
    "sweep_corrupted": {
        "title": "Sweep corrupted files",
        "blurb": "Decode-check the library (workers capped) and quarantine files that fail. Dry-run reports only.",
        "script": "sweep_corrupted_files.py", "apply_flag": "--apply", "tier": "heavy",
        "accepts_limit": True,
    },
    "rg_backfill": {
        "title": "ReplayGain backfill",
        "blurb": "Compute ReplayGain for items still missing it (the nightly job, on demand).",
        "script": "rg_backfill.sh", "apply_flag": None, "tier": "heavy",
    },
    "repair_core_tags": {
        "title": "Repair core tags & whitespace",
        "blurb": "Fix format=NULL rows, trim/clean album & track whitespace, merge artist casing dupes, sync album genres to blank tracks, and unify split folders.",
        "script": "repair_core_tags.py", "apply_flag": "--apply", "tier": "safe",
        "accepts_limit": True,
    },
    "clean_junk_genres": {
        "title": "Strip junk genres",
        "blurb": "Remove placeholder/spam genre components (including 'Music', URLs, years, tracker IDs) while keeping real genres intact.",
        "script": "clean_junk_genres.py", "apply_flag": "--apply", "tier": "safe",
        "accepts_limit": True,
    },
    "consolidate_release_groups": {
        "title": "Consolidate duplicate release groups",
        "blurb": "Merge multi-edition albums sharing a MusicBrainz release group into one canonical edition (quarantines dupes with rollback manifest).",
        "script": "consolidate_release_groups.py", "apply_flag": "--apply", "tier": "recovery",
        "accepts_limit": True,
    },
    "merge_fragmented_singles": {
        "title": "Merge fragmented singles",
        "blurb": "Fold loose single-track album duplicates into matching full albums.",
        "script": "merge_fragmented_singles.py", "apply_flag": "--apply", "tier": "recovery",
        "accepts_limit": True,
    },
    "backfill_fingerprints": {
        "title": "Backfill AcoustID fingerprints",
        "blurb": "Compute chromaprint fingerprints (DB-only) for library tracks missing them so duplicate detection works accurately.",
        "script": "backfill_fingerprints.py", "apply_flag": None, "tier": "heavy",
    },
    "audit_album_art": {
        "title": "Audit cover art (duplicate/wrong art)",
        "blurb": "Detect same-artist byte-identical cover art collisions and verify against CoverArtArchive.",
        "script": "audit_album_art.py", "apply_flag": "--apply", "tier": "safe",
    },
    "lyrics_backfill": {
        "title": "Backfill lyrics",
        "blurb": "Fetch missing lyrics (lrclib/genius/musixmatch) and write into audio tags.",
        "script": "lyrics_backfill.py", "apply_flag": None, "tier": "heavy",
    },
    "studio_organize": {
        "title": "Organize folders & flush tags",
        "blurb": "Preview or apply canonical beet move + beet write + empty-dir sweep.",
        "script": "studio_organize.py", "apply_flag": "--apply", "tier": "safe",
    },
    "resilient_import": {
        "title": "Import a download dir",
        "blurb": "The watcher's own cascade (autotag → resolver → quarantine) on one directory.",
        "script": "resilient_import.py", "apply_flag": None, "tier": "safe", "internal": True,
    },
    "smart_merge": {
        "title": "Smart-merge partial album",
        "blurb": "Fill an existing partial album from a download dir by MB track id; dupes → quarantine, never deleted.",
        "script": "smart_merge_import.py", "apply_flag": "--apply", "tier": "recovery", "internal": True,
    },
}


def script_catalogue(jobs: Jobs, cfg: HuntarrConfig | None = None) -> dict:
    jobs_dir = _cfg_from_jobs(jobs, cfg).beets_automation_dir / "jobs"
    recent = jobs.list(limit=200, kind="script")
    latest: dict[str, dict] = {}
    for r in reversed(recent):
        latest[r["meta"].get("script", "")] = r
    out = []
    for sid, spec in SCRIPTS.items():
        if spec.get("internal"):
            continue
        if not (jobs_dir / spec["script"]).is_file():
            continue
        out.append({
            "id": sid, "title": spec["title"], "blurb": spec["blurb"],
            "dry_run": bool(spec["apply_flag"]), "tier": spec["tier"],
            "accepts_date": bool(spec.get("accepts_date")),
            "accepts_limit": bool(spec.get("accepts_limit")),
            "last": latest.get(sid),
        })
    return {"scripts": out}


def start_script(
    jobs: Jobs,
    script_id: str,
    *,
    apply: bool = False,
    date: str | None = None,
    limit: int | None = None,
    extra: list[str] | None = None,
    cfg: HuntarrConfig | None = None,
) -> dict:
    spec = SCRIPTS.get(script_id)
    if not spec:
        return {"ok": False, "error": f"unknown script {script_id!r}"}
    if spec.get("internal"):
        return {"ok": False, "error": f"script {script_id!r} is internal"}
    argv = _exec_argv(spec["script"], _cfg_from_jobs(jobs, cfg))
    env: dict[str, str] = {}
    if date:
        if not spec.get("accepts_date"):
            return {"ok": False, "error": "this job does not take a date"}
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            return {"ok": False, "error": "date must be YYYY-MM-DD"}
        if spec.get("date_env"):
            env[spec["date_env"]] = date
        else:
            argv += ["--date", date]
    if limit is not None:
        if not spec.get("accepts_limit"):
            return {"ok": False, "error": "this job does not take a limit"}
        lim = int(limit)
        if lim <= 0 or lim > 100_000:
            return {"ok": False, "error": "limit must be between 1 and 100000"}
        argv += ["--limit", str(lim)]
    allowed_flags: frozenset[str] = spec.get("allowed_flags") or frozenset()
    for tok in extra or []:
        tok_s = str(tok)
        if tok_s not in allowed_flags:
            return {"ok": False, "error": f"argument {tok_s!r} is not allowed for {script_id}"}
        argv.append(tok_s)
    if apply and spec["apply_flag"]:
        argv.append(spec["apply_flag"])
    mode = "apply" if (apply or not spec["apply_flag"]) else "dry-run"
    writes_library = mode == "apply" and not spec.get("read_only")
    return jobs.start_beets(
        kind="script", title=spec["title"], argv=argv,
        mode=mode, env=env or None,
        exclusive=beetcmd.LIBRARY_MUTATE if writes_library else f"script:{script_id}",
        meta={"script": script_id, "date": date, "limit": limit},
    )


def import_dir(
    cfg: HuntarrConfig, docker: DockerClient, jobs: Jobs,
    source_name: str, dirname: str,
) -> dict:
    res = resolve_source_dir(cfg, docker, source_name, dirname)
    if not res:
        return {"ok": False, "error": "unknown source/dir"}
    src, c_path = res
    spec = SCRIPTS["resilient_import"]
    argv = [*_exec_argv(spec["script"], cfg), c_path, "--mode", src["mode"], "--name", src["name"]]
    return jobs.start_beets(
        kind="script", title=f"Import {dirname}", argv=argv,
        mode="apply", exclusive=beetcmd.LIBRARY_MUTATE,
        meta={"script": "resilient_import", "dir": c_path, "source": source_name, "dirname": dirname},
    )


def smart_merge(
    cfg: HuntarrConfig, docker: DockerClient, jobs: Jobs,
    source_name: str, dirname: str, apply: bool,
) -> dict:
    res = resolve_source_dir(cfg, docker, source_name, dirname)
    if not res:
        return {"ok": False, "error": "unknown source/dir"}
    _, c_path = res
    spec = SCRIPTS["smart_merge"]
    argv = _exec_argv(spec["script"], cfg) + [c_path] + ([spec["apply_flag"]] if apply else [])
    return jobs.start_beets(
        kind="script", title=f"Smart-merge {dirname}",
        argv=argv, mode="apply" if apply else "dry-run",
        exclusive=beetcmd.LIBRARY_MUTATE if apply else f"merge:{c_path}",
        meta={"script": "smart_merge", "dir": c_path, "source": source_name, "dirname": dirname},
    )


def rerun_script(
    cfg: HuntarrConfig, docker: DockerClient | None, jobs: Jobs, meta: dict, *, apply: bool,
) -> dict:
    """Start a script job again from what its meta recorded. ``apply`` turns
    a dry run into the real one; a script without a dry run ignores it. The
    internal scripts re-resolve their source dir, which may be gone since."""
    if docker is None:
        docker = DockerClient(cfg.docker_sock)
    sid = meta.get("script", "")
    if sid in ("smart_merge", "resilient_import"):
        source, dirname = meta.get("source"), meta.get("dirname")
        if not (source and dirname):
            return {"ok": False, "error": "this job predates re-runs; start it again from Beets → Sources"}
        if sid == "smart_merge":
            return smart_merge(cfg, docker, jobs, source, dirname, apply)
        return import_dir(cfg, docker, jobs, source, dirname)
    return start_script(jobs, sid, apply=apply, date=meta.get("date"), limit=meta.get("limit"), cfg=cfg)


def trigger_rescan(
    cfg: HuntarrConfig, docker: DockerClient, app: str | None = None
) -> dict:
    cmd = [
        cfg.beets_python,
        f"{cfg.beets_automation_container_dir}/services/trigger_rescan.py",
    ]
    if app and app != "all":
        if app not in ("navidrome", "plex", "jellyfin", "emby"):
            return {"ok": False, "error": "app must be navidrome|plex|jellyfin|emby"}
        cmd += ["--app", app]
    try:
        res = docker.exec_run(
            cfg.beets_container, cmd,
            user=cfg.beets_exec_user, timeout=120,
        )
    except DockerError as exc:
        return {"ok": False, "error": str(exc)}
    return {
        "ok": res["exit_code"] == 0,
        "exit_code": res["exit_code"],
        "output": res["output"][-2000:],
    }


_SINGLE_PASS_COUNTER = (
    "import subprocess,sys;"
    "p=subprocess.Popen(sys.argv[1:],stdout=subprocess.PIPE,text=True,errors='replace');"
    "n=0\n"
    "for ln in p.stdout:\n"
    " n+=1\n"
    " if n<=40: sys.stdout.write(ln)\n"
    "rc=p.wait()\n"
    "print(f'__HUNTARR_COUNT__={n}')\n"
    "sys.exit(rc)"
)


def count_matches(
    cfg: HuntarrConfig,
    docker: DockerClient,
    qtoks: list[str],
    album: bool,
    timeout: int = 90,
) -> tuple[int, list[list[str]], int | None]:
    """Single-pass blast radius: runs ``beet ls`` ONCE, preserves exit code."""
    argv = beetcmd.beet_argv(cfg) + beetcmd.preview_argv(qtoks, album)
    py = cfg.beets_python
    res = docker.exec_run(
        cfg.beets_container,
        [py, "-c", _SINGLE_PASS_COUNTER, *argv],
        user=cfg.beets_exec_user,
        timeout=timeout,
    )
    count = 0
    sample: list[list[str]] = []
    for ln in res["output"].splitlines():
        if ln.startswith("__HUNTARR_COUNT__="):
            try:
                count = int(ln.split("=", 1)[1].strip())
            except ValueError:
                count = 0
        elif ln.startswith("count="):
            try:
                count = int(ln[6:].strip())
            except ValueError:
                count = 0
        elif "\t" in ln:
            sample.append(ln.split("\t"))
    return count, sample, res["exit_code"]


def guard_mutation(
    cfg: HuntarrConfig,
    docker: DockerClient,
    argv: list[str],
    *,
    allow_all: bool = False,
    confirm_count: int = -1,
) -> None:
    """Enforce blast-radius cap and confirm_count for mutating beet commands:
    raise ``Refused`` for one that may not run as asked."""
    cmd, qtoks, album = beetcmd.query_of(argv)
    if cmd is None:
        raise Refused(Refusal.INVALID, "unknown command")
    if cmd.cls != "mutate" or cmd.query == "none":
        return
    try:
        count, sample, rc = count_matches(cfg, docker, qtoks, album)
    except DockerError as exc:
        raise Refused(Refusal.UPSTREAM_FAILED, f"beet preview count failed: {exc}") from exc
    if rc not in (0, None):
        raise Refused(Refusal.UPSTREAM_FAILED, f"beet preview count failed (exit {rc})")
    if count == 0:
        raise Refused(Refusal.INVALID, "query matches nothing — refusing to run")
    if count > beetcmd.HARD_MAX and not allow_all:
        raise Refused(
            Refusal.INVALID,
            f"query matches {count} rows (> {beetcmd.HARD_MAX}); use a narrower query",
        )
    if beetcmd.needs_confirm(cmd, qtoks, count, argv) and confirm_count != count:
        raise Refused(
            Refusal.CONFLICT,
            "confirm_count required",
            needs_confirm=True,
            count=count,
            album=album,
            sample=sample[:20],
        )


def load_schedule(cfg: HuntarrConfig) -> list[dict]:
    """Load optional scheduled jobs from ``cfg.schedule_file`` or ``schedule.json``."""
    path = cfg.schedule_file or cfg.beets_automation_dir / "schedule.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


__all__ = [
    "SCRIPTS",
    "count_matches",
    "guard_mutation",
    "import_dir",
    "load_schedule",
    "rerun_script",
    "script_catalogue",
    "smart_merge",
    "start_script",
    "trigger_rescan",
]
