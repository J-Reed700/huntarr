"""Empty searches of a new release inside its drop window count as misses, so the Prowlarr
and YouTube Music fallbacks reach it, yet they never spend the miss budget that exhausts
it (ACQ-4)."""
from __future__ import annotations

import dataclasses
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients.slskd_client import SlskdClient
from music_scout.clients.ytmusic import ytdlp
from music_scout.core import config
from music_scout.data.state import MusicScoutState
from music_scout.infra.db import reset_schema_cache
from music_scout.services import hunting, reconcile


class DropWindowFallbacksTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        state_dir = Path(self._tmp.name)
        drop_dir = state_dir / "yt"
        drop_dir.mkdir()
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": str(state_dir)}):
            config.clear_config_cache()
            self.cfg = dataclasses.replace(
                config.MusicScoutConfig.from_env(),
                state_db=state_dir / "music_scout.db",
                search_miss_cap=3,
                prowlarr_after_misses=2,
                ytmusic_after_misses=6,
                ytmusic_fallback=True,
                ytmusic_drop_dir=drop_dir,
                drop_window_hours=48,
            )
        self.st = MusicScoutState(self.cfg.state_db)
        self.st.artists.follow_artist("mbid-band", "Band")
        self.st.wants.upsert_want("release:rg:rg-new", "Band", "Brand New", 2026, 10, "drop", source_ref="mbid-band", cfg=self.cfg)
        self.wid = self.st.wants.want_id_by_key("release:rg:rg-new")
        self.st.hunt_queue.open_drop_window(self.wid, self.cfg.drop_window_hours * 3600)
        self.slskd = mock.MagicMock(spec=SlskdClient)
        self.slskd.search.return_value = []
        self.prowlarr = mock.MagicMock()
        self.prowlarr.search.return_value = []
        self.lib = mock.MagicMock()
        self.lib.lookup_owned.return_value.owned = False
        self.yt_passes: list[int] = []
        self.pass_no = 0
        for p in (
            mock.patch.object(ytdlp, "ytdlp_available", return_value=True),
            mock.patch.object(hunting, "_ytmusic_fallback", side_effect=self._yt_fallback),
        ):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        config.clear_config_cache()
        self._tmp.cleanup()

    def _yt_fallback(self, *_args, **_kwargs) -> None:
        self.yt_passes.append(self.pass_no)

    def _hunt_pass(self) -> None:
        self.pass_no += 1
        self.st._conn.execute("UPDATE wants SET next_attempt_ts=0 WHERE id=?", (self.wid,))
        self.st._conn.commit()
        calls = self.prowlarr.search.call_count
        hunting.hunt(self.cfg, self.st, self.slskd, self.prowlarr, True, 2, time.time() + 60)
        if self.prowlarr.search.call_count > calls and not hasattr(self, "first_prowlarr"):
            self.first_prowlarr = self.pass_no

    def _close_window(self) -> None:
        self.st._conn.execute("UPDATE wants SET drop_window_until=? WHERE id=?", (int(time.time()) - 1, self.wid))
        self.st._conn.commit()

    def _reconcile(self) -> str:
        reconcile.reconcile(self.cfg, self.st, self.lib, None, now=time.time())
        return self.st.wants.get_want(self.wid).status

    def test_fallbacks_reach_a_want_in_its_drop_window(self) -> None:
        """ACQ-4 (R1-E1): inside the window Prowlarr is asked from pass 2 and YouTube Music
        from pass 6, as for any other want."""
        for _ in range(8):
            self._hunt_pass()
        self.assertEqual(getattr(self, "first_prowlarr", None), 2, "R1-E1: Prowlarr never reached the new release")
        self.assertEqual(self.yt_passes[:1], [6], "R1-E1: YouTube Music never reached the new release")

    def test_window_misses_never_exhaust_the_want(self) -> None:
        """ACQ-4 (R1-E1): after the window the want stays wanted until it misses the cap
        again outside it."""
        for _ in range(2 * self.cfg.search_miss_cap):
            self._hunt_pass()
            self.assertEqual(self._reconcile(), "wanted", "R1-E1: exhausted inside the drop window")
        self._close_window()
        self.assertEqual(self._reconcile(), "wanted", "R1-E1: window misses exhausted the want")
        for _ in range(self.cfg.search_miss_cap - 1):
            self._hunt_pass()
            self.assertEqual(self._reconcile(), "wanted", "R1-E1: exhausted before the cap")
        self._hunt_pass()
        self.assertEqual(self._reconcile(), "exhausted", "R1-E1: the cap no longer exhausts after the window")


    def test_window_misses_do_not_lengthen_the_backoff(self) -> None:
        """ACQ-4 (R2-5): the window's empty searches count toward neither the cap nor the
        backoff: a fresh release missed through its window is searched again within the
        first backoff (a day) of the window's last search."""
        for _ in range(8):
            self._hunt_pass()
        wait = self.st.wants.get_want(self.wid).next_attempt_ts - time.time()
        self.assertLessEqual(wait, self.cfg.backoff_seconds[0],
                             f"R2-5: next search in {wait / 86_400:.1f} days after the window")


if __name__ == "__main__":
    unittest.main()
