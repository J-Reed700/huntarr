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
(libops.start_removal).

Progress is parsed heuristically from the log tail (``n/m``, ``NN%``,
``[n/m]``) — good enough for a progress bar, never load-bearing.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from huntarr import config as huntarr_config, db as huntarr_db, proc_identity, proc_registry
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
_MAX_CONCURRENT = {"beets": 3, "local": 2}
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


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    try:
        d["argv"] = json.loads(d["argv"])
    except (TypeError, ValueError):
        d["argv"] = []
    try:
        d["meta"] = json.loads(d["meta"])
    except (TypeError, ValueError):
        d["meta"] = {}
    d["duration"] = ((d["finished_ts"] or int(time.time())) - d["started_ts"])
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

    def _beets_job_dirs(self) -> tuple[str, str]:
        base = huntarr_config.beets_automation_dir_str(self.cfg)
        if base == "/config/automation":
            return BEETS_JOB_LOG_DIR, BEETS_JOB_PID_DIR
        return f"{base}/logs/jobs", f"{base}/state/jobs"

    # ---- queries -------------------------------------------------------------

    def get(self, job_id: str) -> dict | None:
        c = _conn(self.db)
        try:
            return _row(c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
        finally:
            c.close()

    def list(self, limit: int = 60, kind: str = "", status: str = "",
             offset: int = 0) -> list[dict]:
        where, args = [], []
        if kind:
            where.append("kind=?")
            args.append(kind)
        if status == "running":
            where.append("status='running'")
        elif status == "finished":
            where.append("status NOT IN ('running', 'starting')")
        elif status:
            where.append("status=?")
            args.append(status)
        sql = "SELECT * FROM jobs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY started_ts DESC LIMIT ? OFFSET ?"
        args += [limit, offset]
        c = _conn(self.db)
        try:
            return [_row(r) for r in c.execute(sql, args).fetchall()]
        finally:
            c.close()

    def running(self, kind: str | None = None) -> list[dict]:
        return [j for j in self.list(limit=50, status="running")
                if kind is None or j["kind"] == kind]

    def running_count(self) -> int:
        return len(self.running())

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
        text = tail_file(job["log"], lines=lines)
        return {"job": job, "text": text, "progress": parse_progress(text)}

    # ---- lifecycle -----------------------------------------------------------

    def refresh(self) -> None:
        """Reconcile every running row with reality; finished rows freeze.
        With a finalizer registry, then drain the finalization outbox."""
        now = int(time.time())
        c = _conn(self.db)
        try:
            _update_if_any(c, "status='failed', finished_ts=?", (now,),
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
            self._finalize_due(now)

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

    def _finalize_due(self, now: int) -> None:
        """Settled rows of kinds without a finalizer are done; every due row
        of a kind with one gets an attempt."""
        kinds = sorted(self._finalizers)
        qmarks = ",".join("?" * len(kinds))
        c = _conn(self.db)
        try:
            _update_if_any(c, "finalize_state='done'", (),
                           "finalize_state='pending' AND status NOT IN ('starting', 'running')"
                           f" AND kind NOT IN ({qmarks})", tuple(kinds))
            due = c.execute(
                "SELECT * FROM jobs WHERE finalize_state='pending'"
                " AND status NOT IN ('starting', 'running') AND finalize_next_ts <= ?"
                f" AND kind IN ({qmarks}) ORDER BY started_ts",
                (now, *kinds),
            ).fetchall()
        finally:
            c.close()
        for r in due:
            self._finalize(_row(r), now)

    def _finalize(self, job: dict, now: int) -> None:
        """One attempt. The claim bumps the attempt count and books the next
        retry in one compare-and-set, so a crash mid-hook is retried later
        and only the claimant's outcome lands. Attempts that died with the
        process recorded no outcome; once they reach the cap the row fails
        instead of being claimed again."""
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
                self._finalizers[job["kind"]](self, job)
            except FinalizationSuperseded:
                log.info("finalizer for job %s (%s) was overtaken (attempt %d)",
                         job["id"], job["kind"], attempt)
                return
            except Exception as exc:                 # noqa: BLE001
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
        active row, or one whose finalizer is still owed, is never dropped."""
        c.execute("DELETE FROM jobs WHERE id IN (SELECT id FROM jobs"
                  " WHERE status NOT IN ('running', 'starting')"
                  " AND finalize_state!='pending' ORDER BY started_ts DESC"
                  " LIMIT -1 OFFSET ?)", (_KEEP_ROWS,))

    def new_id(self, kind: str) -> str:
        return f"{time.strftime('%Y%m%d_%H%M%S')}_{kind}_{uuid.uuid4().hex[:6]}"

    def _guard_and_reserve(self, rec: dict, runner: str, exclusive_key: str | None) -> str | None:
        """Check the active-job limits and the exclusive key, and insert a
        'starting' reservation row, atomically. Returns why the start is
        refused, or None. Reads never reconcile, so a job whose process has
        finished can still be 'running' here. After a refusal, the rows that
        blocked it are probed outside every lock. The probe is the
        reconciler's own and is read-only, and the rows are left for the
        reconciler to settle. The guard is then retried once without the
        finished ones."""
        with _START_LOCK:
            why, blockers = self._try_reserve(rec, runner, exclusive_key, frozenset())
        if why is None:
            return None
        finished = frozenset(r["id"] for r in blockers
                             if r["status"] == "running" and self._probe(r)[0])
        if not finished:
            return why
        with _START_LOCK:
            return self._try_reserve(rec, runner, exclusive_key, finished)[0]

    def _try_reserve(self, rec: dict, runner: str, exclusive_key: str | None,
                     finished: frozenset[str]) -> tuple[str | None, list[sqlite3.Row]]:
        """One guarded insert under BEGIN IMMEDIATE that does not count the
        ``finished`` rows. On refusal it also returns every row that could
        block this start."""
        now = int(time.time())
        c = _conn(self.db)
        try:
            c.execute("BEGIN IMMEDIATE")
            rows = [r for r in c.execute(
                "SELECT * FROM jobs"
                " WHERE status='running' OR (status='starting' AND started_ts >= ?)",
                (now - 120,),
            ).fetchall() if r["id"] not in finished]
            same_runner = [r for r in rows if r["runner"] == runner]
            rivals = [r for r in rows
                      if exclusive_key and _exclusive_key(r) == exclusive_key]
            why = None
            if len(same_runner) >= _MAX_CONCURRENT[runner]:
                why = f"{_MAX_CONCURRENT[runner]} {runner} jobs already running — wait for one to finish"
            elif rivals:
                why = f"already running: {rivals[0]['title']} ({rivals[0]['id']})"
            if why:
                c.rollback()
                return why, list({r["id"]: r for r in same_runner + rivals}.values())
            c.execute(
                "INSERT INTO jobs (id, kind, title, argv, mode, runner, exec_id,"
                " pid, log, status, exit_code, started_ts, finished_ts, meta,"
                " origin) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rec["id"], rec["kind"], rec["title"], json.dumps(rec["argv"]),
                 rec["mode"], rec["runner"], rec.get("exec_id"), rec.get("pid"),
                 rec["log"], "starting", None, rec["started_ts"], None,
                 json.dumps(rec.get("meta") or {}), rec.get("origin", "ui")),
            )
            c.commit()
            return None, []
        except Exception:
            try:
                c.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            c.close()

    def _activate_reservation(self, job_id: str, *, exec_id: str | None = None,
                              pid: int | None = None,
                              pid_identity: str | None = None) -> dict:
        c = _conn(self.db)
        try:
            c.execute(
                "UPDATE jobs SET status='running', exec_id=COALESCE(?, exec_id),"
                " pid=COALESCE(?, pid), pid_identity=COALESCE(?, pid_identity) WHERE id=?",
                (exec_id, pid, pid_identity, job_id),
            )
            self._prune_history(c)
            c.commit()
            return _row(c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
        finally:
            c.close()

    def _release_reservation(self, job_id: str) -> None:
        c = _conn(self.db)
        try:
            c.execute("DELETE FROM jobs WHERE id=? AND status='starting'", (job_id,))
            c.commit()
        finally:
            c.close()

    # ---- beets runner ------------------------------------------------------

    def start_beets(self, *, kind: str, title: str, argv: list[str],
                    mode: str = "run", meta: dict | None = None,
                    env: dict[str, str] | None = None,
                    exclusive: str | None = None,
                    origin: str = "ui",
                    job_id: str | None = None) -> dict:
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
        rec = {"id": jid, "kind": kind, "title": title, "argv": argv,
               "mode": mode, "runner": "beets", "exec_id": None,
               "log": str(self.beets_log_dir / f"{jid}.log"),
               "started_ts": int(time.time()), "meta": meta, "origin": origin}
        why = self._guard_and_reserve(rec, "beets", exclusive)
        if why:
            return {"ok": False, "error": why}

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
        try:
            res = self.docker.exec_run(
                self.cfg.beets_container, ["sh", "-c", script],
                user=huntarr_config.beets_exec_user_str(self.cfg), detach=True, timeout=30,
                env=env or None)
            job = self._activate_reservation(jid, exec_id=res["exec_id"])
        except DockerError as exc:
            self._release_reservation(jid)
            return {"ok": False, "error": str(exc)}
        except BaseException:
            self._release_reservation(jid)
            raise
        log.info("job started [%s] %s: %s", jid, title, shlex.join(argv))
        return {"ok": True, "job": job}

    # ---- local runner ------------------------------------------------------

    def start_local(self, *, kind: str, title: str, argv: list[str],
                    mode: str = "run", meta: dict | None = None,
                    exclusive: str | None = None,
                    origin: str = "ui") -> dict:
        if not argv:
            return {"ok": False, "error": "empty argv"}
        meta = dict(meta or {})
        if exclusive:
            meta["exclusive"] = exclusive

        job_id = self.new_id(kind)
        self.local_log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.local_log_dir / f"{job_id}.log"
        rec = {"id": job_id, "kind": kind, "title": title, "argv": argv,
               "mode": mode, "runner": "local", "pid": None,
               "log": str(log_path), "started_ts": int(time.time()),
               "meta": meta, "origin": origin}
        why = self._guard_and_reserve(rec, "local", exclusive)
        if why:
            return {"ok": False, "error": why}

        fh = None
        proc = None
        try:
            fh = open(log_path, "ab")
            fh.write((f"# huntarr job {job_id} [{kind} · {mode}] {title}\n"
                      f"# started {time.strftime('%F %T')}\n"
                      f"# argv: {shlex.join(argv)}\n").encode())
            fh.flush()
            proc = proc_registry.spawn(argv, tag=_proc_tag(job_id), stdout=fh,
                                       stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                       start_new_session=True)
            job = self._activate_reservation(job_id, pid=proc.pid,
                                             pid_identity=self._pid_identity(proc.pid))
        except OSError as exc:
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
            if proc is not None:
                proc_registry.unregister(proc)
            self._release_reservation(job_id)
            return {"ok": False, "error": f"spawn failed: {exc}"}
        except BaseException:
            if proc is not None:
                try:
                    proc.terminate()
                except OSError:
                    pass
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
                try:
                    fh.close()
                except OSError:
                    pass
            self._release_reservation(job_id)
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
                try:
                    fh.close()
                except OSError:
                    pass
            c = _conn(self.db)
            try:
                self._settle(c, job_id, self._status_for(rc), rc)
            except sqlite3.Error:
                log.exception("failed settling local job %s", job_id)
            finally:
                c.close()
            proc_registry.unregister(proc)
        threading.Thread(target=reap, daemon=True, name=f"job-{job_id}").start()
        log.info("job started [%s] %s: %s", job_id, title, shlex.join(argv))
        return {"ok": True, "job": job}

    # ---- cancel ------------------------------------------------------------

    def _recorded_process_lives(self, r: sqlite3.Row | dict) -> bool:
        """The very process recorded at spawn still runs: a bare PID may be recycled."""
        recorded = r["pid_identity"]
        return bool(r["pid"] and recorded and self._pid_identity(int(r["pid"])) == recorded)

    def cancel(self, job_id: str, force: bool = False) -> dict:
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
                os.killpg(int(pid), sig_num)
            except ProcessLookupError:
                return {"ok": False, "error": f"process group {pid} not found"}
            except PermissionError:
                try:
                    if proc is not None:
                        (proc.kill if force else proc.terminate)()
                    else:
                        os.kill(int(pid), sig_num)
                except OSError as exc:
                    return {"ok": False, "error": str(exc)}
            except OSError as exc:
                return {"ok": False, "error": str(exc)}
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
                                       user=huntarr_config.beets_exec_user_str(self.cfg),
                                       timeout=20)
        except DockerError as exc:
            return {"ok": False, "error": str(exc)}
        out = res["output"].strip()[:200]
        if res.get("exit_code") != 0 or "killed " not in out:
            return {"ok": False, "error": out or f"cancel failed (rc={res.get('exit_code')})",
                    "signal": sig, "output": out}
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
