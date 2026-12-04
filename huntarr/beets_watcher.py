"""beets import watcher status/config, source directory inspection, logs, and maintenance status.

Layer 4 — read-only mounts + bounded Docker exec into the beets container.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from huntarr import domain
from huntarr.config import HuntarrConfig
from huntarr.dockerctl import DockerClient, DockerError
from huntarr.domain import tail_file
from huntarr.ttl_cache import TTLCache

cache = TTLCache()

_LINE_RE = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ (\w+)\s+([\w.]+): (.*)$"
)
_EVENT_RULES = (
    ("imported", re.compile(r"imported successfully")),
    ("quarantined", re.compile(
        r"— quarantining|routed \d+ files? to /\S+|\b[1-9]\d* quarantined"
    )),
    ("queued", re.compile(r"^queued \[")),
    ("importing", re.compile(r"resilient import: |running: beet import")),
    ("rescan", re.compile(r"\brescan")),
)
_TALLY_RE = re.compile(
    r"cascade: \d+ initial → (\d+) imported across (\[[^\]]*\]), (\d+) quarantined"
)
_ROUTED_RE = re.compile(r"routed (\d+) files? to /\S+")
_QUARANTINE_PHASES = frozenset({"blocklist", "not_wanted", "year_filter"})

_CONFIG_PREFIXES = ("BEETS_", "WATCHER_", "NOTIFY_", "NAVIDROME_", "PLEX_", "JELLYFIN_")
_CONFIG_EXTRA = ("PUID", "PGID", "TZ")
_SECRET_HINTS = ("TOKEN", "PASS", "KEY", "WEBHOOK", "SECRET")
_AUDIO = domain.AUDIO_EXTENSIONS

_REPORT_RE = re.compile(
    r"^(missing|bad|dupes|multimaster|stale_folders|foreign_final)_?[\w.-]*\.txt$"
)


def _classify(msg: str) -> str:
    for kind, pattern in _EVENT_RULES:
        if pattern.search(msg):
            return kind
    return "info"


def _safe_seg(s: str) -> bool:
    return bool(s) and "/" not in s and s not in (".", "..") and "\x00" not in s


def _host_path(cfg: HuntarrConfig, container_path: str) -> Path | None:
    """Map a beets-container path to huntarr's view, strictly confined."""
    return domain.container_to_host_path(cfg, container_path, allow_quarantine=True)


def _walk_confined(root: Path, *, max_files: int = 400) -> list[dict[str, Any]]:
    """Walk *root* up to *max_files*, skipping any symlink escaping *root*."""
    files: list[dict[str, Any]] = []
    for r, _d, fs in os.walk(root):
        for f in sorted(fs):
            fp = Path(r) / f
            if domain.resolve_under(root, fp) is None:
                continue
            try:
                size = fp.stat().st_size
            except OSError:
                size = 0
            files.append({
                "name": str(fp.relative_to(root)),
                "size": size,
                "audio": fp.suffix.lower() in _AUDIO,
            })
            if len(files) >= max_files:
                return files
    return files


# --------------------------------------------------------------------------
# import watcher
# --------------------------------------------------------------------------

def watcher_log(cfg: HuntarrConfig) -> Path:
    return cfg.beets_automation_dir / "logs" / "import_watcher.log"


def watcher_status(cfg: HuntarrConfig, docker: DockerClient, ttl: int = 15) -> dict:
    def produce():
        alive, detail, exec_ok = False, "", True
        try:
            res = docker.exec_run(
                cfg.beets_container,
                ["pgrep", "-f", "python.*import_watcher"],
                user=cfg.beets_exec_user,
                timeout=20,
            )
            alive = res["exit_code"] == 0 and bool(res["output"].strip())
            detail = res["output"].strip().replace("\n", ",")
        except DockerError as exc:
            exec_ok = False
            detail = str(exc)
        events, counts = [], {"imported": 0, "quarantined": 0, "queued": 0}
        raw = tail_file(watcher_log(cfg), lines=500)
        last_ts = None
        for line in raw.splitlines():
            m = _LINE_RE.match(line)
            if not m:
                continue
            ts, level, logger, msg = m.groups()
            last_ts = ts
            kind = _classify(msg)
            tally = _TALLY_RE.search(msg)
            if tally:
                phases = {
                    p.strip(" '\"")
                    for p in tally.group(2).strip("[]").split(",")
                    if p.strip(" '\"")
                }
                if not (phases and phases <= _QUARANTINE_PHASES):
                    counts["imported"] += int(tally.group(1))
                counts["quarantined"] += int(tally.group(3))
            elif (routed := _ROUTED_RE.search(msg)):
                counts["quarantined"] += int(routed.group(1))
            elif kind == "queued":
                counts["queued"] += 1
            if kind in ("imported", "quarantined", "importing", "queued") or level in ("WARNING", "ERROR"):
                events.append({
                    "ts": ts, "level": level, "logger": logger,
                    "kind": kind, "msg": msg[:400],
                })
        log_age = None
        try:
            log_age = int(time.time() - os.path.getmtime(watcher_log(cfg)))
        except OSError:
            pass
        return {
            "alive": alive, "exec_ok": exec_ok, "pids": detail,
            "last_log_ts": last_ts, "log_age_s": log_age,
            "counts": counts, "events": list(reversed(events))[:60],
            "container": docker.state(cfg.beets_container),
        }
    return cache.get("watcher_status", ttl, produce)


