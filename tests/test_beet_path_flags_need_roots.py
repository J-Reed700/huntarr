"""A beets path option (extractart -o, embedart -f) is confined to the roots
the caller passes, from the config. Without them it is refused: the old
built-in roots (/music, /merged, /quarantine) were a second, unconfigured
answer to where beets may write."""
from __future__ import annotations

import unittest

from music_scout.services.beets import cmd as beetcmd


class BeetPathFlagsNeedRootsTest(unittest.TestCase):
    def test_path_option_without_roots_is_refused(self) -> None:
        with self.assertRaises(beetcmd.PolicyError):
            beetcmd.build("extractart", query="id:1", options={"-o": "/music/a/cover.jpg"}, apply=True)
        with self.assertRaises(beetcmd.PolicyError):
            beetcmd.build_raw("extractart -o /music/a/cover.jpg id:1", apply=True)

    def test_path_option_under_a_passed_root_is_built(self) -> None:
        argv = beetcmd.build(
            "extractart", query="id:1", options={"-o": "/data/music/a/cover.jpg"},
            apply=True, allowed_roots=("/data/music",),
        )
        self.assertIn("/data/music/a/cover.jpg", argv)

    def test_a_command_without_path_options_needs_no_roots(self) -> None:
        self.assertIn("lastgenre", beetcmd.build("lastgenre", query="id:1", options={"-a": True}, apply=True))

    def test_routes_take_roots_from_one_place(self) -> None:
        cfg = type("Cfg", (), {"effective_beets_music_root": "/m", "effective_beets_quarantine_root": "/q"})()
        self.assertEqual(beetcmd.allowed_roots(cfg), ("/m", "/q"))


if __name__ == "__main__":
    unittest.main()
