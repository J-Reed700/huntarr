"""Refusals cannot wipe the audit trail: anonymous failures have their own
retention cap, and requests refused for free, signed in or not, are tallied
into one summary row per user per window under what and why, never the
query (R1 A-04, A-22; A-27, A-28, A-36)."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data import audit
from music_scout.data import auth as authmod
from music_scout.data.audit import AuditLog
from music_scout.data.auth import Principal
from music_scout.infra import throttle
from music_scout.infra.db import open_music_scout_db, reset_schema_cache
from music_scout.web import router
from tests.test_web_request_gating import _http_req, _WithUsers


class AnonymousRetentionTests(unittest.TestCase):
    def test_anonymous_failures_cannot_evict_authenticated_rows(self) -> None:
        """A-04: anonymous failed rows are pruned against their own cap."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        reset_schema_cache()
        self.addCleanup(reset_schema_cache)
        admin = Principal(1, "admin1", "admin1", "admin", "cookie", "", False)
        conn = open_music_scout_db(Path(tmp.name) / "state.db")
        self.addCleanup(conn.close)
        trail = AuditLog(conn, audit.RefusalTally())
        with (
            mock.patch.object(audit, "_AUDIT_KEEP", 50),
            mock.patch.object(audit, "_AUDIT_KEEP_ANONYMOUS", 20),
        ):
            for i in range(30):
                trail.record(admin, "POST /api/apply", f"t{i}", "", "10.0.0.1", ok=True)
            for _ in range(420):
                trail.record(None, "auth.login", "admin1", "invalid credentials", "203.0.113.9", ok=False)
        kept = conn.execute("SELECT COUNT(*) FROM audit WHERE user != 'anonymous'").fetchone()[0]
        anonymous = conn.execute("SELECT COUNT(*) FROM audit WHERE user = 'anonymous'").fetchone()[0]
        self.assertEqual(kept, 30, "A-04: anonymous failures evicted authenticated audit rows")
        self.assertLessEqual(anonymous, 20 + 200)


class RefusalTallyTests(_WithUsers):
    def _rows(self, where: str, *args) -> list[sqlite3.Row]:
        with sqlite3.connect(self.cfg.state_db) as conn:
            conn.row_factory = sqlite3.Row
            return conn.execute(f"SELECT * FROM audit WHERE {where}", args).fetchall()

    def _login(self, origin: str, password: object) -> int:
        st, _h, _d = _http_req(
            self.port,
            "POST",
            "/api/auth/login",
            body={"username": "admin1", "password": password},
            headers={"Origin": origin},
        )
        return st

    def test_refusal_flood_writes_one_summary_row_per_window(self) -> None:
        """A-04: anonymous cross-origin refusals and throttled (429) sign-ins write
        no row each; each window's counts land in one summary row."""
        clock = [time.monotonic()]
        frozen = types.SimpleNamespace(time=time.time, sleep=time.sleep, monotonic=lambda: clock[0])
        evil, own = "http://evil.example", f"http://127.0.0.1:{self.port}"
        with mock.patch.object(authmod, "FAIL_DELAY", 0), mock.patch.object(audit, "time", frozen):
            self.assertEqual({self._login(evil, "x") for _ in range(40)}, {403})
            for _ in range(throttle.LOCKOUT_AFTER):
                self.assertEqual(self._login(own, "wrong-pass-0000"), 401)
            self.assertEqual({self._login(own, "wrong-pass-0000") for _ in range(20)}, {429})
            self.assertLessEqual(
                len(self._rows("ok=0")),
                throttle.LOCKOUT_AFTER,
                "A-04: refusals each wrote an audit row",
            )
            clock[0] += 301
            self._login(evil, "x")  # the next window's first refusal closes this one
        summaries = self._rows("action='audit.refusals'")
        self.assertEqual(len(summaries), 1, [dict(r) for r in summaries])
        detail = summaries[0]["detail"]
        self.assertIn("cross-origin refused=40", detail)
        self.assertIn("auth.login 429=20", detail)
        failures = self._rows("action='auth.login' AND ok=0")
        self.assertEqual(len(failures), throttle.LOCKOUT_AFTER, "A-04: sign-in failures must stay rows")

    def test_refusals_in_an_open_window_open_no_store(self) -> None:
        """A refusal is counted in memory; the store is opened only to write a
        window that has run its course, so a flood costs no database work."""
        evil = "http://evil.example"
        with mock.patch.object(audit, "open_music_scout_db", wraps=audit.open_music_scout_db) as store:
            self.assertEqual({self._login(evil, "x") for _ in range(10)}, {403})
        self.assertEqual(store.call_count, 0, "each refusal opened the state DB")

    def test_a_refused_sign_in_opens_no_audit_log(self) -> None:
        """A sign-in refused for free (400: the password is not a string) is
        only counted, so the state DB is opened for its Auth alone, never for
        an audit log beside it (e6f6411: two connections on one thread)."""
        own = f"http://127.0.0.1:{self.port}"
        with mock.patch.object(audit, "open_music_scout_db", wraps=audit.open_music_scout_db) as store:
            self.assertEqual(self._login(own, 12345), 400)
        self.assertEqual(store.call_count, 0, "a refused sign-in opened an audit log it never wrote")

    def test_server_shutdown_writes_the_window_still_open(self) -> None:
        """A-04: refusals counted in a window still open when the server stops
        get their summary row then, not lost with the process."""
        evil = "http://evil.example"
        self.assertEqual({self._login(evil, "x") for _ in range(5)}, {403})
        self.server.shutdown()
        self.server.server_close()
        summaries = self._rows("action='audit.refusals'")
        self.assertEqual(
            len(summaries), 1, "A-04: refusals of the open window were lost at shutdown"
        )
        self.assertIn("cross-origin refused=5", summaries[0]["detail"])

    def test_malformed_sign_ins_are_counted_not_written(self) -> None:
        """A-27: a sign-in refused before the throttle (400: the password is
        not a string) costs nothing to repeat, so it is counted like a 429: a
        flood of them writes no row and leaves the earlier failed sign-ins."""
        own = f"http://127.0.0.1:{self.port}"
        with (
            mock.patch.object(authmod, "FAIL_DELAY", 0),
            mock.patch.object(audit, "_AUDIT_KEEP_ANONYMOUS", 10),
        ):
            for _ in range(3):
                self.assertEqual(self._login(own, "wrong-pass-0000"), 401)
            self.assertEqual({self._login(own, 0) for _ in range(200)}, {400})
        self.assertEqual(
            [r["detail"] for r in self._rows("ok=0 AND detail != 'invalid credentials'")],
            [],
            "A-27: each malformed sign-in wrote an audit row",
        )
        self.assertEqual(
            len(self._rows("action='auth.login' AND ok=0")),
            3,
            "A-27: malformed sign-ins pushed the failed sign-ins out of the trail",
        )
        self.server.shutdown()
        self.server.server_close()
        summaries = self._rows("action='audit.refusals'")
        self.assertEqual(len(summaries), 1)
        self.assertIn("auth.login 400=200", summaries[0]["detail"])


