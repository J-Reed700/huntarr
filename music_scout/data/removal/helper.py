"""The bundled removal helper as Music Scout runs it in the beets container.

Music Scout never touches media or the beets DB itself: removals, undos and
preflights run ``data/removal/library_remove.py`` inside beets, and this module
is the one place that knows how to start it (always the bundled copy, whose
flags and RESULT keys Music Scout reads) and how to read what it printed. The
preflight asks the helper whether a removal can run at all BEFORE one is
queued, and caches a passing answer briefly.

Layer 2.
"""
from __future__ import annotations

import base64
import json
import threading
import time
import zlib
from pathlib import Path

from music_scout.core import domain
from music_scout.core.config import MusicScoutConfig
from music_scout.data.removal.library_remove import Result, space_needed
from music_scout.infra.dockerctl import DockerClient, DockerError

_HELPER_BOOTSTRAP = (
    "import base64,os,sys,zlib;"
    "ns={'__name__':'__main__','__file__':'<music_scout:library_remove>'};"
    "exec(compile(zlib.decompress(base64.b64decode(os.environ.pop('_MUSIC_SCOUT_HELPER_B64'))),ns['__file__'],'exec'),ns)"
)
_BUNDLED_HELPER_B64: str | None = None


def _bundled_removal_b64() -> str:
    global _BUNDLED_HELPER_B64
    if _BUNDLED_HELPER_B64 is None:
        src = (Path(__file__).resolve().parent / "library_remove.py").read_bytes()
        _BUNDLED_HELPER_B64 = base64.b64encode(zlib.compress(src, 9)).decode("ascii")
    return _BUNDLED_HELPER_B64


def exec_spec(cfg: MusicScoutConfig, extra_args: list[str]) -> tuple[list[str], dict[str, str]]:
    """Return ``(argv, env)`` executing the bundled ``library_remove.py`` in
    beets — always this copy, whose flags and RESULT keys Music Scout uses,
    never a same-named script from the automation directory."""
    argv = [
        cfg.beets_python, "-c", _HELPER_BOOTSTRAP,
        "--music-root", cfg.effective_beets_music_root,
        "--quarantine-root", cfg.effective_beets_quarantine_root,
    ]
    if cfg.storage_fstype:
        argv += ["--required-fstype", cfg.storage_fstype]
    argv += extra_args
    return argv, {"_MUSIC_SCOUT_HELPER_B64": _bundled_removal_b64()}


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


def job_result(job: dict) -> dict | None:
    """The `RESULT {...}` line a finished library job printed, if any."""
    if not job or job.get("status") == "running":
        return None
    return _parse_result_json(domain.tail_file(job["log"], lines=6))


# --------------------------------------------------------------------------
# preflight — ask the executor, don't guess
# --------------------------------------------------------------------------

_PREFLIGHT_LOCK = threading.Lock()
_PREFLIGHT: dict[tuple[str, str], tuple[float, dict]] = {}


def preflight(cfg: MusicScoutConfig, *, max_age: float = 30.0,
              force: bool = False, need_bytes: int = 0) -> dict:
    """Can a removal run RIGHT NOW, according to the container that would run
    it? `library_remove.py --preflight` checks that both storage roots are
    live mounts of the union, the quarantine is writable and has room."""
    cache_key = (
        cfg.beets_container,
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
                    pf_argv, pf_env = exec_spec(cfg, ["--preflight"])
                    r = docker.exec_run(
                        cfg.beets_container,
                        pf_argv,
                        user=cfg.beets_exec_user,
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


__all__ = ["exec_spec", "job_result", "preflight"]
