"""An upgrade want is satisfied only by a lossless copy: the hunter, the fallbacks, the
YouTube Music routes, the manual pick and grab, and the API read one rule,
``Want.lossless_only``, and judge a Soulseek folder by one test, ``lossless_folder``."""
from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients import prowlarr
from music_scout.clients.slskd_client import SlskdClient
from music_scout.clients.ytmusic import search as ytmusic_search
from music_scout.clients.ytmusic import ytdlp
from music_scout.core import config
from music_scout.data.audit import RefusalTally
from music_scout.data.state import MusicScoutState
from music_scout.infra.db import reset_schema_cache
from music_scout.infra.throttle import Throttle
from music_scout.services import hunting
from music_scout.web import common
from music_scout.web.context import Ctx, answer
from music_scout.web.routes import automation as automation_routes
from music_scout.web.routes import wants as wants_routes
from music_scout.web.routes import ytmusic as ytmusic_routes


class LosslessOnlyTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        state_dir = Path(self._tmp.name)
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": str(state_dir)}):
            config.clear_config_cache()
            self.cfg = dataclasses.replace(
                config.MusicScoutConfig.from_env(),
                state_db=state_dir / "music_scout.db",
                min_bitrate=192,
                ytmusic_fallback=False,
            )
        self.st = MusicScoutState(self.cfg.state_db)
        self.slskd = mock.MagicMock(spec=SlskdClient)
        lossy = [
            {"filename": f"Band/Record/{n:02}.mp3", "size": 9_000_000, "bitRate": 320}
            for n in range(1, 11)
        ]
        self.slskd.search.return_value = [{"username": "p1", "hasFreeUploadSlot": True, "files": lossy}]

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        config.clear_config_cache()
        self._tmp.cleanup()

    def _hunt(self) -> None:
        hunting.hunt(self.cfg, self.st, self.slskd, None, True, 2, time.time() + 60)

    def _wants(self) -> tuple[int, int]:
        """An upgrade want, and an ordinary want of another album by the same artist."""
        self.st.wants.upsert_want("upgrade:beets:9", "Band", "Record", 2000, 10, "upgrade", cfg=self.cfg)
        self.st.wants.upsert_want("sp-other", "Band", "Other", 2000, 10, "saved_albums", cfg=self.cfg)
        return self.st.wants.want_id_by_key("upgrade:beets:9"), self.st.wants.want_id_by_key("sp-other")

    def _with_youtube_music(self) -> None:
        drop = Path(self._tmp.name) / "yt"
        drop.mkdir()
        self.cfg = dataclasses.replace(self.cfg, ytmusic_fallback=True, ytmusic_drop_dir=drop, ytmusic_after_misses=1)
        avail = mock.patch.object(ytdlp, "ytdlp_available", return_value=True)
        avail.start()
        self.addCleanup(avail.stop)

    def test_hunter_never_grabs_a_lossy_copy_for_an_upgrade(self) -> None:
        """R2-3: a 320 kbps copy an ordinary want takes is refused for an upgrade want."""
        self.st.wants.upsert_want("upgrade:beets:9", "Band", "Record", 2000, 10, "upgrade", cfg=self.cfg)
        self._hunt()
        self.slskd.enqueue.assert_not_called()
        self.assertEqual(self.st.wants.want_by_key("upgrade:beets:9").status, "wanted",
                         "R2-3: an upgrade want grabbed a lossy copy")
        self.st.wants.upsert_want("sp-record", "Band", "Record", 2000, 10, "saved_albums", cfg=self.cfg)
        self._hunt()
        self.assertEqual(self.slskd.enqueue.call_count, 1, "the lossy copy is not a viable candidate at all")
        self.assertEqual(self.st.wants.want_by_key("sp-record").status, "grabbed")

    def _api(self, handler, method: str, query: dict, body: dict) -> dict:
        with (
            mock.patch.object(common, "request_pass"),
            mock.patch("music_scout.data.library.library.get_cached_library", return_value=None),
        ):
            return json.loads(handler(Ctx(mock.Mock(), self.cfg, method, "/", query, body, throttle=Throttle(), refusals=RefusalTally())).body)

    def test_api_reports_the_lossless_rule_after_clear_and_retry(self) -> None:
        """R2-lossless: /api/wants and /api/want say which wants only a lossless copy
        satisfies, by the rule the server enforces: an upgrade want cleared with its
        program and retried is still lossless-only, and an ordinary want is not."""
        upgrade, _ = self._wants()
        self._api(automation_routes.program, "POST", {}, {"program": "upgrade", "action": "clear"})
        self._api(wants_routes.retry, "POST", {}, {"id": upgrade})
        self.assertEqual(self.st.wants.get_want(upgrade).status, "wanted")
        rows = self._api(wants_routes.wants, "GET", {}, {})["wants"]
        listed = {w["spotify_album_id"]: w.get("lossless_only") for w in rows}
        self.assertEqual(listed, {"upgrade:beets:9": True, "sp-other": False}, "R2-lossless: /api/wants")
        one = self._api(wants_routes.want, "GET", {"id": [str(upgrade)]}, {})
        self.assertIs(one["want"].get("lossless_only"), True, "R2-lossless: /api/want")

    def test_prowlarr_never_grabs_a_lossy_release_for_an_upgrade(self) -> None:
        """R2-lossless: the Prowlarr fallback passes over a lossy release for an upgrade
        want, and takes the same kind of release for an ordinary one."""
        upgrade, other = self._wants()
        client = mock.MagicMock()
        for wid, album, outcome in ((upgrade, "Record", None), (other, "Other", "grabbed")):
            client.search.return_value = [
                prowlarr.Release(f"Band - {album} (2000) [MP3 320]", "g", 1, "idx", "usenet", 100 << 20, None, False, 1.0)
            ]
            got = hunting._prowlarr_fallback(self.cfg, client, self.st, self.st.wants.get_want(wid), True, set())
            self.assertEqual(got, outcome, f"R2-lossless: Prowlarr for {album}")
        self.assertEqual(client.grab.call_count, 1)

    def test_hunt_never_asks_youtube_music_for_an_upgrade(self) -> None:
        """R2-lossless: the hunt's YouTube Music fallback is never searched for an upgrade
        want; an ordinary want with no Soulseek copy reaches it."""
        self._with_youtube_music()
        self.slskd.search.return_value = []
        self._wants()
        with mock.patch.object(ytmusic_search, "search_albums", return_value=[]) as search:
            self._hunt()
        self.assertEqual({c.args[1:3] for c in search.call_args_list}, {("Band", "Other")}, "R2-lossless")

    def test_yt_grab_never_takes_an_upgrade(self) -> None:
        """R2-lossless: yt-grab skips an upgrade want, and searches for an ordinary one."""
        self._with_youtube_music()
        upgrade, other = self._wants()
        with mock.patch.object(ytmusic_search, "search_albums", return_value=[]) as search:
            hunting.ytmusic_grab_wants(self.cfg, [upgrade, other])
        self.assertEqual({c.args[1:3] for c in search.call_args_list}, {("Band", "Other")}, "R2-lossless")

    @staticmethod
    def _folder(ext: str) -> list[dict]:
        return [{"filename": f"Band/Record/{n:02}{ext}", "size": 30_000_000, "bitRate": 320} for n in range(1, 11)]

    def _with_slskd_routes(self) -> None:
        """slskd as the routes reach it: p1 offers the lossy copy, p2 a lossless one."""
        self.cfg = dataclasses.replace(self.cfg, slskd_url="http://slskd.test", slskd_api_key="k")
        self.slskd.search.return_value.append({"username": "p2", "hasFreeUploadSlot": True, "files": self._folder(".flac")})
        client = mock.patch("music_scout.clients.slskd_client.SlskdClient")
        client.start().return_value.__enter__.return_value = self.slskd
        self.addCleanup(client.stop)

    def test_candidates_for_an_upgrade_are_lossless(self) -> None:
        """E-n1: /api/candidates lists only lossless copies for an upgrade want, the ones
        the hunter would take; for an ordinary want it lists the lossy copy too."""
        self._with_slskd_routes()
        upgrade, other = self._wants()
        for wid, peers in ((upgrade, {"p2"}), (other, {"p1", "p2"})):
            with self.subTest(want=wid):
                listed = self._api(wants_routes.candidates, "POST", {}, {"id": wid})["candidates"]
                self.assertEqual({c["username"] for c in listed}, peers, "E-n1: a lossy copy offered for an upgrade")

    def test_grab_refuses_a_lossy_copy_for_an_upgrade(self) -> None:
        """E-n1, R4-2: /api/grab sends nothing for an upgrade want offered a lossy folder,
        one with a lossy track, or files with no audio at all, and leaves the want wanted;
        it sends a lossless folder for it, its art, cue sheet and rip log alongside, and a
        lossy folder for an ordinary want."""
        self._with_slskd_routes()
        upgrade, other = self._wants()

        def grab(wid: int, user: str, files: list[dict]) -> int:
            body = {"id": wid, "username": user, "dir": "Band/Record", "files": files}
            return answer(wants_routes.grab, Ctx(mock.Mock(), self.cfg, "POST", "/", {}, body, throttle=Throttle(), refusals=RefusalTally())).code

        mixed = self._folder(".flac")[:9] + self._folder(".mp3")[9:]
        extras = [{"filename": f"Band/Record/{name}", "size": 100_000} for name in ("cover.jpg", "Record.cue", "Record.log")]
        for name, files in (("lossy", self._folder(".mp3")), ("one lossy track", mixed), ("no audio", extras[:2])):
            with self.subTest(name):
                self.assertEqual(grab(upgrade, "p1", files), 400, "E-n1/R4-2: an upgrade grabbed a copy that is not lossless")
                self.slskd.enqueue.assert_not_called()
                self.assertEqual(self.st.wants.get_want(upgrade).status, "wanted")
        self.assertEqual(grab(upgrade, "p2", self._folder(".flac") + extras), 200,
                         "R4-2: an upgrade refused a lossless folder for its art, cue sheet or log")
        self.assertEqual(grab(other, "p1", self._folder(".mp3")), 200)
        self.assertEqual([c.args[0] for c in self.slskd.enqueue.call_args_list], ["p2", "p1"])

    def test_youtube_music_routes_refuse_an_upgrade(self) -> None:
        """R2-lossless: the YouTube Music search and grab routes refuse an upgrade want,
        and serve an ordinary one."""
        self._with_youtube_music()
        upgrade, other = self._wants()

        def code(handler, body: dict) -> int:
            return handler(Ctx(mock.Mock(), self.cfg, "POST", "/", {}, body, throttle=Throttle(), refusals=RefusalTally())).code

        with mock.patch.object(ytmusic_search, "search_albums", return_value=[]), mock.patch.object(common, "jobs") as jobs:
            jobs.return_value.start_local.return_value = {"ok": True}
            for handler in (ytmusic_routes.ytmusic_search, ytmusic_routes.ytmusic_grab):
                with self.subTest(handler.__name__):
                    self.assertEqual(code(handler, {"id": upgrade}), 400, "R2-lossless: an upgrade served")
                    self.assertEqual(code(handler, {"id": other}), 200)


if __name__ == "__main__":
    unittest.main()
