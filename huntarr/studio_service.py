"""Library Studio orchestration service (Layer 4).

Coordinates SongKong-style multi-stage cleanup pipelines, single release-group
consolidation, folder/tag organization previews & applies, and rollback manifest
inspection — strictly delegating read queries through ``libquery`` and locked
mutations through ``Jobs.start_beets``.
"""
from __future__ import annotations

import json
from pathlib import Path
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
_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]{3,80}$")

STAGES: tuple[dict[str, Any], ...] = (
    {
        "id": "core_tags",
        "title": "Core tags, whitespace & format repair",
        "group": "hygiene",
        "blurb": "Fix format=NULL tracks, trim whitespace/double spaces, merge artist case dupes, propagate album genres to blank tracks, and unify split folders.",
        "supports_dry_run": True,
        "supports_limit": True,
    },
    {
        "id": "junk_genres",
        "title": "Strip junk genres",
        "group": "hygiene",
        "blurb": "Drop placeholder/spam genre components (including 'Music', URLs, years, tracker IDs).",
        "supports_dry_run": True,
        "supports_limit": True,
    },
    {
        "id": "normalize_genres",
        "title": "Normalize genre spellings",
        "group": "hygiene",
        "blurb": "Collapse casing, accent, and alias genre duplicates while keeping subgenres distinct.",
        "supports_dry_run": True,
        "supports_limit": True,
    },
    {
        "id": "collab_artists",
        "title": "Consolidate collab ghost artists",
        "group": "hygiene",
        "blurb": "Fold one-off 'A & B' / 'A feat. B' ghost albumartists into established lead artists (preserves real duos).",
        "supports_dry_run": True,
        "supports_limit": True,
    },
    {
        "id": "dedup_masters",
        "title": "Collapse same-album duplicate masters",
        "group": "dedup",
        "blurb": "Keep best master per track (24-bit > 16-bit > bitrate) and quarantine losers with rollback manifest.",
        "supports_dry_run": True,
        "supports_limit": True,
    },
    {
        "id": "consolidate_rgs",
        "title": "Consolidate duplicate release groups",
        "group": "dedup",
        "blurb": "Merge multi-edition albums sharing a MusicBrainz release group into one canonical edition.",
        "supports_dry_run": True,
        "supports_limit": True,
    },
    {
        "id": "fingerprints",
        "title": "Backfill AcoustID fingerprints",
        "group": "identity",
        "blurb": "Compute chromaprint fingerprints (DB-only) for tracks missing one.",
        "supports_dry_run": False,
        "supports_limit": False,
    },
    {
        "id": "mbsync_tracks",
        "title": "Sync MusicBrainz metadata",
        "group": "identity",
        "blurb": "Refresh canonical titles, dates, labels, and recording MBIDs from MusicBrainz.",
        "supports_dry_run": True,
        "supports_limit": False,
    },
    {
        "id": "rematch_unverified",
        "title": "Auto-match unverified albums",
        "group": "identity",
        "blurb": "Acoustic + MusicBrainz re-match for albums missing mb_albumid (auto-applies >= min confidence).",
        "supports_dry_run": True,
        "supports_limit": True,
    },
    {
        "id": "missing_art",
        "title": "Backfill missing cover art",
        "group": "enrichment",
        "blurb": "Fetch & embed cover art for albums without artpath (never overwrites existing covers).",
        "supports_dry_run": True,
        "supports_limit": True,
    },
    {
        "id": "replaygain",
        "title": "Backfill ReplayGain",
        "group": "enrichment",
        "blurb": "Compute album & track ReplayGain loudness tags.",
        "supports_dry_run": False,
        "supports_limit": False,
    },
    {
        "id": "audiomuse",
        "title": "Write AudioMuse BPM, mood & key",
        "group": "enrichment",
        "blurb": "Write AudioMuse-computed BPM, mood, and musical key into audio tags.",
        "supports_dry_run": True,
        "supports_limit": True,
    },
    {
        "id": "lyrics",
        "title": "Backfill lyrics",
        "group": "enrichment",
        "blurb": "Fetch missing lyrics and embed into audio tags.",
        "supports_dry_run": False,
        "supports_limit": False,
    },
    {
        "id": "organize",
        "title": "Organize folders & flush file tags",
        "group": "organize",
        "blurb": "Run canonical beet move + beet write + empty-dir sweep.",
        "supports_dry_run": True,
        "supports_limit": False,
    },
)

