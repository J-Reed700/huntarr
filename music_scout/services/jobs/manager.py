"""The job engine — Layer 4 orchestrator for tracked long-running jobs.

Delegates SQL persistence to ``music_scout.repos.jobs.JobsRepo``, log tailing /
retention to ``music_scout.job_logs.JobLogStore``, and process/Docker execution to
``music_scout.job_runners`` (``BeetsExecRunner``, ``LocalProcessRunner``).
"""
from __future__ import annotations

import builtins
import json
import logging
import shlex
import signal
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from music_scout.core import proc_identity
from music_scout.core.config import MusicScoutConfig
from music_scout.data.repos.jobs import JobsRepo, exclusive_key
from music_scout.data.state import MusicScoutState
from music_scout.infra import db as music_scout_db
from music_scout.infra.dockerctl import DockerClient, DockerError
from music_scout.services.jobs import queue as job_queue
from music_scout.services.jobs.logs import JobLogStore, parse_progress
from music_scout.services.jobs.runners import (
    BEETS_JOB_LOG_DIR,
    BEETS_JOB_PID_DIR,
    BeetsExecRunner,
    LocalProcessRunner,
    proc_tag,
    status_for_rc,
)

log = logging.getLogger("music_scout.jobs")

PASS_EXCLUSIVE = "music-scout-pass"

_KEEP_ROWS = 400
_MAX_CONCURRENT = dict(job_queue.DEFAULT_MAX_CONCURRENT)
_FINALIZE_MAX_ATTEMPTS = 8
_FINALIZE_BACKOFF_S = 30
_FINALIZE_BACKOFF_CAP_S = 3600

_START_LOCK = threading.Lock()

Finalizer = Callable[["Jobs", dict], None]


class FinalizationSuperseded(Exception):
    """A hook's claim no longer holds its job (``Jobs.complete``): another attempt
    was claimed, or an outcome recorded, while it ran. Effects were rolled back."""


def _proc_tag(job_id: str) -> tuple[str, str]:
    """``proc_registry`` tag of a local job's child process."""
    return proc_tag(job_id)


def _claimed_attempt(job: dict) -> int:
    return job["finalize_attempts"] + 1


def _finalize_backoff(attempt: int) -> int:
    return min(_FINALIZE_BACKOFF_CAP_S, _FINALIZE_BACKOFF_S << (attempt - 1))


def _conn(db: Path) -> sqlite3.Connection:
    return music_scout_db.open_music_scout_db(db, timeout=15.0)


def _row(
    r: sqlite3.Row,
    *,
    queue_position: int | None = None,
    now: int | None = None,
) -> dict:
    d = dict(r)
    d.pop("env", None)
    try:
        d["argv"] = json.loads(d["argv"])
    except (TypeError, ValueError):
        d["argv"] = []
    try:
        d["meta"] = json.loads(d["meta"])
    except (TypeError, ValueError):
        d["meta"] = {}
    d["queued_ts"] = int(d.get("queued_ts") or 0)
    d["queue_position"] = queue_position if d.get("status") == "queued" else None
    if d.get("status") == "queued" or not d.get("started_ts"):
        d["duration"] = 0
    else:
        cur_now = int(time.time()) if now is None else now
        d["duration"] = (d["finished_ts"] or cur_now) - d["started_ts"]
    d["command"] = shlex.join(d["argv"]) if d["argv"] else ""
    return d


