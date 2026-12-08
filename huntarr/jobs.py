"""The job engine — every long-running thing the UI can start, tracked.

A *job* is one bounded process with a log file, a start/finish time, an exit
code and a status. Two runners:

  * ``beets``  — ``docker exec`` into the beets container as
    ``cfg.beets_exec_user`` (or the container's default user). The exec'd
    shell redirects stdout+stderr to ``<automation_dir>/logs/jobs/<id>.log``
    (visible to huntarr under ``cfg.beets_automation_dir / "logs/jobs/<id>.log"``),
    records the child PID in a pidfile so the job can be cancelled, and
    appends ``exit=N`` when done — the only trustworthy exit code after a
    daemon restart.
  * ``local``  — a subprocess of huntarr itself (``huntarr pass``,
    ``huntarr seed-gaps`` …) with its log under ``<state_dir>/logs/jobs/``.

Records live in the ``jobs`` table of huntarr.db. Nothing here decides *what*
is safe to run — that is ``beetcmd`` (beet subcommand policy) and
``beetsops.SCRIPTS`` (the curated automation catalogue). This module only
runs argv lists it is handed, never shell strings from the network.

Reads never reconcile. Apart from a local job's own reaper thread recording
its exit, only the reconciler — the scheduler, the one caller of
``refresh()`` — settles finished rows, and only it drains the finalization
outbox: a settled job's kind may have a *finalizer*
(``job_finalizers.REGISTRY``, handed in as ``Jobs(cfg, finalizers=...)``).
Its progress lives in the row's
``finalize_*`` columns: ``pending`` until the hook succeeds (``done``); a hook
that raises, or dies with the process, is retried with backoff and ends
``failed`` after ``_FINALIZE_MAX_ATTEMPTS``. These columns are the one record
that a job was finalized. Delivery is at-least-once, so a hook either writes
its effects through ``Jobs.complete(job)``, which commits them with the
``done`` mark so they land once, or is idempotent. That is how a removal's
huntarr-side bookkeeping follows the job's OUTCOME rather than its start
(removal_saga.start_removal).

Progress is parsed heuristically from the log tail (``n/m``, ``NN%``,
``[n/m]``) — good enough for a progress bar, never load-bearing.
"""
from __future__ import annotations

import builtins
import json
import logging
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path

from huntarr import db as huntarr_db
from huntarr import job_queue, proc_identity, proc_registry
from huntarr.config import HuntarrConfig
from huntarr.dockerctl import DockerClient, DockerError
from huntarr.domain import tail_file
from huntarr.state import HuntarrState

log = logging.getLogger("huntarr.jobs")

# container-side paths (inside beets)
BEETS_JOB_LOG_DIR = "/config/automation/logs/jobs"
BEETS_JOB_PID_DIR = "/config/automation/state/jobs"

# exclusive key of a UI-started `huntarr pass` job: it holds the pass lock
PASS_EXCLUSIVE = "huntarr-pass"

_KEEP_ROWS = 400
_LOG_KEEP_DAYS = 14
_MAX_CONCURRENT = dict(job_queue.DEFAULT_MAX_CONCURRENT)
_FINALIZE_MAX_ATTEMPTS = 8
_FINALIZE_BACKOFF_S = 30
_FINALIZE_BACKOFF_CAP_S = 3600
# The claimed attempt settles the job, unless another claimant or outcome came first.
_MARK_DONE = ("UPDATE jobs SET finalize_state='done', finalize_error=''"
              " WHERE id=? AND finalize_attempts=? AND finalize_state='pending'")

_PROGRESS_RES = (
    re.compile(r"\[(\d+)/(\d+)\]"),
    re.compile(r"\b(\d+)\s*/\s*(\d+)\b(?!\s*[km]?b)", re.IGNORECASE),
    re.compile(r"\b(\d{1,3}(?:\.\d)?)\s*%"),
)

_START_LOCK = threading.Lock()

Finalizer = Callable[["Jobs", dict], None]


class FinalizationSuperseded(Exception):
    """A hook's claim no longer holds its job (``Jobs.complete``): another attempt was
    claimed, or an outcome recorded, while it ran. Its effects were rolled back."""


def _proc_tag(job_id: str) -> tuple[str, str]:
    """proc_registry tag of a local job's child process."""
    return ("local_job", job_id)