class ShutdownSummaryTests(unittest.TestCase):
    """write_refusal_tally, as the server calls it when it stops."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "state.db"
        self.refusals = audit.RefusalTally()

    def test_nothing_counted_opens_no_store(self) -> None:
        """A-04: a stop with no refusal counted does not open the store."""
        with mock.patch.object(audit, "open_music_scout_db") as store:
            audit.write_refusal_tally(self.db_path, self.refusals)
        store.assert_not_called()

    def test_a_store_that_will_not_open_is_logged_and_survived(self) -> None:
        """A-04: the summary is best-effort like any audit row: a store that
        will not open costs a logged error naming the counts, not the stop."""
        self.refusals.count("cross-origin refused", time.monotonic())
        locked = sqlite3.OperationalError("database is locked")
        with (
            mock.patch.object(audit, "open_music_scout_db", side_effect=locked),
            self.assertLogs("music_scout.audit", "ERROR") as logs,
        ):
            audit.write_refusal_tally(self.db_path, self.refusals)
        self.assertIn("cross-origin refused=1", "\n".join(logs.output))

    def test_a_locked_store_is_waited_on_briefly(self) -> None:
        """R2 accepted risk 2: the stop waits at most 3 s for a locked store,
        inside Docker's 10 s stop grace, so the summary cannot get the
        process killed mid-shutdown."""
        self.refusals.count("cross-origin refused", time.monotonic())
        with mock.patch.object(audit, "open_music_scout_db", wraps=open_music_scout_db) as store:
            audit.write_refusal_tally(self.db_path, self.refusals)
        self.assertLessEqual(
            store.call_args.kwargs["timeout"], 3.0, "R2 risk 2: the shutdown write may outwait the stop grace"
        )

    def test_a_store_still_locked_when_the_wait_ends_is_logged_with_the_counts(self) -> None:
        """R2 risk 2: a write that gives up on a locked store costs a logged
        error naming the counts, as a store that will not open does."""
        open_music_scout_db(self.db_path).close()
        holder = sqlite3.connect(self.db_path)
        self.addCleanup(holder.close)
        holder.execute("BEGIN IMMEDIATE")
        self.addCleanup(holder.rollback)
        self.refusals.count("cross-origin refused", time.monotonic())
        with (
            mock.patch.object(audit, "_SHUTDOWN_WAIT_S", 0.1),
            self.assertLogs("music_scout.audit", "ERROR") as logs,
        ):
            audit.write_refusal_tally(self.db_path, self.refusals)
        self.assertIn(
            "cross-origin refused=1", "\n".join(logs.output), "R2 risk 2: the lost counts were not logged"
        )


class SignedInRefusalTests(_WithUsers):
    def _rows(self) -> list[tuple[str, str, str, str]]:
        """Every audit row: (user, action, target, detail)."""
        with sqlite3.connect(self.cfg.state_db) as conn:
            return conn.execute("SELECT user, action, target, detail FROM audit ORDER BY id").fetchall()

    def test_a_signed_in_users_refusals_cannot_push_the_trail_out(self) -> None:
        """A-28: a signed-in user refused by role is counted under who, what
        and why, not written a row each, so a viewer's 2,000 tries at an
        admin page leave the admin's earlier rows in the trail."""
        admin = self._login("admin1", "admin-pass-12345")
        st, _h, _d = _http_req(
            self.port,
            "POST",
            "/api/apply",
            body={"apply": True},
            headers={"Cookie": admin, **self._origin()},
        )
        self.assertEqual(st, 200)
        viewer = self._login("view1", "view-pass-12345")
        with mock.patch.object(audit, "_AUDIT_KEEP", 50):
            codes = {
                _http_req(self.port, "GET", "/api/audit", headers={"Cookie": viewer})[0]
                for _ in range(2000)
            }
        self.assertEqual(codes, {403})
        self.assertEqual(
            [action for user, action, _t, _d in self._rows() if user == "admin1"],
            ["auth.login", "POST /api/apply"],
            "A-28: a viewer's refused requests pushed the admin's rows out of the trail",
        )
        self.server.shutdown()
        self.server.server_close()
        self.assertEqual(
            [(user, detail) for user, action, _t, detail in self._rows() if action == "audit.refusals"],
            [("view1", "GET /api/audit needs admin=2000")],
        )

    def test_refusals_are_counted_by_user_action_and_reason_without_the_query(self) -> None:
        """A-22, A-28, A-36: a signed-in user's refusals, by role or by
        origin, are counted in the user's row by method and path, and
        reason; the query, which may hold a token, is recorded nowhere."""
        cookie = self._login("view1", "view-pass-12345")
        st, _h, _d = _http_req(
            self.port,
            "POST",
            "/api/apply?token=s3cret&x=1",
            body={"apply": True},
            headers={"Cookie": cookie, **self._origin()},
        )
        self.assertEqual(st, 403)
        st, _h, _d = _http_req(
            self.port,
            "POST",
            "/api/apply?token=s3cret",
            body={"apply": True},
            headers={"Cookie": cookie, "Origin": "http://evil.example"},
        )
        self.assertEqual(st, 403)
        self.server.shutdown()
        self.server.server_close()
        rows = self._rows()
        self.assertEqual(
            [row for row in rows if row[1] != "auth.login"],
            [
                (
                    "view1",
                    "audit.refusals",
                    "",
                    "POST /api/apply cross-origin refused=1, POST /api/apply needs operator=1",
                )
            ],
            "A-28: a signed-in user's refusals were not counted by user, action and reason",
        )
        self.assertNotIn("s3cret", json.dumps(rows))