class Jobs:
    def __init__(
        self,
        cfg: MusicScoutConfig,
        *,
        finalizers: Mapping[str, Finalizer] | None = None,
        pid_identity: Callable[[int], str | None] = proc_identity.identity,
        docker_client: DockerClient | Any | None = None,
        repo: JobsRepo | None = None,
        log_store: JobLogStore | None = None,
        beets_runner: BeetsExecRunner | None = None,
        local_runner: LocalProcessRunner | None = None,
    ):
        self.cfg = cfg
        self.db = cfg.state_db
        self.local_log_dir = cfg.log_dir / "jobs"
        self.beets_log_dir = cfg.beets_automation_dir / "logs" / "jobs"
        self._finalizers = dict(finalizers) if finalizers is not None else None
        self._pid_identity = pid_identity
        self._repo = repo if repo is not None else JobsRepo(self.db, conn_fn=lambda p: _conn(p))
        self._queue = job_queue.JobQueue(self.db, lock=_START_LOCK, repo=self._repo)
        self._logs = log_store if log_store is not None else JobLogStore(self.local_log_dir)
        dc = docker_client if docker_client is not None else DockerClient(cfg.docker_sock)
        self._beets = (
            beets_runner
            if beets_runner is not None
            else BeetsExecRunner(cfg, docker_client=dc)
        )
        self._local = (
            local_runner
            if local_runner is not None
            else LocalProcessRunner(self.local_log_dir, pid_identity=pid_identity)
        )

    @property
    def docker(self) -> Any:
        return self._beets.docker

    @docker.setter
    def docker(self, value: Any) -> None:
        self._beets.docker = value

    def _beets_job_dirs(self) -> tuple[str, str]:
        return self._beets.job_dirs()

    # ---- queries -------------------------------------------------------------

    def get(self, job_id: str) -> dict | None:
        found = self._repo.get_row(job_id)
        if found is None:
            return None
        row, pos = found
        return _row(row, queue_position=pos, now=int(time.time()))

    def list(
        self, limit: int = 60, kind: str = "", status: str = "", offset: int = 0
    ) -> list[dict]:
        rows, pos_map = self._repo.list_rows(
            limit=limit, kind=kind, status=status, offset=offset
        )
        now = int(time.time())
        return [_row(r, queue_position=pos_map.get(r["id"]), now=now) for r in rows]

    def running(self, kind: str | None = None) -> builtins.list[dict]:
        return [
            j
            for j in self.list(limit=50, status="running")
            if kind is None or j["kind"] == kind
        ]

    def running_count(self) -> int:
        return len(self.running())

    def list_queued(self, limit: int = 50) -> builtins.list[dict]:
        return self.list(limit=limit, status="queued")

    def queued_count(self) -> int:
        return self._queue.count_queued()

    def has_queued_exclusive(self, key: str) -> bool:
        return self._queue.has_queued_exclusive(key)

    def exclusive_running(self, key: str, *, started_after: int) -> bool:
        """Whether a live job holding *key* started at or after *started_after*."""
        rows = self._repo.running_since(started_after)
        return any(exclusive_key(r) == key and not self._probe(r)[0] for r in rows)

    def tail(self, job_id: str, lines: int = 200) -> dict | None:
        job = self.get(job_id)
        if not job:
            return None
        return self._logs.tail_job(job, lines=lines)

    # ---- lifecycle & finalization ------------------------------------------

    def refresh(self) -> None:
        """Reconcile running rows, drain pending finalizers, and dispatch FIFO queue."""
        now = int(time.time())
        self._repo.fail_stale_starting(now, now - 120)
        for r in self._repo.running_rows():
            done, code, status = self._probe(r)
            if done:
                self._repo.settle_running(r["id"], status, code, int(time.time()))
        if self._finalizers is not None:
            self._finalize_due(self._finalizers, now)
        if self._dispatch_queued() and self._finalizers is not None:
            self._finalize_due(self._finalizers, int(time.time()))

    def _finalize_due(self, finalizers: Mapping[str, Finalizer], now: int) -> None:
        kinds = sorted(finalizers)
        self._repo.mark_non_hook_finalizations_done(kinds)
        due = self._repo.due_finalizations(kinds, now)
        cur_now = int(time.time())
        for r in due:
            self._finalize(_row(r, now=cur_now), now)

    def _finalize_single(self, job_id: str, now: int) -> None:
        if self._finalizers is None:
            return
        row = self._repo.get_finalization_row(job_id)
        if (
            row is None
            or row["finalize_state"] != "pending"
            or row["status"] in ("starting", "running", "queued")
        ):
            return
        if row["kind"] not in self._finalizers:
            self._repo.mark_single_non_hook_done(job_id)
            return
        self._finalize(_row(row, now=int(time.time())), now)

    def _finalize(self, job: dict, now: int) -> None:
        if self._finalizers is None:
            raise RuntimeError("only a Jobs built with finalizers runs them")
        finalizer = self._finalizers[job["kind"]]
        attempt = _claimed_attempt(job)
        if attempt > _FINALIZE_MAX_ATTEMPTS:
            log.error(
                "finalizer for job %s (%s) gave up: %d attempts, the last recorded no outcome",
                job["id"],
                job["kind"],
                attempt - 1,
            )
            self._repo.give_up_finalization(
                job["id"],
                attempt - 1,
                f"gave up after {attempt - 1} attempts; the last recorded no outcome",
            )
            return
        if not self._repo.claim_finalization(
            job["id"], attempt, now + _finalize_backoff(attempt)
        ):
            return
        try:
            finalizer(self, job)
        except FinalizationSuperseded:
            log.info(
                "finalizer for job %s (%s) was overtaken (attempt %d)",
                job["id"],
                job["kind"],
                attempt,
            )
            return
        except Exception as exc:
            gave_up = attempt >= _FINALIZE_MAX_ATTEMPTS
            log.exception(
                "finalizer for job %s (%s) failed (attempt %d/%d%s)",
                job["id"],
                job["kind"],
                attempt,
                _FINALIZE_MAX_ATTEMPTS,
                ", giving up" if gave_up else "",
            )
            self._repo.finish_finalization(
                job["id"],
                attempt,
                "failed" if gave_up else "pending",
                f"{type(exc).__name__}: {exc}"[:500],
            )
        else:
            self._repo.finish_finalization(job["id"], attempt, "done")

    @contextmanager
    def complete(self, job: dict) -> Iterator[MusicScoutState]:
        """Commit a finalizer's effects together with marking its job done."""
        with MusicScoutState(self.db) as st, st.transaction():
            yield st
            if not self._repo.mark_finalization_done_in_tx(
                st.db, job["id"], _claimed_attempt(job)
            ):
                raise FinalizationSuperseded(job["id"])

    def _probe(self, r: sqlite3.Row) -> tuple[bool, int | None, str]:
        footer = self._logs.exit_from_log(r["log"])
        if r["runner"] == "local":
            return self._local.probe(r, footer)
        return self._beets.probe(r, footer, now=time.time())

    @staticmethod
    def _status_for(rc: int | None) -> str:
        return status_for_rc(rc)

    @staticmethod
    def _exit_from_log(path: str) -> int | None:
        return JobLogStore.exit_from_log(path)

    def new_id(self, kind: str) -> str:
        return f"{time.strftime('%Y%m%d_%H%M%S')}_{kind}_{uuid.uuid4().hex[:6]}"

    def _finished_from_blockers(self, blockers: Sequence[sqlite3.Row]) -> frozenset[str]:
        return frozenset(
            r["id"] for r in blockers if r["status"] == "running" and self._probe(r)[0]
        )

    def _guard_and_reserve(
        self, rec: dict, runner: str, exclusive_key_val: str | None
    ) -> str | None:
        res = self._queue.reserve_or_enqueue(
            rec, runner, exclusive_key_val, allow_queue=False,
            live_filter=self._finished_from_blockers, now=int(time.time()),
        )
        return None if res.ok else res.error

    def _activate_reservation(
        self,
        job_id: str,
        *,
        exec_id: str | None = None,
        pid: int | None = None,
        pid_identity: str | None = None,
    ) -> dict:
        row = self._repo.activate_reservation(
            job_id,
            exec_id=exec_id,
            pid=pid,
            pid_identity=pid_identity,
            keep_rows=_KEEP_ROWS,
        )
        return _row(row, now=int(time.time()))

    def _release_reservation(self, job_id: str) -> None:
        self._repo.release_reservation(job_id)

    def _on_local_exit(self, job_id: str, status: str, rc: int) -> None:
        self._repo.settle_running(job_id, status, rc, int(time.time()))
        job_queue.wake_dispatcher()

    def _launch_beets(
        self,
        jid: str,
        kind: str,
        title: str,
        argv: builtins.list[str],
        mode: str,
        env: dict[str, str] | None,
    ) -> dict:
        return self._beets.launch(
            job_id=jid,
            kind=kind,
            title=title,
            argv=argv,
            mode=mode,
            env=env,
            activate=self._activate_reservation,
        )

    def _launch_local(
        self,
        job_id: str,
        kind: str,
        title: str,
        argv: builtins.list[str],
        mode: str,
        log_path: Path,
    ) -> dict:
        return self._local.launch(
            job_id=job_id,
            kind=kind,
            title=title,
            argv=argv,
            mode=mode,
            log_path=log_path,
            activate=self._activate_reservation,
            on_exit=self._on_local_exit,
        )

    def _dispatch_queued(self) -> bool:
        any_failed = False
        while (
            claimed := self._queue.claim_next_eligible(
                live_filter=self._finished_from_blockers, now=int(time.time())
            )
        ) is not None:
            row, env = claimed
            jid = str(row["id"])
            runner = str(row["runner"])
            kind = str(row["kind"])
            title = str(row["title"])
            mode = str(row["mode"])
            try:
                argv = json.loads(row["argv"] or "[]")
            except ValueError:
                argv = []
            try:
                if not argv:
                    raise RuntimeError("empty argv")
                if runner == "beets":
                    if not self._beets.available:
                        raise DockerError(
                            "docker socket not mounted — beets jobs need /var/run/docker.sock"
                        )
                    self._launch_beets(jid, kind, title, argv, mode, env or None)
                elif runner == "local":
                    self._launch_local(jid, kind, title, argv, mode, Path(row["log"]))
                else:
                    raise RuntimeError(f"unknown runner {runner!r}")
            except (DockerError, OSError, RuntimeError) as exc:
                log.warning("queued job [%s] %s failed to dispatch: %s", jid, title, exc)
                self._queue.fail_starting(jid, now=int(time.time()), error=str(exc))
                any_failed = True
        return any_failed

    def _enqueue_and_launch(
        self,
        *,
        runner: str,
        kind: str,
        title: str,
        argv: builtins.list[str],
        mode: str,
        meta: dict | None,
        exclusive: str | None,
        origin: str,
        allow_queue: bool,
        env: dict[str, str] | None = None,
        job_id: str | None = None,
    ) -> dict:
        if not argv:
            return {"ok": False, "error": "empty argv"}
        if runner == "beets" and not self._beets.available:
            return {
                "ok": False,
                "error": "docker socket not mounted — beets jobs need /var/run/docker.sock",
            }
        clean_meta = dict(meta or {})
        if exclusive:
            clean_meta["exclusive"] = exclusive
        jid = job_id or self.new_id(kind)
        now = int(time.time())
        log_path = (
            self.beets_log_dir / f"{jid}.log"
            if runner == "beets"
            else self.local_log_dir / f"{jid}.log"
        )
        rec = {
            "id": jid,
            "kind": kind,
            "title": title,
            "argv": argv,
            "mode": mode,
            "runner": runner,
            "exec_id": None,
            "pid": None,
            "log": str(log_path),
            "started_ts": now,
            "queued_ts": now,
            "meta": clean_meta,
            "origin": origin,
        }
        res = self._queue.reserve_or_enqueue(
            rec, runner, exclusive, env=env, allow_queue=allow_queue,
            live_filter=self._finished_from_blockers, now=now,
        )
        if not res.ok:
            return {"ok": False, "error": res.error}
        if res.queued:
            job = self.get(jid)
            log.info(
                "job queued [%s] %s (pos=%s)",
                jid,
                title,
                job["queue_position"] if job else None,
            )
            return {"ok": True, "queued": True, "job": job}
        try:
            job = (
                self._launch_beets(jid, kind, title, argv, mode, env)
                if runner == "beets"
                else self._launch_local(jid, kind, title, argv, mode, log_path)
            )
        except (DockerError, OSError) as exc:
            self._release_reservation(jid)
            err = str(exc) if runner == "beets" else f"spawn failed: {exc}"
            return {"ok": False, "error": err}
        except BaseException:
            self._release_reservation(jid)
            raise
        return {"ok": True, "queued": False, "job": job}

    # ---- runners -----------------------------------------------------------

    def start_beets(
        self,
        *,
        kind: str,
        title: str,
        argv: builtins.list[str],
        mode: str = "run",
        meta: dict | None = None,
        env: dict[str, str] | None = None,
        exclusive: str | None = None,
        origin: str = "ui",
        job_id: str | None = None,
        allow_queue: bool = True,
    ) -> dict:
        """Detached exec in the beets container."""
        return self._enqueue_and_launch(
            runner="beets",
            kind=kind,
            title=title,
            argv=argv,
            mode=mode,
            meta=meta,
            exclusive=exclusive,
            origin=origin,
            allow_queue=allow_queue,
            env=env,
            job_id=job_id,
        )

    def start_local(
        self,
        *,
        kind: str,
        title: str,
        argv: builtins.list[str],
        mode: str = "run",
        meta: dict | None = None,
        exclusive: str | None = None,
        origin: str = "ui",
        allow_queue: bool = True,
    ) -> dict:
        return self._enqueue_and_launch(
            runner="local",
            kind=kind,
            title=title,
            argv=argv,
            mode=mode,
            meta=meta,
            exclusive=exclusive,
            origin=origin,
            allow_queue=allow_queue,
        )

    # ---- cancel & housekeeping ---------------------------------------------

    def _recorded_process_lives(self, r: sqlite3.Row | dict) -> bool:
        return self._local.recorded_process_lives(r)

    def cancel(self, job_id: str, force: bool = False) -> dict:
        now = int(time.time())
        if self._queue.cancel_queued(job_id, now=now):
            if self._finalizers is not None:
                self._finalize_single(job_id, now)
            job_queue.wake_dispatcher()
            return {"ok": True, "cancelled": True, "signal": None, "job": self.get(job_id)}
        job = self.get(job_id)
        if not job:
            return {"ok": False, "error": "unknown job"}
        if job["status"] != "running":
            return {"ok": False, "error": f"job is {job['status']}"}
        sig = "KILL" if force else "TERM"
        sig_num = signal.SIGKILL if force else signal.SIGTERM
        res = (
            self._local.cancel(job, sig, sig_num)
            if job["runner"] == "local"
            else self._beets.cancel(job_id, sig)
        )
        if res.get("ok"):
            job_queue.wake_dispatcher()
        return res

    def prune_logs(self) -> int:
        return self._logs.prune_logs(now=time.time())


def music_scout_argv(*args: str) -> list[str]:
    """argv for running Music Scout's own CLI as a local job."""
    return [sys.executable, "-m", "music_scout.cli", *args]


def music_scout_args(argv: list[str]) -> list[str]:
    """The CLI arguments in an argv ``music_scout_argv`` built."""
    return argv[3:]


__all__ = [
    "BEETS_JOB_LOG_DIR",
    "BEETS_JOB_PID_DIR",
    "PASS_EXCLUSIVE",
    "FinalizationSuperseded",
    "Finalizer",
    "Jobs",
    "music_scout_args",
    "music_scout_argv",
    "parse_progress",
]
