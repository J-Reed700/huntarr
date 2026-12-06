"""An album asked for by name gets a want key that tells its editions apart (ACQ-3)."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from huntarr import config, domain
from huntarr.db import reset_schema_cache
from huntarr.state import HuntarrState
from huntarr.web import common
from huntarr.web.context import Ctx
from huntarr.web.routes import wants as wants_routes


class ManualKeysTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        with mock.patch.dict(os.environ, {"HUNTARR_STATE_DIR": self._tmp.name}):
            config.clear_config_cache()
            self.cfg = config.HuntarrConfig.from_env()
        self.st = HuntarrState(self.cfg.state_db)
        for p in (
            mock.patch.object(common, "spawn_pass"),
            mock.patch("huntarr.library.get_cached_library", return_value=None),
        ):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        config.clear_config_cache()
        self._tmp.cleanup()

    def _add(self, artist: str, album: str, year: int) -> bool:
        body = {"artist": artist, "album": album, "year": year}
        return json.loads(wants_routes.add(Ctx(mock.Mock(), self.cfg, "POST", "/api/add", {}, body)).body)["added"]

    def test_an_edition_asked_for_by_name_is_its_own_want(self) -> None:
        """ACQ-3 (R2-7): after 'Fearless' is done, asking for 'Fearless (Taylor's Version)'
        or 'Fearless (Platinum Edition)' queues that edition; neither is folded into the
        finished album and dropped."""
        self.assertTrue(self._add("Taylor Swift", "Fearless", 2008))
        self.st._conn.execute("UPDATE wants SET status='done'")
        self.st._conn.commit()
        for album, year in (("Fearless (Taylor's Version)", 2021), ("Fearless (Platinum Edition)", 2008)):
            self.assertTrue(self._add("Taylor Swift", album, year), f"R2-7: the request for {album!r} was dropped")
            self.assertEqual(self.st.want_by_key(domain.manual_key("Taylor Swift", album)).album, album)

    def test_one_album_asked_for_twice_is_one_want(self) -> None:
        """ACQ-3 (R2-7): the same title, however it is punctuated, is one key."""
        self.assertEqual(domain.manual_key("Taylor Swift", "Fearless (Taylor's Version)"),
                         domain.manual_key("taylor swift", "Fearless [Taylors Version]"))


if __name__ == "__main__":
    unittest.main()
