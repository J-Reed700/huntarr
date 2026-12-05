"""OPS-7: libops reads the removal helper's RESULT through the helper's own
keys, and the helper takes no flag it ignores."""
from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from huntarr import libops
from huntarr.helpers import library_remove
from huntarr.state import HuntarrState
from library_fixture import BeetsLibrary, FakeJobs


class RemovalResultContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))
        album_id = self.lib.add_album("A", "Alb")
        for t in ("01", "02"):
            self.lib.add_item(album_id, "A", "Alb", t)
        self.cfg = self.lib.cfg()

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_helper_rejects_the_block_flag(self) -> None:
        """OPS-7: --block was parsed and silently ignored; blocking belongs to libops."""
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(
                SystemExit, msg="OPS-7: helper still accepts the unused --block flag"):
            self.lib.run("--preflight", "--block")

    def test_start_removal_does_not_send_block_to_the_helper(self) -> None:
        plan = libops.removal_plan(self.cfg, ["A"], [], [])
        jobs = FakeJobs(self.cfg)
        libops.start_removal(self.cfg, jobs, plan, block=True, reason="", requested_by="t",
                             drop_wants=False, unfollow=False)
        self.assertNotIn("--block", jobs.started[0]["argv"], "OPS-7: libops passes an ignored --block")

    def test_a_removal_summary_names_no_blocked_artists(self) -> None:
        """m11: no run records "blocked", and undo unblocks no one, yet the
        summary carried the key, and the undo dialog promises an unblock for it."""
        self.lib.run("--artist=A", "--apply")

        summary = libops.removal(self.cfg, self.lib.manifest().parent.name)

        self.assertNotIn("blocked", summary, "m11: the removal summary still carries a dead 'blocked' list")

    def test_restored_event_reports_the_helpers_counts(self) -> None:
        """OPS-7: _finish_undo read "rows"/"unblocked", keys the helper never emits."""
        self.lib.run("--artist=A", "--apply")
        run_id = self.lib.manifest().parent.name
        _, res = self.lib.undo()
        self.assertTrue(res["ok"], res)
        log = self.lib.root / "undo.log"
        log.write_text(f"# job\nRESULT {json.dumps(res)}\nexit=0\n")
        job = {"id": "library_undo", "kind": "library", "title": "Undo", "status": "ok",
               "exit_code": 0, "log": str(log), "started_ts": int(time.time()),
               "meta": {"op": "undo", "removal": run_id, "requested_by": "t"}}

        libops.on_library_job(SimpleNamespace(cfg=self.cfg), job)

        with HuntarrState(self.cfg.state_db) as st:
            (restored,) = [r["detail"] for r in st.events(20) if r["kind"] == "restored"]
        self.assertNotIn("?", restored, f"OPS-7: restored event lost the helper's counts: {restored}")
        self.assertIn("2 tracks", restored)

    def test_undo_result_reaches_libops_when_a_path_is_not_utf8(self) -> None:
        """OPS-7: beets paths are bytes; an undo that reports a non-UTF-8 path
        must still print its RESULT on a strict UTF-8 stdout, and libops must
        be able to record it."""
        self.lib.run("--artist=A", "--apply")
        run_dir = self.lib.manifest().parent
        raw = str(self.lib.music).encode() + b"/ghost/caf\xe9.flac"
        with open(run_dir / library_remove.JOURNAL_NAME, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "op": "item", "item_id": 99, "src": os.fsdecode(raw),
                "dst": str(run_dir / "files" / "ghost") + os.fsdecode(b"/caf\xe9.flac"),
                "row": {"id": 99, "path": {"__b64__": base64.b64encode(raw).decode()}},
                "attrs": [],
            }) + "\n")
        stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")

        try:
            with contextlib.redirect_stdout(stdout):
                library_remove.main(["--db", str(self.lib.db), "--undo", str(self.lib.manifest()), "--apply"])
        except UnicodeEncodeError as exc:
            self.fail(f"OPS-7: undo crashed before printing its RESULT: {exc}")

        stdout.flush()
        output = stdout.buffer.getvalue().decode()
        res = libops._parse_result_json(output)
        self.assertEqual(res.get("missing"), 1, res)
        self.assertEqual(res.get("items_restored"), 2, res)

        log = self.lib.root / "undo.log"
        log.write_text(f"# job\n{output}exit=1\n", encoding="utf-8")
        job = {"id": "library_undo", "kind": "library", "title": "Undo", "status": "failed",
               "exit_code": 1, "log": str(log), "started_ts": int(time.time()),
               "meta": {"op": "undo", "removal": run_dir.name, "requested_by": "t"}}
        try:
            libops.on_library_job(SimpleNamespace(cfg=self.cfg), job)
        except UnicodeEncodeError as exc:
            self.fail(f"OPS-7: the undo finalizer could not record the helper's RESULT: {exc}")
        with HuntarrState(self.cfg.state_db) as st:
            failed = [r["detail"] for r in st.events(20) if r["kind"] == "undo_failed"]
        self.assertEqual(len(failed), 1, "OPS-7: undo_failed not recorded")


if __name__ == "__main__":
    unittest.main()