def restart_watcher(cfg: HuntarrConfig, docker: DockerClient) -> dict:
    try:
        res = docker.exec_run(
            cfg.beets_container,
            ["pkill", "-f", "python.*import_watcher"],
            user=cfg.beets_exec_user,
            timeout=20,
        )
    except DockerError as exc:
        return {"ok": False, "error": str(exc)}
    cache.drop("watcher_status")
    return {
        "ok": res["exit_code"] in (0, 1),
        "exit_code": res["exit_code"],
        "output": res["output"][-400:],
    }


# --------------------------------------------------------------------------
# watcher config + download sources
# --------------------------------------------------------------------------

def parse_sources(spec: str) -> list[dict]:
    out = []
    for triple in (spec or "").split(","):
        parts = triple.strip().split(":", 2)
        if len(parts) == 3 and parts[1] in ("album_per_dir", "flat"):
            out.append({"name": parts[0], "mode": parts[1], "path": parts[2]})
    return out


def watcher_config(cfg: HuntarrConfig, docker: DockerClient, ttl: int = 120) -> dict:
    def produce():
        try:
            env = docker.env_of(cfg.beets_container)
        except DockerError:
            env = {}
        rows = []
        for k in sorted(env):
            if not (k.startswith(_CONFIG_PREFIXES) or k in _CONFIG_EXTRA):
                continue
            v = env[k]
            secret = any(h in k for h in _SECRET_HINTS)
            rows.append({
                "key": k, "secret": secret,
                "value": ("••••••" if v else "") if secret else v,
            })
        return {
            "ok": bool(env), "rows": rows,
            "sources": parse_sources(env.get("BEETS_SOURCES", "")),
        }
    return cache.get("watcher_config", ttl, produce)


def source_dirs(
    cfg: HuntarrConfig, docker: DockerClient, ttl: int = 20, per_source: int = 60
) -> dict:
    def produce():
        out = []
        for src in watcher_config(cfg, docker)["sources"]:
            entry = {**src, "ok": True, "dirs": [], "files": None, "total": 0}
            root = _host_path(cfg, src["path"])
            if root is None or not root.is_dir():
                entry["ok"] = False
                entry["error"] = "not mounted in huntarr" if root is None else "missing"
                out.append(entry)
                continue
            try:
                if src["mode"] == "album_per_dir":
                    rows = []
                    with os.scandir(root) as it:
                        for e in it:
                            try:
                                if not e.is_dir(follow_symlinks=False):
                                    continue
                                st = e.stat()
                            except OSError:
                                continue
                            rows.append({"name": e.name, "mtime": st.st_mtime})
                    rows.sort(key=lambda r: r["mtime"], reverse=True)
                    entry["total"] = len(rows)
                    entry["dirs"] = rows[:per_source]
                else:
                    n = 0
                    for _r, _d, files in os.walk(root):
                        n += sum(1 for f in files if os.path.splitext(f)[1].lower() in _AUDIO)
                        if n > 5000:
                            break
                    entry["files"] = n
            except OSError as exc:
                entry["ok"] = False
                entry["error"] = str(exc)[:160]
            out.append(entry)
        return {"sources": out}
    return cache.get(f"source_dirs:{int(per_source)}", ttl, produce)


def resolve_source_dir(
    cfg: HuntarrConfig, docker: DockerClient, source_name: str, dirname: str
):
    if not _safe_seg(dirname):
        return None
    for src in watcher_config(cfg, docker)["sources"]:
        if src["name"] == source_name and src["mode"] == "album_per_dir":
            c_path = f"{src['path'].rstrip('/')}/{dirname}"
            base = _host_path(cfg, src["path"])
            if base is not None and base.exists():
                if domain.resolve_under(base, base / dirname) is None:
                    return None
            elif _host_path(cfg, c_path) is None:
                return None
            return src, c_path
    return None