def _exclusive_key(r: sqlite3.Row) -> str | None:
    try:
        return json.loads(r["meta"] or "{}").get("exclusive")
    except (TypeError, ValueError, AttributeError):
        return None


def _update_if_any(c: sqlite3.Connection, assign: str, assign_args: tuple,
                   where: str, where_args: tuple) -> None:
    """UPDATE jobs only when some row matches. An UPDATE takes the write lock
    even when it changes nothing, and the reconciler runs every few seconds."""
    if c.execute(f"SELECT EXISTS(SELECT 1 FROM jobs WHERE {where})", where_args).fetchone()[0]:
        c.execute(f"UPDATE jobs SET {assign} WHERE {where}", (*assign_args, *where_args))
        c.commit()


def _claimed_attempt(job: dict) -> int:
    """The attempt a hook handed *job* runs under: the claim was made from this snapshot."""
    return job["finalize_attempts"] + 1


def _finalize_backoff(attempt: int) -> int:
    return min(_FINALIZE_BACKOFF_CAP_S, _FINALIZE_BACKOFF_S << (attempt - 1))


def _conn(db: Path) -> sqlite3.Connection:
    return huntarr_db.open_huntarr_db(db, timeout=15.0)


def _row(r: sqlite3.Row, *, queue_position: int | None = None) -> dict:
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
        d["duration"] = (d["finished_ts"] or int(time.time())) - d["started_ts"]
    d["command"] = shlex.join(d["argv"]) if d["argv"] else ""
    return d


def parse_progress(text: str) -> dict:
    """Best-effort {pct, done, total, last} from a log tail."""
    out: dict = {"pct": None, "done": None, "total": None, "last": ""}
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return out
    out["last"] = lines[-1][-240:]
    for ln in reversed(lines[-40:]):
        if ln.startswith("exit=") or ln.startswith("#"):
            continue
        m = _PROGRESS_RES[0].search(ln) or _PROGRESS_RES[1].search(ln)
        if m:
            done, total = int(m.group(1)), int(m.group(2))
            if 0 < total < 10_000_000 and done <= total:
                out.update(done=done, total=total,
                           pct=round(100.0 * done / total, 1))
                return out
        m = _PROGRESS_RES[2].search(ln)
        if m:
            pct = float(m.group(1))
            if 0 <= pct <= 100:
                out["pct"] = pct
                return out
    return out