class PerActorRefusalTests(_WithUsers):
    def _summaries(self) -> dict[str, str]:
        """The refusal summary rows' details, by user."""
        with sqlite3.connect(self.cfg.state_db) as conn:
            rows = conn.execute("SELECT user, detail FROM audit WHERE action='audit.refusals'").fetchall()
        by_user = dict(rows)
        self.assertEqual(len(by_user), len(rows), f"A-36: a user has two summary rows: {rows}")
        return by_user

    def test_one_users_refusals_cannot_hide_anyone_elses(self) -> None:
        """A-36: a viewer refused on every route they may not use, past any
        cap, then throttled sign-ins, locked-out UI tokens and another user's
        role refusal in the same window: each user's refusals get their own
        row, the anonymous ones the system row, so all three are there by
        name and count, and the user filter finds the viewer's."""
        viewer = self._login("view1", "view-pass-12345")
        operator = self._login("op1", "op-pass-12345")
        refused = 0
        for method, path, role in router.routes():
            if path.endswith("*") or role == "public":
                continue
            if method == "POST":
                headers = {"Cookie": viewer, "Origin": "http://evil.example"}
                self.assertEqual(_http_req(self.port, method, path, body={}, headers=headers)[0], 403)
                refused += 1
            if role != "viewer":
                headers = {"Cookie": viewer, **self._origin()}
                body = {} if method == "POST" else None
                self.assertEqual(_http_req(self.port, method, path, body=body, headers=headers)[0], 403)
                refused += 1
        self.assertGreater(refused, 100, "the viewer must go past any cap")
        with mock.patch.object(authmod, "FAIL_DELAY", 0):
            logins = [self._login_status("admin1", "wrong-pass-0000") for _ in range(throttle.LOCKOUT_AFTER + 3)]
        self.assertEqual(logins[-3:], [429] * 3)
        tokens = [
            _http_req(self.port, "GET", "/api/transfers", headers={"X-Music-Scout-Token": "wrong"})[0]
            for _ in range(throttle.LOCKOUT_AFTER + 2)
        ]
        self.assertEqual(tokens[-2:], [429] * 2)
        self.assertEqual(_http_req(self.port, "GET", "/api/users", headers={"Cookie": operator})[0], 403)
        self.server.shutdown()
        self.server.server_close()

        rows = self._summaries()
        self.assertEqual(sorted(rows), ["op1", "system", "view1"], f"A-36: one row per user refused: {rows}")
        self.assertIn("auth.login 429=3", rows["system"].split(", "), f"A-36: {rows['system']!r}")
        self.assertIn("ui-token 429=2", rows["system"].split(", "), f"A-36: {rows['system']!r}")
        self.assertEqual(rows["op1"], "GET /api/users needs admin=1", "A-36: another user's refusal was hidden")
        self.assertEqual(rows["view1"].split(", ")[0], f"other={refused - audit._MAX_USER_REASONS}")
        for user, detail in rows.items():
            entries = detail.split(", ")
            if entries[-1].startswith("…+"):
                self.assertRegex(entries.pop(), r"^…\+\d+ not shown$")
            for entry in entries:
                self.assertRegex(entry, r"^\S.*=\d+$", f"A-36: {user}'s summary was cut mid-entry: {detail!r}")
        with sqlite3.connect(self.cfg.state_db) as conn:
            conn.row_factory = sqlite3.Row
            found = AuditLog(conn, audit.RefusalTally()).rows(user="view1", action="audit.refusals")
        self.assertEqual(found["total"], 1, "A-36: the user filter does not find the viewer's refusals")

    def _login_status(self, username: str, password: str) -> int:
        body = {"username": username, "password": password}
        return _http_req(self.port, "POST", "/api/auth/login", body=body, headers=self._origin())[0]


