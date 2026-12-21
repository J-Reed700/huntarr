"""A removal run's manifest must be writable when its result names a path
with bytes that are not UTF-8. ``_dec`` keeps such bytes as lone surrogates,
which a UTF-8 file cannot hold unescaped: the final manifest write raised
UnicodeEncodeError after the files were already moved and the beets rows
dropped, so the run ended with no result."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from music_scout.data.removal import library_remove


class ManifestUndecodablePathTest(unittest.TestCase):
    def test_manifest_with_undecodable_path_round_trips(self) -> None:
        bad = library_remove._dec(b"/music/A/Alb/01 caf\xe9.flac")
        data = {"result": {"errors": [f"item 7: cannot stat {bad}"]}}
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "manifest.json"
            library_remove._atomic_write_json(path, data)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), data)


if __name__ == "__main__":
    unittest.main()
