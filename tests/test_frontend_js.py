"""Runs the zero-dependency frontend suite (``node --test tests/js/``).

Skips when ``node`` is not installed, unless ``MUSIC_SCOUT_REQUIRE_NODE=1``
(CI), in which case a missing ``node`` is a failure."""
from __future__ import annotations

import os
import shutil
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


class FrontendJsTest(unittest.TestCase):
    def test_node_suite(self) -> None:
        node = shutil.which("node")
        if node is None:
            if os.environ.get("MUSIC_SCOUT_REQUIRE_NODE") == "1":
                self.fail("MUSIC_SCOUT_REQUIRE_NODE=1 but node is not on PATH")
            self.skipTest("node is not installed")
        proc = subprocess.run(
            [node, "--test", "tests/js/"],
            cwd=REPO, capture_output=True, text=True, timeout=300, check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node --test tests/js/ failed:\n{proc.stdout[-6000:]}\n{proc.stderr[-2000:]}")


if __name__ == "__main__":
    unittest.main()
