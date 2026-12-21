"""A manual add's owned gate weighs the track count the user gave.

``POST /api/add`` takes a track count and saves it on the want, but asked the
owned-oracle without it, unlike every other request that knows a count (a
Spotify pick, a pasted Spotify link). An eight-track standard edition on disk
then refused a fourteen-track deluxe the user asked for by count, as owned.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from music_scout.data.audit import RefusalTally
from music_scout.infra.db import reset_schema_cache
from music_scout.infra.throttle import Throttle
from music_scout.web import common
from music_scout.web.context import Ctx
from music_scout.web.routes import wants as wants_routes
from tests.support.configs import make_cfg


class _EightTrackLibrary:
    """Owns the album with 8 tracks, all its own edition has."""

    def already_have(self, artist, album, *, rgid=None, expected_tracks=None, min_coverage=0.8):
        expected = expected_tracks or 8
        if 8 / expected < min_coverage:
            return None
        return SimpleNamespace(item_count=8, expected=expected, album_id=1)


class ManualAddWeighsItsTrackCount(unittest.TestCase):
    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.cfg = make_cfg(state_dir=Path(tmp))
        self.addCleanup(reset_schema_cache)
        self.enterContext(mock.patch.object(common, "request_pass", return_value=True))
        self.enterContext(mock.patch("music_scout.data.library.library.get_cached_library",
                                     return_value=_EightTrackLibrary()))

    def _add(self, **body: object) -> dict:
        resp = wants_routes.add(Ctx(None, self.cfg, "POST", "/api/add", {}, body, throttle=Throttle(), refusals=RefusalTally()))
        self.assertEqual(resp.code, 200, resp.body)
        return json.loads(resp.body)

    def test_a_larger_edition_asked_for_by_count_is_added(self) -> None:
        out = self._add(artist="Band", album="Record", tracks=14)
        self.assertTrue(out["added"], "the 8-track copy on disk refused a 14-track ask as owned")

    def test_without_a_count_the_copy_on_disk_still_counts_as_owned(self) -> None:
        out = self._add(artist="Band", album="Record")
        self.assertFalse(out["added"])
        self.assertTrue(out["owned"])


if __name__ == "__main__":
    unittest.main()
