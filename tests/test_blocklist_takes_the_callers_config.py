"""G-12: the artist blocklist is read through the caller's config, resolved once.

Every blocklist function took ``cfg=None`` and fell back to the environment's
config, and ``snapshot()`` asked twice whether the beets automation dir is
mounted, so one read could mix the two answers."""
from __future__ import annotations

import inspect
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data import blocklist
from music_scout.data.repos.wants import WantsRepo
from tests.support.configs import make_cfg

PUBLIC = ("uses_external", "path", "snapshot", "entries", "size", "available",
          "is_blocked", "blocked_set", "add_entries", "remove_entries")


class BlocklistTakesTheCallersConfig(unittest.TestCase):
    def test_every_reader_requires_a_cfg(self) -> None:
        funcs = {f"blocklist.{n}": getattr(blocklist, n) for n in PUBLIC}
        funcs["WantsRepo.upsert_want"] = WantsRepo.upsert_want
        for name, fn in funcs.items():
            with self.subTest(name):
                param = inspect.signature(fn).parameters.get("cfg")
                self.assertIsNotNone(param, "G-12: takes no cfg")
                self.assertIs(param.default, inspect.Parameter.empty,
                              "G-12: cfg is optional, so the environment's config can stand in")

    def test_a_snapshot_resolves_the_path_once(self) -> None:
        """The automation dir unmounts mid-read: the snapshot must still be one answer's."""
        with tempfile.TemporaryDirectory() as tmp:
            auto = Path(tmp) / "auto"
            (auto / "lib").mkdir(parents=True)
            (auto / "lib" / "artist_blocklist.txt").write_text("Drake\n", encoding="utf-8")
            cfg = make_cfg(state_dir=Path(tmp) / "state", beets_automation_dir=auto)
            blocklist.invalidate()
            self.addCleanup(blocklist.invalidate)
            with mock.patch.object(Path, "is_dir", side_effect=[True, False, False]):
                snap = blocklist.snapshot(cfg)
            self.assertEqual(snap.names, ("Drake",),
                             "G-12: mounted for one check, unmounted for the next, and read neither file")


if __name__ == "__main__":
    unittest.main()