STAGE_IDS: frozenset[str] = frozenset(s["id"] for s in STAGES)

PROFILES: tuple[dict[str, Any], ...] = (
    {
        "id": "quick_hygiene",
        "title": "Quick Metadata Hygiene",
        "blurb": "Fast, deterministic fixes: null formats, whitespace, artist casing, junk/normalized genres, album→track genre sync, and collab ghosts.",
        "stages": ["core_tags", "junk_genres", "normalize_genres", "collab_artists"],
    },
    {
        "id": "dedup_and_organize",
        "title": "Dedup & Organize Disk",
        "blurb": "Collapse same-album duplicate masters, merge duplicate release groups (quarantining losers), rename folders/files canonically, and write tags.",
        "stages": ["dedup_masters", "consolidate_rgs", "organize"],
    },
    {
        "id": "identity_and_rematch",
        "title": "Identity & MBID Repair",
        "blurb": "Backfill AcoustID fingerprints, sync MusicBrainz metadata, and auto-match high-confidence unverified albums.",
        "stages": ["fingerprints", "mbsync_tracks", "rematch_unverified"],
    },
    {
        "id": "enrich_all",
        "title": "Full Audio Enrichment",
        "blurb": "Fill missing cover art, album ReplayGain, AudioMuse BPM/mood/key, and embedded lyrics.",
        "stages": ["missing_art", "replaygain", "audiomuse", "lyrics"],
    },
    {
        "id": "full_studio",
        "title": "Full SongKong Sweep",
        "blurb": "Run every hygiene, deduplication, identity, enrichment, and disk-organization stage in safe dependency order.",
        "stages": [s["id"] for s in STAGES],
    },
)

_PROFILE_MAP: dict[str, list[str]] = {p["id"]: list(p["stages"]) for p in PROFILES}


def _require_beets_mutations(cfg: HuntarrConfig) -> None:
    caps = libquery.capabilities(cfg)
    if not caps.supports_mutations:
        raise Refused(
            Refusal.UNSUPPORTED,
            f"library backend '{caps.name}' does not support Library Studio mutations",
        )
    if not cfg.beets_console_available:
        raise Refused(Refusal.UNAVAILABLE, "beets console / docker socket not mounted")


def profiles_catalog(cfg: HuntarrConfig) -> dict[str, Any]:
    caps = libquery.capabilities(cfg)
    return {
        "capabilities": caps.to_dict(),
        "profiles": list(PROFILES),
        "stages": list(STAGES),
    }


def _parse_json_stdout(raw: str) -> dict[str, Any]:
    txt = (raw or "").strip()
    if not txt:
        raise Refused(Refusal.UPSTREAM_FAILED, "beets helper returned empty output")
    # Locate the outermost JSON object in case benign notices preceded stdout
    idx = txt.find("{")
    if idx > 0:
        txt = txt[idx:]
    try:
        parsed = json.loads(txt)
    except json.JSONDecodeError as exc:
        raise Refused(Refusal.UPSTREAM_FAILED, f"invalid JSON from beets helper: {exc}") from exc
    if not isinstance(parsed, dict):
        raise Refused(Refusal.UPSTREAM_FAILED, "expected JSON object from beets helper")
    return parsed


