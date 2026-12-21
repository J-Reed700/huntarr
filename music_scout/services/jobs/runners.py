"""Process and Docker job runners extracted from ``music_scout.jobs`` (Layer 4).

Separates OS/Docker execution concerns (``LocalProcessRunner``,
``BeetsExecRunner``) from job lifecycle coordination and SQL persistence.
"""
from __future__ import annotations

import logging
import shlex
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from music_scout.core import proc_identity
from music_scout.core.config import MusicScoutConfig
from music_scout.infra import proc_registry
from music_scout.infra.dockerctl import DockerClient, DockerError

log = logging.getLogger("music_scout.jobs")

BEETS_JOB_LOG_DIR = "/config/automation/logs/jobs"
BEETS_JOB_PID_DIR = "/config/automation/state/jobs"


def proc_tag(job_id: str) -> tuple[str, str]:
    """``proc_registry`` tag of a local job's child process."""
    return ("local_job", job_id)


def status_for_rc(rc: int | None) -> str:
    if rc is None:
        return "lost"
    if rc == 0:
        return "ok"
    if rc in (-9, -15, 137, 143):
        return "killed"
    return "failed"


class BeetsExecRunner:
    """Runs bounded detached commands inside the beets container via Docker."""

    def __init__(
        self,
        cfg: MusicScoutConfig,
        *,
        docker_client: DockerClient | Any | None = None,
    ) -> None:
        self.cfg = cfg
        self.docker = docker_client if docker_client is not None else DockerClient(cfg.docker_sock)

    @property
    def available(self) -> bool:
        return bool(self.docker.available)

    def job_dirs(self) -> tuple[str, str]:
        base = self.cfg.beets_automation_container_dir
        if base == "/config/automation":
            return BEETS_JOB_LOG_DIR, BEETS_JOB_PID_DIR
        return f"{base}/logs/jobs", f"{base}/state/jobs"

    def launch(
        self,
        *,
        job_id: str,
        kind: str,
        title: str,
        argv: list[str],
        mode: str,
        env: dict[str, str] | None,
        activate: Callable[..., dict],
    ) -> dict:
        c_log_dir, c_pid_dir = self.job_dirs()
        c_log = f"{c_log_dir}/{job_id}.log"
        c_pid = f"{c_pid_dir}/{job_id}.pid"
        header = f"# music-scout job {job_id} [{kind} · {mode}] {title}"
        script = (
            f"mkdir -p {shlex.quote(c_log_dir)} {shlex.quote(c_pid_dir)}; "
            f"exec >>{shlex.quote(c_log)} 2>&1; "
            f"echo {shlex.quote(header)}; "
            f"echo \"# started $(date '+%F %T')\"; "
            f"echo {shlex.quote('# argv: ' + shlex.join(argv))}; "
            f"setsid {shlex.join(argv)} </dev/null & child=$!; "
            f"echo $child > {shlex.quote(c_pid)}; "
            f"wait $child; rc=$?; "
            f"echo \"# finished $(date '+%F %T')\"; echo \"exit=$rc\"; "
            f"rm -f {shlex.quote(c_pid)}; exit $rc"
        )
        res = self.docker.exec_run(
            self.cfg.beets_container,
            ["sh", "-c", script],
            user=self.cfg.beets_exec_user,
            detach=True,
            timeout=30,
            env=env or None,
        )
        job = activate(job_id, exec_id=res["exec_id"])
        log.info("job started [%s] %s: %s", job_id, title, shlex.join(argv))
        return job

    def probe(
        self,
        row: Mapping[str, Any] | sqlite3.Row,
        footer: int | None,
        *,
        now: float | None = None,
    ) -> tuple[bool, int | None, str]:
        info = self.docker.exec_inspect(row["exec_id"] or "")
        if info.get("running"):
            return False, None, "running"
        if info.get("unreachable"):
            if footer is not None:
                return True, footer, status_for_rc(footer)
            return False, None, "running"
        if footer is not None:
            return True, footer, status_for_rc(footer)
        cur_now = time.time() if now is None else now
        grace = cur_now - row["started_ts"] < 20
        if grace and info.get("exit_code") is None:
            return False, None, "running"
        if info.get("exit_code") is not None:
            rc = int(info["exit_code"])
            return True, rc, status_for_rc(rc)
        return True, None, "lost"

    def cancel(self, job_id: str, sig: str) -> dict:
        c_log_dir, c_pid_dir = self.job_dirs()
        pidfile = f"{c_pid_dir}/{job_id}.pid"
        c_log = f"{c_log_dir}/{job_id}.log"
        script = (
            f"p=$(cat {shlex.quote(pidfile)} 2>/dev/null); "
            f"if [ -n \"$p\" ]; then "
            f"  (kill -{sig} -$p 2>/dev/null || kill -{sig} -- -$p 2>/dev/null || kill -{sig} $p 2>/dev/null) "
            f"  && {{ echo \"killed $p\"; "
            f"       printf '# cancel requested (SIG{sig}) %s\\n' \"$(date '+%F %T')\" >> {shlex.quote(c_log)} 2>/dev/null || true; }} "
            f"  || {{ echo \"kill-failed $p\"; exit 1; }}; "
            f"else echo no-pid; exit 1; fi"
        )
        try:
            res = self.docker.exec_run(
                self.cfg.beets_container,
                ["sh", "-c", script],
                user=self.cfg.beets_exec_user,
                timeout=20,
            )
        except DockerError as exc:
            return {"ok": False, "error": str(exc)}
        out = res["output"].strip()[:200]
        if res.get("exit_code") != 0 or "killed " not in out:
            return {
                "ok": False,
                "error": out or f"cancel failed (rc={res.get('exit_code')})",
                "signal": sig,
                "output": out,
            }
        return {"ok": True, "signal": sig, "output": out}