class Jobs:
    def __init__(
        self,
        cfg: HuntarrConfig,
        *,
        finalizers: Mapping[str, Finalizer] | None = None,
        pid_identity: Callable[[int], str | None] = proc_identity.identity,
    ):
        """*finalizers* makes this instance the reconciler's: ``refresh()``
        then also drains the finalization outbox. Without it ``refresh()``
        only settles rows and leaves finalization pending."""
        self.cfg = cfg
        self.db = cfg.state_db
        self.docker = DockerClient(cfg.docker_sock)
        self.local_log_dir = cfg.log_dir / "jobs"
        # huntarr-side view of the beets job log dir
        self.beets_log_dir = cfg.beets_automation_dir / "logs" / "jobs"
        self._finalizers = dict(finalizers) if finalizers is not None else None
        self._pid_identity = pid_identity
        self._queue = job_queue.JobQueue(self.db, lock=_START_LOCK, conn_fn=lambda p: _conn(p))

    def _beets_job_dirs(self) -> tuple[str, str]:
        base = self.cfg.beets_automation_container_dir
        if base == "/config/automation":
            return BEETS_JOB_LOG_DIR, BEETS_JOB_PID_DIR
        return f"{base}/logs/jobs", f"{base}/state/jobs"

    # ---- queries -------------------------------------------------------------

    def get(self, job_id: str) -> dict | None:
        c = _conn(self.db)
        try:
            r = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if r is None:
                return None
            pos = job_queue.queue_position_for(c, job_id) if r["status"] == "queued" else None
            return _row(r, queue_position=pos)
        finally:
            c.close()

    def list(self, limit: int = 60, kind: str = "", status: str = "",
             offset: int = 0) -> list[dict]:
        where: list[str] = []
        args: list[str | int] = []
        if kind:
            where.append("kind=?")
            args.append(kind)
        if status == "running":
            where.append("status='running'")
        elif status == "finished":
            where.append("status NOT IN ('running', 'starting', 'queued')")
        elif status:
            where.append("status=?")
            args.append(status)
        sql = "SELECT * FROM jobs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        order = (
            "queue_seq ASC, rowid ASC"
            if status == "queued"
            else "COALESCE(NULLIF(started_ts, 0), queued_ts) DESC, rowid DESC"
        )
        sql += f" ORDER BY {order} LIMIT ? OFFSET ?"
        args += [limit, offset]
        c = _conn(self.db)
        try:
            rows = c.execute(sql, args).fetchall()
            pos_map = (
                job_queue.queue_positions(c)
                if any(r["status"] == "queued" for r in rows)
                else {}
            )
            return [_row(r, queue_position=pos_map.get(r["id"])) for r in rows]
        finally:
            c.close()

    # Jobs.list shadows the builtin in this class body's annotations from here on.
    def running(self, kind: str | None = None) -> builtins.list[dict]:
        return [j for j in self.list(limit=50, status="running")
                if kind is None or j["kind"] == kind]

    def running_count(self) -> int:
        return len(self.running())

    def list_queued(self, limit: int = 50) -> builtins.list[dict]:
        return self.list(limit=limit, status="queued")

    def queued_count(self) -> int:
        return self._queue.count_queued()

    def has_queued_exclusive(self, key: str) -> bool:
        return self._queue.has_queued_exclusive(key)

    def exclusive_running(self, key: str, *, started_after: int) -> bool:
        """Whether a job holding the exclusive *key*, started at or after
        *started_after* (epoch seconds), is still running, by the reconciler's
        own read-only probe. Settles nothing."""
        c = _conn(self.db)
        try:
            rows = c.execute("SELECT * FROM jobs WHERE status='running' AND started_ts >= ?",
                             (started_after,)).fetchall()
        finally:
            c.close()
        return any(_exclusive_key(r) == key and not self._probe(r)[0] for r in rows)

    def tail(self, job_id: str, lines: int = 200) -> dict | None:
        job = self.get(job_id)
        if not job:
            return None
        text = "" if job["status"] == "queued" else tail_file(job["log"], lines=lines)
        return {"job": job, "text": text, "progress": parse_progress(text)}

    # ---- lifecycle -----------------------------------------------------------

    def refresh(self) -> None:
        """Reconcile every running row with reality; drain pending finalizers;
        then dispatch any eligible FIFO queued jobs."""
        now = int(time.time())
        c = _conn(self.db)
        try:
            _update_if_any(c, "status='failed', exit_code=1, finished_ts=?, env='{}'", (now,),
                           "status='starting' AND started_ts < ?", (now - 120,))
            rows = c.execute(
                "SELECT * FROM jobs WHERE status='running'").fetchall()
            for r in rows:
                done, code, status = self._probe(r)
                if done:
                    self._settle(c, r["id"], status, code)
        finally:
            c.close()
        if self._finalizers is not None:
            self._finalize_due(self._finalizers, now)
        if self._dispatch_queued() and self._finalizers is not None:
            self._finalize_due(self._finalizers, int(time.time()))

    @staticmethod
    def _settle(c: sqlite3.Connection, job_id: str, status: str,
                code: int | None) -> None:
        """Flip running → terminal; a row already settled by a racer keeps
        its first outcome."""
        c.execute(
            "UPDATE jobs SET status=?, exit_code=?, finished_ts=?"
            " WHERE id=? AND status='running'",
            (status, code, int(time.time()), job_id))
        c.commit()

    def _finalize_due(self, finalizers: Mapping[str, Finalizer], now: int) -> None:
        """Settled rows of kinds without a finalizer are done; every due row
        of a kind with one gets an attempt."""
        kinds = sorted(finalizers)
        qmarks = ",".join("?" * len(kinds))
        c = _conn(self.db)
        try:
            _update_if_any(c, "finalize_state='done'", (),
                           "finalize_state='pending' AND status NOT IN ('starting', 'running', 'queued')"
                           f" AND kind NOT IN ({qmarks})", tuple(kinds))
            due = c.execute(
                "SELECT * FROM jobs WHERE finalize_state='pending'"
                " AND status NOT IN ('starting', 'running', 'queued') AND finalize_next_ts <= ?"
                f" AND kind IN ({qmarks}) ORDER BY started_ts",
                (now, *kinds),
            ).fetchall()
        finally:
            c.close()
        for r in due:
            self._finalize(_row(r), now)

    def _finalize_single(self, job_id: str, now: int) -> None:
        """Synchronously finalize a single settled/cancelled job (without touching others)."""
        if self._finalizers is None:
            return
        c = _conn(self.db)
        try:
            row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if (
                row is None
                or row["finalize_state"] != "pending"
                or row["status"] in ("starting", "running", "queued")
            ):
                return
            if row["kind"] not in self._finalizers:
                _update_if_any(
                    c, "finalize_state='done'", (),
                    "id=? AND finalize_state='pending'", (job_id,),
                )
                return
            job = _row(row)
        finally:
            c.close()
        self._finalize(job, now)

    def _finalize(self, job: dict, now: int) -> None:
        """One attempt. The claim bumps the attempt count and books the next
        retry in one compare-and-set, so a crash mid-hook is retried later
        and only the claimant's outcome lands. Attempts that died with the
        process recorded no outcome; once they reach the cap the row fails
        instead of being claimed again."""
        if self._finalizers is None:
            raise RuntimeError("only a Jobs built with finalizers runs them")
        finalizer = self._finalizers[job["kind"]]
        attempt = _claimed_attempt(job)
        c = _conn(self.db)
        try:
            if attempt > _FINALIZE_MAX_ATTEMPTS:
                log.error("finalizer for job %s (%s) gave up: %d attempts, the last"
                          " recorded no outcome", job["id"], job["kind"], attempt - 1)
                c.execute(
                    "UPDATE jobs SET finalize_state='failed', finalize_error=?"
                    " WHERE id=? AND finalize_state='pending' AND finalize_attempts=?",
                    (f"gave up after {attempt - 1} attempts; the last recorded no outcome",
                     job["id"], attempt - 1),
                )
                c.commit()
                return
            cur = c.execute(
                "UPDATE jobs SET finalize_attempts=?, finalize_next_ts=?"
                " WHERE id=? AND finalize_state='pending' AND finalize_attempts=?",
                (attempt, now + _finalize_backoff(attempt), job["id"], attempt - 1),
            )
            c.commit()
            if cur.rowcount != 1:
                return
            try:
                finalizer(self, job)
            except FinalizationSuperseded:
                log.info("finalizer for job %s (%s) was overtaken (attempt %d)",
                         job["id"], job["kind"], attempt)
                return
            except Exception as exc:
                gave_up = attempt >= _FINALIZE_MAX_ATTEMPTS
                log.exception("finalizer for job %s (%s) failed (attempt %d/%d%s)",
                              job["id"], job["kind"], attempt, _FINALIZE_MAX_ATTEMPTS,
                              ", giving up" if gave_up else "")
                c.execute(
                    "UPDATE jobs SET finalize_state=?, finalize_error=?"
                    " WHERE id=? AND finalize_attempts=? AND finalize_state='pending'",
                    ("failed" if gave_up else "pending", f"{type(exc).__name__}: {exc}"[:500],
                     job["id"], attempt),
                )
            else:
                c.execute(_MARK_DONE, (job["id"], attempt))
            c.commit()
        finally:
            c.close()

    @contextmanager
    def complete(self, job: dict) -> Iterator[HuntarrState]:
        """A hook's effects and its job's ``done`` mark, committed together.

        The hook writes its effects through the yielded state, whose connection holds
        ``BEGIN IMMEDIATE``: never through another connection, which would wait on this
        one's write lock. On exit the job is marked done under the attempt the hook was
        claimed for, and both commit. If that claim no longer holds the job, both roll
        back and ``FinalizationSuperseded`` tells the hook to skip its after-commit work.
        A hook that never calls this is marked done when it returns."""
        with HuntarrState(self.db) as st, st.transaction():
            yield st
            if st.db.execute(_MARK_DONE, (job["id"], _claimed_attempt(job))).rowcount != 1:
                raise FinalizationSuperseded(job["id"])

    def _probe(self, r: sqlite3.Row) -> tuple[bool, int | None, str]:
        """(finished?, exit_code, status) for a running row. Read-only: the
        caller decides whether to settle.

        A local job with no Popen handle in this process (huntarr restarted)
        counts as alive only while its recorded ``proc_identity`` still
        matches. Hosts without procfs have no identity, so such a job is
        marked lost (fail-safe) unless its log footer has its exit code."""
        footer = self._exit_from_log(r["log"])
        if r["runner"] == "local":
            proc = proc_registry.get(_proc_tag(r["id"]))
            if proc is not None:
                rc = proc.poll()
                if rc is None:
                    return False, None, "running"
                return True, rc, self._status_for(rc)
            # no handle: huntarr restarted → trust the footer, else the very
            # process recorded at spawn must still be alive (PIDs recycle).
            if footer is not None:
                return True, footer, self._status_for(footer)
            if self._recorded_process_lives(r):
                return False, None, "running"
            return True, None, "lost"
        # beets runner: inspect docker exec FIRST so stdout lines cannot fake completion
        info = self.docker.exec_inspect(r["exec_id"] or "")
        if info.get("running"):
            return False, None, "running"
        if info.get("unreachable"):
            # docker socket hiccup — only trust footer if already written, else keep running
            if footer is not None:
                return True, footer, self._status_for(footer)
            return False, None, "running"
        if footer is not None:
            return True, footer, self._status_for(footer)
        # exec is gone and no footer yet: brief flush grace or hard kill
        grace = time.time() - r["started_ts"] < 20
        if grace and info.get("exit_code") is None:
            return False, None, "running"
        if info.get("exit_code") is not None:
            rc = int(info["exit_code"])
            return True, rc, self._status_for(rc)
        return True, None, "lost"

    @staticmethod
    def _status_for(rc: int | None) -> str:
        if rc is None:
            return "lost"
        if rc == 0:
            return "ok"
        if rc in (-9, -15, 137, 143):
            return "killed"
        return "failed"

    @staticmethod
    def _exit_from_log(path: str) -> int | None:
        tail = tail_file(path, lines=3)
        for line in reversed(tail.splitlines()):
            if line.startswith("exit="):
                try:
                    return int(line[5:].strip())
                except ValueError:
                    return None
        return None

    @staticmethod
    def _prune_history(c: sqlite3.Connection) -> None:
        """Bounded history: keep the newest ``_KEEP_ROWS`` finished rows. An
        active row, queued row, or one whose finalizer is still owed, is never dropped."""
        c.execute("DELETE FROM jobs WHERE id IN (SELECT id FROM jobs"
                  " WHERE status NOT IN ('running', 'starting', 'queued')"
                  " AND finalize_state!='pending'"
                  " ORDER BY COALESCE(NULLIF(started_ts, 0), queued_ts) DESC"
                  " LIMIT -1 OFFSET ?)", (_KEEP_ROWS,))

    def new_id(self, kind: str) -> str:
        return f"{time.strftime('%Y%m%d_%H%M%S')}_{kind}_{uuid.uuid4().hex[:6]}"

    def _finished_from_blockers(self, blockers: Sequence[sqlite3.Row]) -> frozenset[str]:
        return frozenset(
            r["id"] for r in blockers if r["status"] == "running" and self._probe(r)[0]
        )

    def _guard_and_reserve(self, rec: dict, runner: str, exclusive_key: str | None) -> str | None:
        """Reserve an immediate 'starting' row without enqueueing (legacy test helper)."""
        res = self._queue.reserve_or_enqueue(
            rec, runner, exclusive_key, allow_queue=False,
            live_filter=self._finished_from_blockers,
        )
        return None if res.ok else res.error

    def _activate_reservation(self, job_id: str, *, exec_id: str | None = None,
                              pid: int | None = None,
                              pid_identity: str | None = None) -> dict:
        c = _conn(self.db)
        try:
            c.execute(
                "UPDATE jobs SET status='running', exec_id=COALESCE(?, exec_id),"
                " pid=COALESCE(?, pid), pid_identity=COALESCE(?, pid_identity),"
                " env='{}' WHERE id=?",
                (exec_id, pid, pid_identity, job_id),
            )
            self._prune_history(c)
            c.commit()
            r = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        finally:
            c.close()
        if r is None:  # a reservation row is never deleted once it is running
            raise RuntimeError(f"job {job_id} lost its row as it started")
        return _row(r)

    def _release_reservation(self, job_id: str) -> None:
        c = _conn(self.db)
        try:
            c.execute("DELETE FROM jobs WHERE id=? AND status='starting'", (job_id,))
            c.commit()
        finally:
            c.close()

    # ---- shared runners & queue dispatcher --------------------------------

    def _launch_beets(self, jid: str, kind: str, title: str,
                      argv: builtins.list[str], mode: str,
                      env: dict[str, str] | None) -> dict:
        c_log_dir, c_pid_dir = self._beets_job_dirs()
        c_log = f"{c_log_dir}/{jid}.log"
        c_pid = f"{c_pid_dir}/{jid}.pid"
        header = f"# huntarr job {jid} [{kind} · {mode}] {title}"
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
            self.cfg.beets_container, ["sh", "-c", script],
            user=self.cfg.beets_exec_user, detach=True, timeout=30,
            env=env or None)
        job = self._activate_reservation(jid, exec_id=res["exec_id"])
        log.info("job started [%s] %s: %s", jid, title, shlex.join(argv))
        return job

    def _launch_local(self, job_id: str, kind: str, title: str,
                      argv: builtins.list[str], mode: str, log_path: Path) -> dict:
        self.local_log_dir.mkdir(parents=True, exist_ok=True)
        fh = None
        proc = None
        try:
            fh = open(log_path, "ab")  # noqa: SIM115 - the child writes to it; the reaper thread closes it
            fh.write((f"# huntarr job {job_id} [{kind} · {mode}] {title}\n"
                      f"# started {time.strftime('%F %T')}\n"
                      f"# argv: {shlex.join(argv)}\n").encode())
            fh.flush()
            proc = proc_registry.spawn_group(argv, tag=_proc_tag(job_id), stdout=fh,
                                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
            job = self._activate_reservation(job_id, pid=proc.pid,
                                             pid_identity=self._pid_identity(proc.pid))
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
                fh.write((f"# finished {time.strftime('%F %T')}\n"
                          f"exit={rc}\n").encode())
                fh.flush()
            except OSError:
                pass
            finally:
                with suppress(OSError):
                    fh.close()
            c = _conn(self.db)
            try:
                self._settle(c, job_id, self._status_for(rc), rc)
            except sqlite3.Error:
                log.exception("failed settling local job %s", job_id)
            finally:
                c.close()
            proc_registry.unregister(proc)
            job_queue.wake_dispatcher()
        threading.Thread(target=reap, daemon=True, name=f"job-{job_id}").start()
        log.info("job started [%s] %s: %s", job_id, title, shlex.join(argv))
        return job

    def _dispatch_queued(self) -> bool:
        """Promote eligible queued jobs in HoL-free FIFO order.

        Returns True if any claimed queued job failed to spawn (so the caller
        can immediately drain finalizers for its failure/compensation).
        """
        any_failed = False
        while (claimed := self._queue.claim_next_eligible(live_filter=self._finished_from_blockers)) is not None:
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
                    if not self.docker.available:
                        raise DockerError("docker socket not mounted — beets jobs need /var/run/docker.sock")
                    self._launch_beets(jid, kind, title, argv, mode, env or None)
                elif runner == "local":
                    self._launch_local(jid, kind, title, argv, mode, Path(row["log"]))
                else:
                    raise RuntimeError(f"unknown runner {runner!r}")
            except (DockerError, OSError, RuntimeError) as exc:
                log.warning("queued job [%s] %s failed to dispatch: %s", jid, title, exc)
                self._queue.fail_starting(jid, error=str(exc))
                any_failed = True
        return any_failed

    # ---- beets runner ------------------------------------------------------

    def start_beets(self, *, kind: str, title: str, argv: builtins.list[str],
                    mode: str = "run", meta: dict | None = None,
                    env: dict[str, str] | None = None,
                    exclusive: str | None = None,
                    origin: str = "ui",
                    job_id: str | None = None,
                    allow_queue: bool = True) -> dict:
        """Detached exec in the beets container. `argv` is executed verbatim
        (no shell interpretation of its elements)."""
        if not argv:
            return {"ok": False, "error": "empty argv"}
        if not self.docker.available:
            return {"ok": False, "error": "docker socket not mounted — "
                    "beets jobs need /var/run/docker.sock"}
        meta = dict(meta or {})
        if exclusive:
            meta["exclusive"] = exclusive

        jid = job_id or self.new_id(kind)
        now = int(time.time())
        rec = {"id": jid, "kind": kind, "title": title, "argv": argv,
               "mode": mode, "runner": "beets", "exec_id": None,
               "log": str(self.beets_log_dir / f"{jid}.log"),
               "started_ts": now, "queued_ts": now, "meta": meta, "origin": origin}
        res = self._queue.reserve_or_enqueue(
            rec, "beets", exclusive, env=env, allow_queue=allow_queue,
            live_filter=self._finished_from_blockers,
        )
        if not res.ok:
            return {"ok": False, "error": res.error}
        if res.queued:
            job = self.get(jid)
            log.info("job queued [%s] %s (pos=%s)", jid, title, job["queue_position"] if job else None)
            return {"ok": True, "queued": True, "job": job}

        try:
            job = self._launch_beets(jid, kind, title, argv, mode, env)
        except DockerError as exc:
            self._release_reservation(jid)
            return {"ok": False, "error": str(exc)}
        except BaseException:
            self._release_reservation(jid)
            raise
        return {"ok": True, "queued": False, "job": job}

    # ---- local runner ------------------------------------------------------

    def start_local(self, *, kind: str, title: str, argv: builtins.list[str],
                    mode: str = "run", meta: dict | None = None,
                    exclusive: str | None = None,
                    origin: str = "ui",
                    allow_queue: bool = True) -> dict:
        if not argv:
            return {"ok": False, "error": "empty argv"}
        meta = dict(meta or {})
        if exclusive:
            meta["exclusive"] = exclusive

        job_id = self.new_id(kind)
        log_path = self.local_log_dir / f"{job_id}.log"
        now = int(time.time())
        rec = {"id": job_id, "kind": kind, "title": title, "argv": argv,
               "mode": mode, "runner": "local", "pid": None,
               "log": str(log_path), "started_ts": now, "queued_ts": now,
               "meta": meta, "origin": origin}
        res = self._queue.reserve_or_enqueue(
            rec, "local", exclusive, allow_queue=allow_queue,
            live_filter=self._finished_from_blockers,
        )
        if not res.ok:
            return {"ok": False, "error": res.error}
        if res.queued:
            job = self.get(job_id)
            log.info("job queued [%s] %s (pos=%s)", job_id, title, job["queue_position"] if job else None)
            return {"ok": True, "queued": True, "job": job}

        try:
            job = self._launch_local(job_id, kind, title, argv, mode, log_path)
        except OSError as exc:
            self._release_reservation(job_id)
            return {"ok": False, "error": f"spawn failed: {exc}"}
        except BaseException:
            self._release_reservation(job_id)
            raise
        return {"ok": True, "queued": False, "job": job}

    # ---- cancel ------------------------------------------------------------

    def _recorded_process_lives(self, r: sqlite3.Row | dict) -> bool:
        """The very process recorded at spawn still runs: a bare PID may be recycled."""
        recorded = r["pid_identity"]
        return bool(r["pid"] and recorded and self._pid_identity(int(r["pid"])) == recorded)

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
        if job["runner"] == "local":
            proc = proc_registry.get(_proc_tag(job_id))
            if proc is not None:
                pid = proc.pid
            elif self._recorded_process_lives(job):
                pid = job["pid"]
            else:
                return {"ok": False, "error": "the job's process is gone"}
            try:
                proc_registry.signal_group(int(pid), sig_num)
            except ProcessLookupError:
                return {"ok": False, "error": f"process group {pid} not found"}
            except OSError as exc:
                return {"ok": False, "error": str(exc)}
            job_queue.wake_dispatcher()
            return {"ok": True, "signal": sig}

        c_log_dir, c_pid_dir = self._beets_job_dirs()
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
            res = self.docker.exec_run(self.cfg.beets_container,
                                       ["sh", "-c", script],
                                       user=self.cfg.beets_exec_user,
                                       timeout=20)
        except DockerError as exc:
            return {"ok": False, "error": str(exc)}
        out = res["output"].strip()[:200]
        if res.get("exit_code") != 0 or "killed " not in out:
            return {"ok": False, "error": out or f"cancel failed (rc={res.get('exit_code')})",
                    "signal": sig, "output": out}
        job_queue.wake_dispatcher()
        return {"ok": True, "signal": sig, "output": out}

    # ---- housekeeping ------------------------------------------------------

    def prune_logs(self) -> int:
        """Prune old writable local job logs (never touch ro beets logs)."""
        n = 0
        cutoff = time.time() - _LOG_KEEP_DAYS * 86_400
        try:
            entries = list(self.local_log_dir.iterdir())
        except OSError:
            return 0
        for p in entries:
            if p.suffix != ".log":
                continue
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
                    n += 1
            except OSError:
                continue
        return n


def huntarr_argv(*args: str) -> list[str]:
    """argv for running huntarr's own CLI as a local job."""
    return [sys.executable, "-m", "huntarr.cli", *args]


def huntarr_args(argv: list[str]) -> list[str]:
    """The CLI arguments in an argv ``huntarr_argv`` built."""
    return argv[3:]