def source_dir_files(
    cfg: HuntarrConfig, docker: DockerClient, source: str, dirname: str
) -> dict | None:
    res = resolve_source_dir(cfg, docker, source, dirname)
    if not res:
        return None
    src, c_path = res
    root = _host_path(cfg, c_path)
    files = _walk_confined(root) if (root and root.is_dir()) else []
    return {
        "source": src, "path": c_path, "files": files,
        "audio": sum(1 for f in files if f["audio"]),
    }


# --------------------------------------------------------------------------
# logs & maintenance status
# --------------------------------------------------------------------------

def log_sources(cfg: HuntarrConfig) -> dict[str, tuple[str, str]]:
    a = cfg.beets_automation_dir
    return {
        "beets-watcher": ("file", str(a / "logs" / "import_watcher.log")),
        "beets-import": ("file", str(cfg.beets_db.parent / "import.log")),
        "beets-notifications": ("file", str(a / "logs" / "notifications.log")),
        "beets-maintenance": ("newest", str(a / "logs" / "maintenance_")),
        "beets-container": ("docker", cfg.beets_container),
        "huntarr-container": ("docker", getattr(cfg, "huntarr_container", "huntarr") or "huntarr"),
        "slskd-container": ("docker", getattr(cfg, "slskd_container", "slskd") or "slskd"),
        "navidrome-container": ("docker", getattr(cfg, "navidrome_container", "navidrome") or "navidrome"),
        "huntarr-pass": ("newest", str(cfg.log_dir / "huntarr_")),
    }


def _safe_mtime(p: str) -> float:
    try:
        return os.path.getmtime(p)
    except OSError:
        return -1.0


def newest_log(prefix: str) -> str | None:
    d, base = os.path.split(prefix)
    try:
        cands = [
            os.path.join(d, f)
            for f in os.listdir(d)
            if f.startswith(base) and f.endswith(".log")
        ]
    except OSError:
        return None
    if not cands:
        return None
    best = max(cands, key=_safe_mtime)
    return best if _safe_mtime(best) >= 0 else None


def read_log(
    cfg: HuntarrConfig, docker: DockerClient, name: str, lines: int
) -> str | None:
    kp = log_sources(cfg).get(name)
    if not kp:
        return None
    kind, target = kp
    if kind == "file":
        return tail_file(target, lines=lines) or "<empty>"
    if kind == "newest":
        p = newest_log(target)
        return tail_file(p, lines=lines) if p else "<no log yet>"
    if kind == "docker":
        try:
            return docker.logs(target, lines=lines)
        except DockerError as exc:
            return f"<docker logs failed: {exc}>"
    return None


def maintenance_reports(cfg: HuntarrConfig) -> list[dict]:
    d = cfg.beets_automation_dir / "logs"
    out = []
    try:
        entries = list(d.iterdir())
    except OSError:
        return []
    for f in entries:
        if not _REPORT_RE.match(f.name):
            continue
        try:
            if not f.is_file():
                continue
            st = f.stat()
        except OSError:
            continue
        out.append({"name": f.name, "size": st.st_size, "mtime": st.st_mtime})
    out.sort(key=lambda r: r["mtime"], reverse=True)
    return out[:40]


def read_report(cfg: HuntarrConfig, name: str, lines: int = 400) -> str | None:
    if not _REPORT_RE.match(name or ""):
        return None
    p = cfg.beets_automation_dir / "logs" / name
    if not p.is_file():
        return None
    return tail_file(p, lines=lines)


def maintenance_status(cfg: HuntarrConfig, ttl: int = 20) -> dict:
    def produce():
        st = cfg.beets_automation_dir / "state"
        out: dict = {"ok": False}
        try:
            out = {"ok": True, **json.loads((st / "maintenance_last.json").read_text())}
        except (OSError, ValueError) as exc:
            out = {"ok": False, "error": str(exc)}
        try:
            out["lock_mtime"] = (st / "maintenance.lock").stat().st_mtime
        except OSError:
            out["lock_mtime"] = None
        p = newest_log(str(cfg.beets_automation_dir / "logs" / "maintenance_"))
        out["log"] = os.path.basename(p) if p else None
        try:
            out["log_mtime"] = os.path.getmtime(p) if p else None
        except OSError:
            out["log_mtime"] = None
        return out
    return cache.get("maintenance_status", ttl, produce)


__all__ = [
    "_host_path",
    "_safe_seg",
    "_walk_confined",
    "cache",
    "log_sources",
    "maintenance_reports",
    "maintenance_status",
    "newest_log",
    "parse_sources",
    "read_log",
    "read_report",
    "resolve_source_dir",
    "restart_watcher",
    "source_dir_files",
    "source_dirs",
    "watcher_config",
    "watcher_log",
    "watcher_status",
]
