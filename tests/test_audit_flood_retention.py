"""Anonymous traffic cannot wipe the audit trail: anonymous failures have their
own retention cap, throttled and refused requests are tallied into one summary
row per window, and refusal rows name the request (R1 A-04, A-22)."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from huntarr import audit, auth as authmod, throttle
from huntarr.audit import AuditLog
from huntarr.auth import Principal
from huntarr.db import open_huntarr_db, reset_schema_cache
from tests.test_web_request_gating import _http_req, _WithUsers


class AnonymousRetentionTests(unittest.TestCase):
    def test_anonymous_failures_cannot_evict_authenticated_rows(self) -> None:
        """A-04: anonymous failed rows are pruned against their own cap."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        reset_schema_cache()
        self.addCleanup(reset_schema_cache)
        admin = Principal(1, "admin1", "admin1", "admin", "cookie", "", False)
        conn = open_huntarr_db(Path(tmp.name) / "state.db")
        self.addCleanup(conn.close)
        trail = AuditLog(conn)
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
        audit._refusals.clear()  # process-wide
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

    def test_server_shutdown_writes_the_window_still_open(self) -> None:
        """A-04: refusals counted in a window still open when the server stops
        get their summary row then, not lost with the process."""
        audit._refusals.clear()  # process-wide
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
        audit._refusals.clear()  # process-wide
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
        audit._refusals.clear()
        self.addCleanup(audit._refusals.clear)

    def test_nothing_counted_opens_no_store(self) -> None:
        """A-04: a stop with no refusal counted does not open the store."""
        with mock.patch.object(audit, "open_huntarr_db") as store:
            audit.write_refusal_tally(self.db_path)
        store.assert_not_called()

    def test_a_store_that_will_not_open_is_logged_and_survived(self) -> None:
        """A-04: the summary is best-effort like any audit row: a store that
        will not open costs a logged error naming the counts, not the stop."""
        audit._refusals.add("cross-origin refused", time.monotonic())
        locked = sqlite3.OperationalError("database is locked")
        with (
            mock.patch.object(audit, "open_huntarr_db", side_effect=locked),
            self.assertLogs("huntarr.audit", "ERROR") as logs,
        ):
            audit.write_refusal_tally(self.db_path)
        self.assertIn("cross-origin refused=1", "\n".join(logs.output))


class RefusalTargetTests(_WithUsers):
    def test_refusal_rows_record_the_sanitised_request_target(self) -> None:
        """A-22: a refused request's audit row names its target, tokens redacted."""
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
        with sqlite3.connect(self.cfg.state_db) as conn:
            targets = [
                r[0]
                for r in conn.execute(
                    "SELECT target FROM audit WHERE action='POST /api/apply' AND ok=0 ORDER BY id"
                )
            ]
        self.assertEqual(
            targets,
            ["/api/apply?token=***&x=1", "/api/apply?token=***"],
            "A-22: refusal rows do not name the sanitised target",
        )
        self.assertNotIn("s3cret", json.dumps(targets))


if __name__ == "__main__":
    unittest.main()