def start_pipeline(
    cfg: HuntarrConfig,
    jobs: Jobs,
    *,
    profile: str = "",
    stages: list[str] | None = None,
    apply: bool = False,
    limit: int = 0,
    min_confidence: float = 0.90,
) -> dict[str, Any]:
    _require_beets_mutations(cfg)
    chosen: list[str] = []
    if stages:
        for s in stages:
            s_clean = str(s).strip()
            if s_clean not in STAGE_IDS:
                raise Refused(Refusal.INVALID, f"unknown studio stage {s_clean!r}")
            if s_clean not in chosen:
                chosen.append(s_clean)
        prof_label = profile if profile in _PROFILE_MAP else "custom"
    elif profile:
        if profile not in _PROFILE_MAP:
            raise Refused(Refusal.INVALID, f"unknown studio profile {profile!r}")
        chosen = list(_PROFILE_MAP[profile])
        prof_label = profile
    else:
        raise Refused(Refusal.INVALID, "profile or stages required")

    if limit < 0 or limit > 100_000:
        raise Refused(Refusal.INVALID, "limit must be between 0 and 100000")
    if not (0.50 <= float(min_confidence) <= 1.0):
        raise Refused(Refusal.INVALID, "min_confidence must be between 0.50 and 1.00")

    script = huntarr_config.beets_job_script(cfg, "studio_pipeline.py")
    argv = [
        cfg.beets_python,
        script,
        "--stages",
        ",".join(chosen),
        "--min-confidence",
        f"{float(min_confidence):.2f}",
    ]
    if prof_label in _PROFILE_MAP:
        argv += ["--profile", prof_label]
    if limit > 0:
        argv += ["--limit", str(int(limit))]
    if apply:
        argv.append("--apply")

    title = f"Studio · {prof_label} ({len(chosen)} stage{'s' if len(chosen) != 1 else ''})"
    return jobs.start_beets(
        kind="studio",
        title=title,
        argv=argv,
        mode="apply" if apply else "dry-run",
        exclusive=beetcmd.LIBRARY_MUTATE if apply else "studio:preview",
        meta={
            "profile": prof_label,
            "stages": chosen,
            "limit": limit,
            "min_confidence": round(float(min_confidence), 2),
        },
    )


def consolidate_rg(
    cfg: HuntarrConfig,
    jobs: Jobs,
    *,
    rgid: str,
    keep_album_id: int = 0,
    apply: bool = False,
) -> dict[str, Any]:
    _require_beets_mutations(cfg)
    rgid_s = (rgid or "").strip()
    if not _UUID_RE.fullmatch(rgid_s):
        raise Refused(Refusal.INVALID, f"invalid MusicBrainz release group id: {rgid!r}")
    if keep_album_id < 0:
        raise Refused(Refusal.INVALID, "keep_album_id must be >= 0")

    script = huntarr_config.beets_job_script(cfg, "consolidate_release_groups.py")
    argv = [cfg.beets_python, script, "--rgid", rgid_s]
    if keep_album_id > 0:
        argv += ["--keep-album-id", str(int(keep_album_id))]
    if apply:
        argv.append("--apply")

    return jobs.start_beets(
        kind="studio",
        title=f"Consolidate edition · {rgid_s[:8]}",
        argv=argv,
        mode="apply" if apply else "dry-run",
        exclusive=beetcmd.LIBRARY_MUTATE if apply else f"studio:rg:{rgid_s}",
        meta={"action": "consolidate_rg", "rgid": rgid_s, "keep_album_id": keep_album_id},
    )


def preview_organize(
    cfg: HuntarrConfig,
    docker: DockerPort | None = None,
    *,
    query: str = "",
    limit: int = 120,
    include_move_preview: bool = True,
) -> dict[str, Any]:
    _require_beets_mutations(cfg)
    if limit < 1 or limit > 500:
        raise Refused(Refusal.INVALID, "limit must be between 1 and 500")
    dk: DockerPort = docker if docker is not None else DockerClient(cfg.docker_sock)
    script = huntarr_config.beets_job_script(cfg, "studio_organize.py")
    argv = [cfg.beets_python, script, "--preview", "--json", "--limit", str(int(limit))]
    if query.strip():
        argv += ["--query", query.strip()]
    if not include_move_preview:
        argv.append("--no-move-preview")
    try:
        res = dk.exec_run(cfg.beets_container, argv, timeout=200)
    except DockerError as exc:
        raise Refused(Refusal.UPSTREAM_FAILED, f"beets organize preview failed: {exc}") from exc
    exit_code = res.get("exit_code")
    if exit_code is None:
        exit_code = res.get("rc", 1)
    out_text = str(res.get("output") if "output" in res else (res.get("stdout") or ""))
    if int(exit_code) != 0:
        err = (res.get("stderr") or out_text or "organize preview failed").strip()
        raise Refused(Refusal.UPSTREAM_FAILED, err[:300])
    return _parse_json_stdout(out_text)


