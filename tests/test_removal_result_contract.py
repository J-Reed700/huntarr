"""OPS-7: Music Scout reads the removal helper's RESULT through the helper's own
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
from unittest import mock

from music_scout.data.removal import (
    helper as removal_helper,
)
from music_scout.data.removal import library_remove
from music_scout.data.removal import (
    plan as removal_plan,
)
from music_scout.data.removal import (
    runs as removal_runs,
)
from music_scout.data.state import MusicScoutState
from music_scout.services.beets import removal_saga
from tests.library_fixture import BeetsLibrary, FakeJobs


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
        """OPS-7: --block was parsed and silently ignored; blocking belongs to music_scout."""
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(
                SystemExit, msg="OPS-7: helper still accepts the unused --block flag"):
            self.lib.run("--preflight", "--block")

    def test_start_removal_does_not_send_block_to_the_helper(self) -> None:
        plan = removal_plan.build(self.cfg, ["A"], [], [])
        jobs = FakeJobs(self.cfg)
        removal_saga.start_removal(self.cfg, jobs, plan, block=True, reason="", requested_by="t",
                             drop_wants=False, unfollow=False)
        self.assertNotIn("--block", jobs.started[0]["argv"], "OPS-7: music-scout passes an ignored --block")

    def test_every_key_of_a_preflight_and_a_dry_run_is_one_the_helper_names(self) -> None:
        """m7: Music Scout read the preflight's "quarantine"/"free_bytes" and a dry
        run's counts by bare strings the helper declared nowhere."""
        _, preflight = self.lib.run("--preflight")
        _, dry_run = self.lib.run("--artist=A")
        named = {v for k, v in vars(library_remove.Result).items() if k.isupper()}

        emitted = set(preflight) | set(preflight["quarantine"]) | set(dry_run)

        self.assertLessEqual(emitted, named, f"m7: keys the helper emits but never names: {emitted - named}")

    def test_every_key_of_a_runs_entries_is_one_the_helper_names(self) -> None:
        """m7: Music Scout read a run's entries (row, moved, error, art_dst, ...) by
        bare strings."""
        self.lib.run("--artist=A", "--apply")
        run = library_remove.load_run(self.lib.manifest())
        entry = getattr(library_remove, "Entry", None)
        named = {v for k, v in vars(entry).items() if k.isupper()} if entry else set()

        keys = {k for name in ("items", "albums", "extras") for e in run[name] for k in e}

        self.assertLessEqual(keys | {"items", "albums", "extras", "errors"}, named,
                             "m7: a run's entries carry keys the helper never names")

    # the top-level keys of every manifest.json on disk, in the order written
    MANIFEST_KEYS = ("id", "ts", "job_id", "requested_by", "reason", "targets", "plan", "undone_ts", "result")

    def test_a_removal_writes_its_manifest_under_the_keys_it_always_had(self) -> None:
        """B2-1: the manifest's keys are named once, in Manifest; the file
        written under those names is the one written before them."""
        self.lib.run("--artist=A", "--apply", "--job-id", "job_1")

        written = json.loads(self.lib.manifest().read_text())

        self.assertEqual(tuple(written), self.MANIFEST_KEYS)
        self.assertEqual({v for k, v in vars(library_remove.Manifest).items() if k.isupper()},
                         set(self.MANIFEST_KEYS))
        self.assertEqual(list(written["targets"]), ["artists", "album_ids", "item_ids"])
        self.assertEqual(list(written["plan"]), ["artists", "bytes"])

    def test_a_manifest_written_with_the_literal_keys_reads_the_same(self) -> None:
        """B2-1, B2-4: manifests already on disk carry these literal keys, its
        targets and plan records included: Music Scout reads one, and the helper's
        undo honours its undone_ts, by them."""
        run_id = "20260102_030405_abcd_a"
        run_dir = removal_runs.prune_root(self.cfg) / run_id
        run_dir.mkdir(parents=True)
        targets, plan = {"artists": ["A"], "album_ids": [7], "item_ids": [5]}, {"artists": ["A"], "bytes": 6000}
        (run_dir / "manifest.json").write_text(json.dumps({
            "id": run_id, "ts": 1767323045, "job_id": "job_1", "requested_by": "t", "reason": "why",
            "targets": targets, "plan": plan, "undone_ts": 1767323999,
            "result": {"ok": True, "moved": 2, "albums_removed": 1, "bytes": 6000, "errors": 0},
        }, indent=1))

        self.assertEqual(library_remove.Request.from_record(targets), library_remove.Request(["A"], [7], [5]))
        self.assertEqual(library_remove.RunPlan.from_record(plan), library_remove.RunPlan(["A"], 6000))

        summary = removal_runs.removal(self.cfg, run_id)
        _, undo = self.lib.run("--undo", str(run_dir / "manifest.json"), "--apply")

        self.assertEqual(
            {k: summary[k] for k in ("id", "ts", "job_id", "requested_by", "reason", "artists", "bytes",
                                     "undone_ts", "targets", "complete", "tracks", "albums")},
            {"id": run_id, "ts": 1767323045, "job_id": "job_1", "requested_by": "t", "reason": "why",
             "artists": ["A"], "bytes": 6000, "undone_ts": 1767323999, "targets": targets,
             "complete": True, "tracks": 2, "albums": 1})
        self.assertEqual(undo, {"ok": False, "error": "removal already undone"})

    def test_a_run_whose_manifest_is_not_shaped_as_written_lists_as_broken(self) -> None:
        """R4-n2: a manifest whose targets, plan or result was not an object
        crashed the removals listing, and the job finalizer that searches it.
        Every helper wrote targets and plan whole before any change, artists
        and ids as lists and bytes as an integer, and a result, if any, as an
        object; a run whose manifest is otherwise is listed as broken, and
        the rest of the listing stands: a null artists in targets crashed the
        finalizer once from_record read records whole."""
        album_id = self.lib.add_album("B", "Blb")
        self.lib.add_item(album_id, "B", "Blb", "01")
        _, legacy = self.lib.run("--artist=A", "--apply")
        _, kept = self.lib.run("--artist=B", "--apply", "--job-id", "library_2")
        path, kept_id = Path(legacy["manifest"]), Path(kept["run_dir"]).name
        written = json.loads(path.read_text())
        not_as_written = {
            "targets": (None, {}, {"artists": ["A"], "album_ids": []},
                        {"artists": None, "album_ids": [], "item_ids": []},
                        {"artists": ["A"], "album_ids": [], "item_ids": 5}),
            "plan": (None, {}, {"artists": ["A"]}, {"artists": None, "bytes": 5}, {"artists": ["A"], "bytes": "x"},
                     {"artists": ["A"], "bytes": None}, {"artists": ["A"], "bytes": 1.5},
                     {"artists": ["A"], "bytes": True}),
        }

        for key in ("targets", "plan", "result"):
            for value in ([], ["x"], "x", 5, *not_as_written.get(key, ())):
                with self.subTest(key=key, value=value):
                    path.write_text(json.dumps({**written, key: value}))

                    listing = {s["id"]: s for s in removal_runs.removals(self.cfg)}
                    found = removal_saga._run_for_job(self.cfg, {"id": "library_9", "started_ts": 0}, {"artists": ["A"]})

                    self.assertEqual(listing[path.parent.name], {"id": path.parent.name, "broken": True})
                    self.assertEqual(listing[kept_id]["tracks"], 1)
                    self.assertIsNone(found)

    def test_the_helper_and_the_preflight_want_the_same_room(self) -> None:
        """m8: Music Scout asked for the plan's bytes x 1.05 + 1 GB free, the helper
        for its bytes x 1.05: a removal the UI refuses could run, and the other
        way round. Both must apply one rule."""
        room = SimpleNamespace(total=10**12, used=0, free=500_000_000)
        with mock.patch.object(library_remove.shutil, "disk_usage", return_value=room):
            _, preflight = self.lib.run("--preflight")
            _, dry_run = self.lib.run("--artist=A")
            _, applied = self.lib.run("--artist=A", "--apply")
        docker = mock.MagicMock(available=True)
        docker.exec_run.return_value = {"exit_code": 0, "output": "RESULT " + json.dumps(preflight)}
        with mock.patch.object(removal_helper, "DockerClient", return_value=docker):
            ui = removal_helper.preflight(self.cfg, force=True, need_bytes=dry_run["bytes"])

        self.assertEqual(applied["ok"], ui["ok"],
                         f"m8: the helper and Music Scout disagree on room: helper {applied}, Music Scout {ui}")

    def test_a_removal_summary_names_no_blocked_artists(self) -> None:
        """m11: no run records "blocked", and undo unblocks no one, yet the
        summary carried the key, and the undo dialog promises an unblock for it."""
        self.lib.run("--artist=A", "--apply")

        summary = removal_runs.removal(self.cfg, self.lib.manifest().parent.name)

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

        removal_saga.on_library_job(FakeJobs(self.cfg), job)

        with MusicScoutState(self.cfg.state_db) as st:
            (restored,) = [r["detail"] for r in st.events.events(20) if r["kind"] == "restored"]
        self.assertNotIn("?", restored, f"OPS-7: restored event lost the helper's counts: {restored}")
        self.assertIn("2 tracks", restored)

    def test_undo_result_reaches_libops_when_a_path_is_not_utf8(self) -> None:
        """OPS-7: beets paths are bytes; an undo that reports a non-UTF-8 path
        must still print its RESULT on a strict UTF-8 stdout, and Music Scout must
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
        res = removal_helper._parse_result_json(output)
        self.assertEqual(res.get("missing"), 1, res)
        self.assertEqual(res.get("items_restored"), 2, res)

        log = self.lib.root / "undo.log"
        log.write_text(f"# job\n{output}exit=1\n", encoding="utf-8")
        job = {"id": "library_undo", "kind": "library", "title": "Undo", "status": "failed",
               "exit_code": 1, "log": str(log), "started_ts": int(time.time()),
               "meta": {"op": "undo", "removal": run_dir.name, "requested_by": "t"}}
        try:
            removal_saga.on_library_job(FakeJobs(self.cfg), job)
        except UnicodeEncodeError as exc:
            self.fail(f"OPS-7: the undo finalizer could not record the helper's RESULT: {exc}")
        with MusicScoutState(self.cfg.state_db) as st:
            failed = [r["detail"] for r in st.events.events(20) if r["kind"] == "undo_failed"]
        self.assertEqual(len(failed), 1, "OPS-7: undo_failed not recorded")


if __name__ == "__main__":
    unittest.main()