class RefusalTallyBoundTests(unittest.TestCase):
    def test_distinct_reasons_are_bounded(self) -> None:
        """A-28, A-36: a signed-in user's refusals are keyed by path, which a
        prefix route leaves open, so the tally keeps a bounded number of
        reasons per user and counts the rest as "other"."""
        tally = audit.RefusalTally()
        viewer = Principal(3, "view1", "view1", "viewer", "cookie", "", False)
        for i in range(5000):
            tally.count(f"GET /api/art/{i} needs admin", 0.0, viewer)
        closed = tally.take_closed(float("inf"))
        self.assertIsNotNone(closed)
        [(user, role, detail)] = closed[1]
        self.assertEqual((user, role), ("view1", "viewer"))
        parts = detail.split(", ")
        self.assertEqual(parts[0], f"other={5000 - audit._MAX_USER_REASONS}", "A-28: the tally grows without bound")
        self.assertLessEqual(len(parts), audit._MAX_USER_REASONS + 2)

    def test_a_summary_drops_whole_entries_and_says_how_many(self) -> None:
        """A-36: a row's detail holds whole entries, most frequent first; those
        past its length are counted at the end, never cut mid-entry."""
        tally = audit.RefusalTally()
        viewer = Principal(3, "view1", "view1", "viewer", "cookie", "", False)
        for i in range(audit._MAX_USER_REASONS):
            for _ in range(i + 1):
                tally.count(f"GET /api/{'x' * 40}/{i:02d} needs admin", 0.0, viewer)
        [(_user, _role, detail)] = tally.take_closed(float("inf"))[1]
        self.assertLessEqual(len(detail), audit._DETAIL_MAX)
        *entries, last = detail.split(", ")
        self.assertRegex(last, r"^…\+\d+ not shown$", "A-36: dropped entries are not counted")
        self.assertEqual(
            [int(e.rsplit("=", 1)[1]) for e in entries],
            list(range(audit._MAX_USER_REASONS, audit._MAX_USER_REASONS - len(entries), -1)),
            "A-36: a summary is cut mid-entry or not most frequent first",
        )
        self.assertEqual(len(entries) + int(last[2:].split()[0]), audit._MAX_USER_REASONS)


if __name__ == "__main__":
    unittest.main()