class LocalProcessRunner:
    """Runs bounded local subprocesses in dedicated process groups."""

    def __init__(
        self,
        local_log_dir: Path,
        *,
        pid_identity: Callable[[int], str | None] = proc_identity.identity,
    ) -> None:
        self.local_log_dir = local_log_dir
        self._pid_identity = pid_identity

    def recorded_process_lives(self, r: Mapping[str, Any] | sqlite3.Row) -> bool:
        recorded = r["pid_identity"]
        return bool(r["pid"] and recorded and self._pid_identity(int(r["pid"])) == recorded)

    def launch(
        self,
        *,
        job_id: str,
        kind: str,
        title: str,
        argv: list[str],
        mode: str,
        log_path: Path,
        activate: Callable[..., dict],
        on_exit: Callable[[str, str, int], None],
    ) -> dict:
        self.local_log_dir.mkdir(parents=True, exist_ok=True)
        fh = None
        proc = None
        try:
            fh = open(log_path, "ab")  # noqa: SIM115 - child writes; reaper closes
            fh.write(
                (
                    f"# music-scout job {job_id} [{kind} · {mode}] {title}\n"
                    f"# started {time.strftime('%F %T')}\n"
                    f"# argv: {shlex.join(argv)}\n"
                ).encode()
            )
            fh.flush()
            proc = proc_registry.spawn_group(
                argv,
                tag=proc_tag(job_id),
                stdout=fh,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
            job = activate(
                job_id,
                pid=proc.pid,
                pid_identity=self._pid_identity(proc.pid),
            )
        except OSError:
            if fh is not None:
                with suppress(OSError):
                    fh.close()
            if proc is not None:
                proc_registry.unregister(proc)
            raise
        except BaseException:
            if proc is not None:
                with suppress(OSError):
                    proc.terminate()
                try:
                    proc.wait(timeout=2)
                except (OSError, subprocess.SubprocessError) as exc:
                    log.debug("local job %s terminate wait failed: %s", job_id, exc)
                    try:
                        proc.kill()
                        proc.wait(timeout=1)
                    except (OSError, subprocess.SubprocessError) as kexc:
                        log.debug("local job %s kill wait failed: %s", job_id, kexc)
                proc_registry.unregister(proc)
            if fh is not None:
                with suppress(OSError):
                    fh.close()
            raise

        def reap() -> None:
            rc = proc.wait()
            try:
                fh.write((f"# finished {time.strftime('%F %T')}\nexit={rc}\n").encode())
                fh.flush()
            except OSError:
                pass
            finally:
                with suppress(OSError):
                    fh.close()
            try:
                on_exit(job_id, status_for_rc(rc), rc)
            except sqlite3.Error:
                log.exception("failed settling local job %s", job_id)
            proc_registry.unregister(proc)

        threading.Thread(target=reap, daemon=True, name=f"job-{job_id}").start()
        log.info("job started [%s] %s: %s", job_id, title, shlex.join(argv))
        return job

    def probe(
        self,
        row: Mapping[str, Any] | sqlite3.Row,
        footer: int | None,
    ) -> tuple[bool, int | None, str]:
        proc = proc_registry.get(proc_tag(str(row["id"])))
        if proc is not None:
            rc = proc.poll()
            if rc is None:
                return False, None, "running"
            return True, rc, status_for_rc(rc)
        if footer is not None:
            return True, footer, status_for_rc(footer)
        if self.recorded_process_lives(row):
            return False, None, "running"
        return True, None, "lost"

    def cancel(self, job: dict, sig: str, sig_num: int) -> dict:
        job_id = str(job["id"])
        proc = proc_registry.get(proc_tag(job_id))
        if proc is not None:
            pid = proc.pid
        elif self.recorded_process_lives(job):
            pid = job["pid"]
        else:
            return {"ok": False, "error": "the job's process is gone"}
        try:
            proc_registry.signal_group(int(pid), sig_num)
        except ProcessLookupError:
            return {"ok": False, "error": f"process group {pid} not found"}
        except OSError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "signal": sig}


__all__ = [
    "BEETS_JOB_LOG_DIR",
    "BEETS_JOB_PID_DIR",
    "BeetsExecRunner",
    "LocalProcessRunner",
    "proc_tag",
    "status_for_rc",
]