def apply_organize(
    cfg: HuntarrConfig,
    jobs: Jobs,
    *,
    query: str = "",
    mbsync: bool = False,
    move: bool = True,
    write: bool = True,
    sweep_empty: bool = True,
) -> dict[str, Any]:
    _require_beets_mutations(cfg)
    script = huntarr_config.beets_job_script(cfg, "studio_organize.py")
    argv = [cfg.beets_python, script, "--apply"]
    if query.strip():
        argv += ["--query", query.strip()]
    if mbsync:
        argv.append("--mbsync")
    if not move:
        argv.append("--no-move")
    if not write:
        argv.append("--no-write")
    if not sweep_empty:
        argv.append("--no-sweep")

    parts = [p for p, on in (("mbsync", mbsync), ("move", move), ("write", write), ("sweep", sweep_empty)) if on]
    label = " + ".join(parts) or "organize"
    return jobs.start_beets(
        kind="studio",
        title=f"Organize · {label}",
        argv=argv,
        mode="apply",
        exclusive=beetcmd.LIBRARY_MUTATE,
        meta={"action": "organize", "query": query.strip(), "mbsync": mbsync, "move": move, "write": write},
    )


def _studio_runs_dir(cfg: HuntarrConfig) -> Path | None:
    qdir = getattr(cfg, "quarantine_dir", None)
    if not qdir:
        return None
    p = Path(qdir)
    # cfg.quarantine_dir is typically /merged/quarantine or /quarantine
    cand = p / "recovery" / "studio_runs"
    if cand.is_dir():
        return cand
    # Fallback when cfg.quarantine_dir points to .../quarantine/music
    cand2 = p.parent / "recovery" / "studio_runs"
    return cand2 if cand2.is_dir() else cand


def list_runs(cfg: HuntarrConfig, *, limit: int = 50) -> dict[str, Any]:
    root = _studio_runs_dir(cfg)
    if root is None or not root.is_dir():
        return {"runs": []}
    out: list[dict[str, Any]] = []
    for child in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
        if not child.is_dir():
            continue
        mf = child / "manifest.json"
        if not mf.is_file():
            continue
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
            out.append({
                "run_id": str(data.get("run_id") or child.name),
                "profile": str(data.get("profile") or "studio"),
                "mode": str(data.get("mode") or "apply"),
                "started_at": str(data.get("started_at") or ""),
                "finished_at": str(data.get("finished_at") or ""),
                "undone_at": str(data.get("undone_at") or ""),
                "stages": list(data.get("stages") or []),
                "tag_changes_count": len(data.get("tag_changes") or []),
                "moved_files_count": len(data.get("moved_files") or []),
                "summary": dict(data.get("summary") or {}),
            })
        except Exception as exc:
            out.append({"run_id": child.name, "broken": True, "error": str(exc)})
        if len(out) >= limit:
            break
    return {"runs": out}


def rollback_run(
    cfg: HuntarrConfig,
    jobs: Jobs,
    run_id: str,
    *,
    apply: bool = False,
) -> dict[str, Any]:
    _require_beets_mutations(cfg)
    rid = (run_id or "").strip()
    if not _SAFE_RUN_ID_RE.fullmatch(rid):
        raise Refused(Refusal.INVALID, f"invalid studio run_id: {run_id!r}")
    script = huntarr_config.beets_job_script(cfg, "studio_pipeline.py")
    argv = [cfg.beets_python, script, "--rollback", rid]
    if apply:
        argv.append("--apply")
    return jobs.start_beets(
        kind="studio",
        title=f"Rollback Studio run · {rid}",
        argv=argv,
        mode="apply" if apply else "dry-run",
        exclusive=beetcmd.LIBRARY_MUTATE if apply else f"studio:rollback:{rid}",
        meta={"action": "rollback", "run_id": rid},
    )


__all__ = [
    "PROFILES",
    "STAGES",
    "STAGE_IDS",
    "apply_organize",
    "consolidate_rg",
    "list_runs",
    "preview_organize",
    "profiles_catalog",
    "rollback_run",
    "start_pipeline",
]
