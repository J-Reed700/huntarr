"""Unit and integration tests for the SQLite-backed FIFO job queue."""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data.removal import plan as removal_plan
from music_scout.data.state import MusicScoutState
from music_scout.infra import db
from music_scout.services.beets import cmd as beetcmd
from music_scout.services.beets import removal_saga
from music_scout.services.jobs import finalizers as job_finalizers
from music_scout.services.jobs import manager as jobs_mod
from music_scout.services.jobs import queue as job_queue
from music_scout.services.jobs.manager import Jobs
from music_scout.services.jobs.queue import ConcurrencyPolicy, JobQueue
from tests.http_harness import LiveServer
from tests.job_rows import seed_job
from tests.library_fixture import BeetsLibrary
from tests.support.configs import make_cfg


class ConcurrencyPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = ConcurrencyPolicy(max_concurrent={"beets": 3, "local": 2}, max_queued=5)

    def _row(self, jid: str, runner: str = "beets", exclusive: str | None = None, title: str = "t") -> dict:
        meta = {"exclusive": exclusive} if exclusive else {}
        return {"id": jid, "runner": runner, "title": title, "meta": json.dumps(meta)}

    def test_hol_free_fifo_advances_disjoint_keys_and_preserves_same_key_order(self) -> None:
        active = [self._row("r1", "beets", "library:mutate")]
        queued = [
            self._row("q1", "beets", "library:mutate"),
            self._row("q2", "beets", "library:mutate"),
            self._row("q3", "beets", "script:genres"),
            self._row("q4", "local", "ytmusic-grab"),
        ]
        # q1 and q2 blocked by r1; q3 (disjoint exclusive on beets) advances ahead of blocked head!
        pick1 = self.policy.select_next_eligible(queued, active)
        self.assertEqual(pick1["id"], "q3")

        # q3 now active -> q4 (local runner) also advances while q1/q2 wait on library:mutate
        active.append(pick1)
        remaining = [q for q in queued if q["id"] != "q3"]
        pick2 = self.policy.select_next_eligible(remaining, active)
        self.assertEqual(pick2["id"], "q4")

        # Once r1 finishes, q1 (lowest queue_seq) is strictly chosen before q2
        active = [pick1, pick2]
        remaining = [q for q in remaining if q["id"] != "q4"]
        pick3 = self.policy.select_next_eligible(remaining, active)
        self.assertEqual(pick3["id"], "q1")

    def test_runner_capacity_blocks_only_same_runner(self) -> None:
        active = [
            self._row("r1", "beets", "k1"),
            self._row("r2", "beets", "k2"),
            self._row("r3", "beets", "k3"),
        ]
        queued = [
            self._row("qb", "beets", "k4"),
            self._row("ql", "local", "ytmusic-grab"),
        ]
        pick = self.policy.select_next_eligible(queued, active)
        self.assertEqual(pick["id"], "ql")

    def test_has_queued_waiter_prevents_same_lane_jumping_without_hol_blocking(self) -> None:
        active = [self._row("r1", "beets", "library:mutate")]
        queued = [self._row("q1", "beets", "library:mutate")]
        self.assertTrue(self.policy.has_queued_waiter("beets", "library:mutate", active, queued))
        self.assertFalse(self.policy.has_queued_waiter("beets", "script:safe", active, queued))
        self.assertFalse(self.policy.has_queued_waiter("local", "ytmusic-grab", active, queued))


class DurableJobQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        (d / "docker.sock").write_text("")
        self.cfg = make_cfg(
            state_dir=d,
            beets_automation_dir=d / "auto",
            docker_sock=str(d / "docker.sock"),
            beets_exec_user="abc",
        )
        self.state_dir = d

    def test_env_persists_through_restart_never_leaks_and_dispatches_in_fifo(self) -> None:
        j1 = Jobs(self.cfg)
        j1.docker = mock.MagicMock(available=True)
        execs = iter(["e1", "e2", "e3"])
        inspects: dict[str, dict] = {"e1": {"running": True}, "e2": {"running": True}, "e3": {"running": True}}
        j1.docker.exec_run.side_effect = lambda *a, **k: {"exec_id": next(execs)}
        j1.docker.exec_inspect.side_effect = lambda eid: inspects[eid]

        first = j1.start_beets(
            kind="library", title="First", argv=["echo", "1"],
            exclusive=beetcmd.LIBRARY_MUTATE, env={"SECRET_B64": "topsecret"},
        )
        self.assertTrue(first["ok"])
        self.assertEqual(first["job"]["status"], "running")

        second = j1.start_beets(
            kind="library", title="Second", argv=["echo", "2"],
            exclusive=beetcmd.LIBRARY_MUTATE, env={"SECRET_B64": "queued-payload"},
        )
        third = j1.start_beets(
            kind="library", title="Third", argv=["echo", "3"],
            exclusive=beetcmd.LIBRARY_MUTATE, env={"SECRET_B64": "third-payload"},
        )
        self.assertTrue(second["ok"] and second["queued"])
        self.assertTrue(third["ok"] and third["queued"])
        self.assertEqual(second["job"]["queue_position"], 1)
        self.assertEqual(third["job"]["queue_position"], 2)
        self.assertEqual(second["job"]["duration"], 0)
        self.assertNotIn("env", second["job"])
        self.assertEqual(j1.queued_count(), 2)
        self.assertEqual(j1.list(status="finished"), [])

        # History pruning must NEVER prune queued jobs, and tail() on queued job needs no log file
        con = db.open_music_scout_db(self.cfg.state_db)
        try:
            con.executemany(
                "INSERT INTO jobs(id, kind, title, argv, mode, runner, log, status, started_ts,"
                " finished_ts, meta, finalize_state) VALUES(?, 'beet', 'old', '[]', 'run', 'beets',"
                " 'x', 'ok', ?, ?, '{}', 'done')",
                [(f"old-{i}", 100 + i, 101 + i) for i in range(jobs_mod._KEEP_ROWS + 5)],
            )
            con.commit()
        finally:
            con.close()
        j1._activate_reservation(first["job"]["id"])  # runs _prune_history
        self.assertEqual(j1.queued_count(), 2)
        tail_q = j1.tail(second["job"]["id"])
        self.assertIsNotNone(tail_q)
        self.assertEqual(tail_q["text"], "")

        # Simulate daemon restart: brand-new Jobs instance + first completes
        inspects["e1"] = {"running": False, "exit_code": 0}
        events: list[str] = []

        def fin(_j, job):
            # Finalizer of first MUST run BEFORE second starts!
            self.assertEqual(Jobs(self.cfg).get(second["job"]["id"])["status"], "queued")
            events.append(f"finalized:{job['id']}")

        j2 = Jobs(self.cfg, finalizers={"library": fin})
        j2.docker = mock.MagicMock(available=True)
        j2.docker.exec_run.side_effect = lambda *a, **k: {"exec_id": next(execs)}
        j2.docker.exec_inspect.side_effect = lambda eid: inspects[eid]

        # Wait 1 tick -> age queued_ts slightly vs started_ts to confirm started_ts resets at dispatch
        wakes: list[int] = []
        job_queue.register_wake(lambda: wakes.append(1))
        self.addCleanup(job_queue.register_wake, None)
        j2.refresh()
        self.assertEqual(events, [f"finalized:{first['job']['id']}"])
        job_queue.wake_dispatcher()
        self.assertEqual(wakes, [1])

        sec_after = j2.get(second["job"]["id"])
        self.assertEqual(sec_after["status"], "running")
        self.assertGreater(sec_after["started_ts"], 0)
        self.assertIsNone(sec_after["queue_position"])
        # Persisted env was passed on dispatch and then scrubbed from DB
        dispatched_env = j2.docker.exec_run.call_args.kwargs["env"]
        self.assertEqual(dispatched_env, {"SECRET_B64": "queued-payload"})
        con = db.open_music_scout_db(self.cfg.state_db)
        try:
            raw_env = con.execute("SELECT env FROM jobs WHERE id=?", (second["job"]["id"],)).fetchone()[0]
        finally:
            con.close()
        self.assertEqual(raw_env, "{}")

        # Third stays queued at position 1 behind second
        th_after = j2.get(third["job"]["id"])
        self.assertEqual(th_after["status"], "queued")
        self.assertEqual(th_after["queue_position"], 1)

    def test_isolated_dispatch_failure_does_not_wedge_subsequent_queued_jobs(self) -> None:
        j = Jobs(self.cfg)
        j.docker = mock.MagicMock(available=True)
        execs = iter(["e1", "e_bad", "e3"])

        def fake_exec(_c, _script, **_kw):
            eid = next(execs)
            if eid == "e_bad":
                raise jobs_mod.DockerError("transient exec fail")
            return {"exec_id": eid}

        j.docker.exec_run.side_effect = fake_exec
        j.docker.exec_inspect.return_value = {"running": True}

        r1 = j.start_beets(kind="beet", title="One", argv=["beet", "ls"], exclusive=beetcmd.LIBRARY_MUTATE)
        r2 = j.start_beets(kind="beet", title="Broken", argv=["beet", "ls"], exclusive=beetcmd.LIBRARY_MUTATE)
        r3 = j.start_beets(kind="beet", title="Third", argv=["beet", "ls"], exclusive=beetcmd.LIBRARY_MUTATE)
        self.assertTrue(r1["ok"] and r2["queued"] and r3["queued"])

        finalized: list[str] = []
        j_rec = Jobs(self.cfg, finalizers={"beet": lambda _j, job: finalized.append(job["id"])})
        j_rec.docker = j.docker
        j_rec.docker.exec_inspect.side_effect = lambda eid: (
            {"running": False, "exit_code": 0} if eid == "e1" else {"running": True}
        )
        j_rec.refresh()

        self.assertEqual(j_rec.get(r2["job"]["id"])["status"], "failed")
        self.assertEqual(j_rec.get(r3["job"]["id"])["status"], "running")
        self.assertIn(r2["job"]["id"], finalized)

    def test_queue_full_backpressure_and_queued_local_dispatch(self) -> None:
        q = JobQueue(self.cfg.state_db, policy=ConcurrencyPolicy(max_queued=2))
        now = int(time.time())
        seed_job(self.cfg.state_db, id="run1", kind="music_scout", runner="local",
                 log=str(self.state_dir / "r1.log"), meta={"exclusive": "k"})
        with mock.patch("music_scout.services.jobs.manager.Jobs._finished_from_blockers", return_value=frozenset()):
            for idx in range(1, 3):
                r = q.reserve_or_enqueue(
                    {"id": f"q{idx}", "kind": "music_scout", "title": f"q{idx}", "argv": ["x"],
                     "mode": "run", "runner": "local", "log": str(self.state_dir / f"q{idx}.log"),
                     "started_ts": now, "queued_ts": now, "meta": {"exclusive": "k"}},
                    "local", "k", allow_queue=True, live_filter=lambda _: frozenset(),
                )
                self.assertTrue(r.ok and r.queued)
            full = q.reserve_or_enqueue(
                {"id": "q3", "kind": "music_scout", "title": "q3", "argv": ["x"],
                 "mode": "run", "runner": "local", "log": str(self.state_dir / "q3.log"),
                 "started_ts": now, "queued_ts": now, "meta": {"exclusive": "k"}},
                "local", "k", allow_queue=True, live_filter=lambda _: frozenset(),
            )
            self.assertFalse(full.ok)
            self.assertIn("queue is full", full.error or "")

    def test_queued_local_jobs_drain_fifo_on_refresh(self) -> None:
        j = Jobs(self.cfg)
        j.refresh()
        r1 = j.start_local(
            kind="music_scout", title="L1",
            argv=[sys.executable, "-c", "import time; time.sleep(0.15)"],
            exclusive="ytmusic-grab",
        )
        r2 = j.start_local(
            kind="music_scout", title="L2",
            argv=[sys.executable, "-c", "print('hello_from_l2')"],
            exclusive="ytmusic-grab",
        )
        self.assertTrue(r1["ok"] and not r1["queued"])
        self.assertTrue(r2["ok"] and r2["queued"])

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            j.refresh()
            g2 = j.get(r2["job"]["id"])
            if g2 and g2["status"] == "ok":
                break
            time.sleep(0.05)
        self.assertEqual(j.get(r2["job"]["id"])["status"], "ok")
        self.assertIn("hello_from_l2", j.tail(r2["job"]["id"])["text"])


class QueuedRemovalCancellationAndRoutesTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        lib = BeetsLibrary(Path(tmp.name))
        sock = lib.root / "docker.sock"
        sock.write_bytes(b"")
        self.lib = lib
        self.cfg = lib.cfg(docker_sock=str(sock))

    def test_cancelling_queued_removal_restores_parked_wants_and_never_runs(self) -> None:
        now = int(time.time())
        with MusicScoutState(self.cfg.state_db) as st:
            st._conn.execute(
                "INSERT INTO wants (spotify_album_id, artist, album, status, created_ts, updated_ts)"
                " VALUES ('k-drake', 'Drake', 'Views', 'wanted', ?, ?)",
                (now, now),
            )
            st._conn.commit()
        aid = self.lib.add_album("Drake", "Views")
        self.lib.add_item(aid, "Drake", "Views", "One")

        # Seed a live blocking beets job holding library:mutate
        seed_job(
            self.cfg.state_db, id="blocker", kind="beet", title="live",
            argv=["beet", "modify"], runner="beets", exec_id="exec-live",
            log=str(self.lib.root / "b.log"), meta={"exclusive": beetcmd.LIBRARY_MUTATE},
        )
        plan = removal_plan.build(self.cfg, ["Drake"], [], [])
        jobs = Jobs(self.cfg, finalizers=job_finalizers.REGISTRY)
        jobs.docker = mock.MagicMock(available=True)
        jobs.docker.exec_inspect.return_value = {"running": True}

        res = removal_saga.start_removal(
            self.cfg, jobs, plan, block=True, reason="test", requested_by="admin"
        )
        self.assertTrue(res["ok"])
        qid = res["job"]["id"]
        self.assertEqual(res["job"]["status"], "queued")
        self.assertTrue(res["side"]["queued"])

        with MusicScoutState(self.cfg.state_db) as st:
            w_parked = st._conn.execute(
                "SELECT status, note FROM wants WHERE spotify_album_id='k-drake'"
            ).fetchone()
        self.assertEqual(w_parked["status"], "skipped")
        self.assertIn(qid, w_parked["note"])

        # Cancel queued removal -> restores want immediately without executing in beets
        c_res = jobs.cancel(qid)
        self.assertTrue(c_res["ok"], c_res)
        self.assertTrue(c_res["cancelled"])
        self.assertIsNone(c_res["signal"])
        self.assertEqual(jobs.get(qid)["status"], "cancelled")
        self.assertEqual(jobs.get(qid)["finalize_state"], "done")
        jobs.docker.exec_run.assert_not_called()

        with MusicScoutState(self.cfg.state_db) as st:
            w_restored = st._conn.execute(
                "SELECT status, note FROM wants WHERE spotify_album_id='k-drake'"
            ).fetchone()
            ev_kinds = [r["kind"] for r in st.events.events(10)]
        self.assertEqual((w_restored["status"], w_restored["note"]), ("wanted", ""))
        self.assertIn("removal_failed", ev_kinds)
        self.assertNotIn("removed", ev_kinds)

    def test_status_jobs_tail_and_cancel_routes_expose_queue_fields(self) -> None:
        with LiveServer() as srv:
            now = int(time.time())
            seed_job(
                srv.cfg.state_db, id="j-run", kind="music_scout", title="live",
                argv=["x"], runner="local", log=str(srv.cfg.state_dir / "jrun.log"),
                meta={"exclusive": "k"}, started_ts=now,
            )
            con = db.open_music_scout_db(srv.cfg.state_db)
            try:
                con.execute(
                    "INSERT INTO jobs (id, kind, title, argv, mode, runner, log, status,"
                    " started_ts, queued_ts, queue_seq, meta, env)"
                    " VALUES ('j-q1', 'music_scout', 'queued-1', '[\"x\"]', 'run', 'local',"
                    " ?, 'queued', 0, ?, 1, '{\"exclusive\": \"k\"}', '{\"SECRET\": \"1\"}')",
                    (str(srv.cfg.state_dir / "jq1.log"), now),
                )
                con.commit()
            finally:
                con.close()

            st_code, st_raw = srv.request("GET", "/api/status")
            self.assertEqual(st_code, 200)
            st_body = json.loads(st_raw)
            self.assertEqual(st_body["jobs_running"], 1)
            self.assertEqual(st_body["jobs_queued"], 1)
            self.assertEqual([j["id"] for j in st_body["jobs"]], ["j-run"])
            q_items = [j for j in st_body["queued_jobs"] if j["id"] == "j-q1"]
            self.assertEqual(len(q_items), 1)
            self.assertEqual((q_items[0]["status"], q_items[0]["queue_position"]), ("queued", 1))

            j_code, j_raw = srv.request("GET", "/api/jobs")
            self.assertEqual(j_code, 200)
            j_body = json.loads(j_raw)
            self.assertEqual((j_body["running"], j_body["queued"]), (1, 1))
            q_row = next(r for r in j_body["jobs"] if r["id"] == "j-q1")
            self.assertNotIn("env", q_row)
            self.assertEqual(q_row["queue_position"], 1)

            t_code, t_raw = srv.request("GET", "/api/jobs/tail?id=j-q1")
            self.assertEqual(t_code, 200)
            self.assertEqual(json.loads(t_raw)["text"], "")

            c_code, c_raw = srv.request("POST", "/api/jobs/cancel", {"id": "j-q1"})
            self.assertEqual(c_code, 200)
            c_body = json.loads(c_raw)
            self.assertTrue(c_body["ok"] and c_body["cancelled"])
            self.assertEqual(c_body["job"]["status"], "cancelled")
            self.assertEqual(c_body["job"]["finalize_state"], "done")
            con = db.open_music_scout_db(srv.cfg.state_db)
            try:
                raw_env = con.execute("SELECT env FROM jobs WHERE id='j-q1'").fetchone()[0]
            finally:
                con.close()
            self.assertEqual(raw_env, "{}")

    def test_http_cancel_queued_removal_synchronously_restores_parked_wants(self) -> None:
        with LiveServer() as srv:
            now = int(time.time())
            with MusicScoutState(srv.cfg.state_db) as st:
                st._conn.execute(
                    "INSERT INTO wants (spotify_album_id, artist, album, status, created_ts, updated_ts)"
                    " VALUES ('k-sync', 'Artist', 'Album', 'wanted', ?, ?)",
                    (now, now),
                )
                st._conn.commit()
            # Seed a live holder for library:mutate + a separate unrelated pending job
            seed_job(
                srv.cfg.state_db, id="j-live", kind="beet", title="live",
                argv=["beet", "ls"], runner="beets", exec_id="exec-live",
                log=str(srv.cfg.state_dir / "jlive.log"), meta={"exclusive": beetcmd.LIBRARY_MUTATE},
            )
            seed_job(
                srv.cfg.state_db, id="j-other-done", kind="library", title="other",
                argv=["x"], runner="beets", status="ok", exit_code=0,
                finished_ts=now, meta={"op": "remove", "side": {"drop_wants": False, "artists": ["Other"]}},
            )
            (srv.cfg.beets_automation_dir / "logs" / "jobs").mkdir(parents=True, exist_ok=True)
            cfg_obj = srv.cfg
            # Park want and enqueue queued removal via removal_saga under mocked docker inspect
            plan = {
                "targets": {"artists": ["Artist"], "album_ids": [], "item_ids": []},
                "fingerprint": "fp-1", "tracks": 5, "album_rows": 1, "too_many": False,
                "est_bytes": 100, "albums": [],
            }
            j_api = Jobs(cfg_obj)
            with mock.patch("music_scout.infra.dockerctl.DockerClient.available", new_callable=mock.PropertyMock, return_value=True), \
                 mock.patch("music_scout.infra.dockerctl.DockerClient.exec_inspect", return_value={"running": True}):
                res = removal_saga.start_removal(
                    cfg_obj, j_api, plan, block=False, reason="cancel-test", requested_by="op"
                )
            self.assertTrue(res["ok"])
            qid = res["job"]["id"]
            self.assertEqual(res["job"]["status"], "queued")

            # Cancel through HTTP POST /api/jobs/cancel (NO _Housekeeper running!)
            c_code, c_raw = srv.request("POST", "/api/jobs/cancel", {"id": qid})
            self.assertEqual(c_code, 200, c_raw)
            c_body = json.loads(c_raw)
            self.assertTrue(c_body["ok"] and c_body["cancelled"])
            self.assertEqual(c_body["job"]["status"], "cancelled")
            self.assertEqual(c_body["job"]["finalize_state"], "done")

            # Parked want restored synchronously, env cleared, and unrelated j-other-done untouched!
            with MusicScoutState(cfg_obj.state_db) as st:
                w = st._conn.execute("SELECT status, note FROM wants WHERE spotify_album_id='k-sync'").fetchone()
                other = st._conn.execute("SELECT finalize_state FROM jobs WHERE id='j-other-done'").fetchone()
            self.assertEqual((w["status"], w["note"]), ("wanted", ""))
            self.assertEqual(other["finalize_state"], "pending")


if __name__ == "__main__":
    unittest.main()
