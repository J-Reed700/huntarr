"""New-release (drop-window) wants keep hunting for the whole window."""
from __future__ import annotations

import dataclasses
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients.slskd_client import SlskdClient
from music_scout.core import config
from music_scout.data.state import MusicScoutState
from music_scout.infra.db import reset_schema_cache
from music_scout.services import hunting, reconcile


def _cfg(state_dir: Path) -> config.MusicScoutConfig:
    with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": str(state_dir)}):
        config.clear_config_cache()
        cfg = config.MusicScoutConfig.from_env()
    return dataclasses.replace(
        cfg,
        state_db=state_dir / "music_scout.db",
        search_miss_cap=3,
        backoff_seconds=(60, 120),
        drop_window_hours=48,
        ytmusic_fallback=False,
    )


class DropWindowMissesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = _cfg(Path(self._tmp.name))
        self.st = MusicScoutState(self.cfg.state_db)
        self.st.artists.follow_artist("mbid-band", "Band")
        self.st.wants.upsert_want("release:rg:rg-new", "Band", "Brand New", 2026, 10, "drop", source_ref="mbid-band", cfg=self.cfg)
        self.wid = self.st.wants.want_id_by_key("release:rg:rg-new")
        self.slskd = mock.MagicMock(spec=SlskdClient)
        self.slskd.search.return_value = []
        self.lib = mock.MagicMock()
        self.lib.lookup_owned.return_value.owned = False

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        config.clear_config_cache()
        self._tmp.cleanup()

    def _set(self, **cols: int) -> None:
        sets = ", ".join(f"{k}=?" for k in cols)
        self.st._conn.execute(f"UPDATE wants SET {sets} WHERE id=?", (*cols.values(), self.wid))
        self.st._conn.commit()

    def _hunt(self) -> None:
        hunting.hunt(self.cfg, self.st, self.slskd, None, True, 2, time.time() + 60)

    def test_empty_search_inside_window_is_not_a_miss(self) -> None:
        """ACQ-4: a drop-window want re-searched every pass must not burn its miss budget."""
        self.st.hunt_queue.open_drop_window(self.wid, 3600)
        for _ in range(self.cfg.search_miss_cap):
            self._hunt()
        self._set(drop_window_until=int(time.time()) - 1)
        reconcile.reconcile(self.cfg, self.st, self.lib, None, now=time.time())
        self.assertEqual(
            self.st.wants.get_want(self.wid).status, "wanted", "ACQ-4: misses inside the drop window spent the budget"
        )

    def test_reconcile_does_not_exhaust_inside_window(self) -> None:
        """ACQ-4: reconcile must not exhaust a want while its drop window is open."""
        self.st.hunt_queue.open_drop_window(self.wid, 3600)
        self._set(search_misses=self.cfg.search_miss_cap)
        reconcile.reconcile(self.cfg, self.st, self.lib, None, now=time.time())
        self.assertEqual(
            self.st.wants.get_want(self.wid).status, "wanted", "ACQ-4: exhausted inside the drop window"
        )

    def test_counting_resumes_after_window(self) -> None:
        """ACQ-4: once the window has closed, misses count and the cap exhausts as usual."""
        self._set(drop_window_until=int(time.time()) - 1)
        self._hunt()
        self.assertEqual(self.st.wants.get_want(self.wid).search_misses, 1, "ACQ-4: miss not counted after window")
        self._set(search_misses=self.cfg.search_miss_cap)
        reconcile.reconcile(self.cfg, self.st, self.lib, None, now=time.time())
        self.assertEqual(self.st.wants.get_want(self.wid).status, "exhausted", "ACQ-4: cap ignored after window")


    def _exhausted_after_a_window(self) -> None:
        """Exhausted, with misses from a drop window that has closed."""
        cap = self.cfg.search_miss_cap
        self.st._conn.execute(
            "UPDATE wants SET status='exhausted', search_misses=?, window_misses=?, drop_window_until=?"
            " WHERE id=?",
            (2 * cap, cap, int(time.time()) - 1, self.wid),
        )
        self.st._conn.commit()

    def _passes_to_exhaust(self) -> int:
        """Empty searches, outside any window, until reconcile exhausts the want."""
        self._set(drop_window_until=int(time.time()) - 1)
        for n in range(1, 3 * self.cfg.search_miss_cap):
            self._set(next_attempt_ts=0)
            self._hunt()
            reconcile.reconcile(self.cfg, self.st, self.lib, None, now=time.time())
            if self.st.wants.get_want(self.wid).status == "exhausted":
                return n
        return 0

    def test_a_want_hunted_afresh_counts_misses_from_zero(self) -> None:
        """ACQ-4 (R2-3): re-requesting, reopening the drop window of, or retrying an
        exhausted want forgets its old window misses with its other misses, so the cap
        exhausts it again after cap misses."""
        afresh = {
            "re-request": lambda: self.st.wants.upsert_want(
                "release:rg:rg-new", "Band", "Brand New", 2026, 10, "drop", resurrect=True, source_ref="mbid-band",
                cfg=self.cfg
            ),
            "drop window": lambda: self.st.hunt_queue.open_drop_window(self.wid, 3600),
            "Retry": lambda: self.st.want_status.retry_now(self.wid),
        }
        for name, hunt_afresh in afresh.items():
            with self.subTest(name):
                self._exhausted_after_a_window()
                hunt_afresh()
                self.assertEqual(self.st.wants.get_want(self.wid).status, "wanted")
                self.assertEqual(self._passes_to_exhaust(), self.cfg.search_miss_cap,
                                 f"R2-3: {name} kept the old window misses")


if __name__ == "__main__":
    unittest.main()
