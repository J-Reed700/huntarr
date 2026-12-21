"""ACQ-6: the manual candidate picker (``POST /api/candidates``) searches
exactly like the hunter: same tiers, same strict artist filter on the
album-only tier, lossless-only for upgrade wants, and a rejected (4xx) tier
falls through to the next one.

Review D-1/D-12: text the operator types is trusted (no artist filter, so an
alias or transliteration finds the folder), and slskd's rejection of it is
reported instead of an empty list."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from music_scout.clients.slskd_client import SlskdError
from music_scout.core.config import MusicScoutConfig
from music_scout.data.audit import RefusalTally
from music_scout.data.state import MusicScoutState
from music_scout.infra.throttle import Throttle
from music_scout.web.context import Ctx
from music_scout.web.routes import wants as wants_routes


def _peer(user: str, folder: str, ext: str, tracks: int = 3) -> dict:
    return {
        "username": user,
        "hasFreeUploadSlot": True,
        "files": [
            {"filename": f"Music\\{folder}\\{i:02d} - Song.{ext}", "size": 30_000_000, "bitRate": 320}
            for i in range(1, tracks + 1)
        ],
    }


class CandidateRouteFilterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        env = {
            "MUSIC_SCOUT_STATE_DIR": self._td.name,
            "SLSKD_URL": "http://slskd.invalid:5030",
            "SLSKD_API_KEY": "k",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            self.cfg = MusicScoutConfig.from_env()
        self.slskd = mock.MagicMock()
        self.slskd.__enter__.return_value = self.slskd
        patcher = mock.patch("music_scout.clients.slskd_client.SlskdClient", return_value=self.slskd)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._td.cleanup)

    def _want(self, artist: str, album: str, source: str) -> int:
        with MusicScoutState(self.cfg.state_db) as st:
            st.wants.upsert_want(f"{source}:1", artist, album, 1992, 3, source, cfg=self.cfg)
            want_id = st.wants.want_id_by_key(f"{source}:1")
        assert want_id is not None
        return want_id

    def _post(self, body: dict) -> tuple[int, dict]:
        resp = wants_routes.candidates(Ctx(None, self.cfg, "POST", "/api/candidates", {}, body, throttle=Throttle(), refusals=RefusalTally()))
        return resp.code, json.loads(resp.body)

    def test_upgrade_want_is_offered_lossless_candidates_only(self) -> None:
        """ACQ-6: an upgrade want never offers a lossy release in the picker."""
        want_id = self._want("Portishead", "Dummy", "upgrade")
        self.slskd.search.return_value = [
            _peer("mp3peer", "Portishead - Dummy", "mp3"),
            _peer("flacpeer", "Portishead - Dummy", "flac"),
        ]
        code, body = self._post({"id": want_id})
        self.assertEqual(code, 200)
        self.assertEqual(
            [c["username"] for c in body["candidates"]],
            ["flacpeer"],
            "ACQ-6: the picker offered a lossy candidate for a lossless upgrade",
        )

    def test_album_only_tier_drops_other_artists_albums(self) -> None:
        """ACQ-6: the artist-less tier keeps the hunter's strict artist filter."""
        want_id = self._want("Red Hot Chili Peppers", "Greatest Hits", "request")
        self.slskd.search.side_effect = (
            lambda text, _t: [_peer("p", "Simply Red\\Greatest Hits", "flac")] if text == "greatest hits" else []
        )
        code, body = self._post({"id": want_id})
        self.assertEqual(code, 200)
        self.assertEqual(
            body["candidates"],
            [],
            "ACQ-6: the picker offered Simply Red for a Red Hot Chili Peppers want",
        )

    def test_custom_query_is_not_artist_filtered(self) -> None:
        """D-1: typed text is the operator's alias escape hatch ("Pink" for P!nk)."""
        want_id = self._want("P!nk", "Funhouse", "request")
        self.slskd.search.return_value = [_peer("u", "Pink - Funhouse (2008)", "flac")]
        code, body = self._post({"id": want_id, "text": "Pink Funhouse"})
        self.assertEqual(code, 200)
        self.assertEqual(
            [c["username"] for c in body["candidates"]],
            ["u"],
            "D-1: the artist filter hid the folder the operator searched for",
        )
        self.assertEqual(body["query"], "Pink Funhouse")

    def test_custom_query_keeps_the_upgrade_lossless_rule(self) -> None:
        """D-1: dropping the artist filter does not drop the lossless-only rule."""
        want_id = self._want("P!nk", "Funhouse", "upgrade")
        self.slskd.search.return_value = [
            _peer("mp3peer", "Pink - Funhouse", "mp3"),
            _peer("flacpeer", "Pink - Funhouse", "flac"),
        ]
        code, body = self._post({"id": want_id, "text": "Pink Funhouse"})
        self.assertEqual(code, 200)
        self.assertEqual([c["username"] for c in body["candidates"]], ["flacpeer"])

    def test_custom_query_rejected_by_slskd_reports_its_message(self) -> None:
        """D-12: a 4xx on the operator's text is shown, not an empty 200."""
        want_id = self._want("Portishead", "Dummy", "request")
        self.slskd.search.side_effect = SlskdError("slskd 400: query too short", status=400)
        code, body = self._post({"id": want_id, "text": "du"})
        self.assertEqual(code, 502, f"D-12: slskd's rejection was swallowed: {body}")
        self.assertIn("query too short", body["error"])

    def test_rejected_tier_falls_through_like_the_hunter(self) -> None:
        """ACQ-6: a 4xx on one tier moves on to the next tier instead of failing."""
        want_id = self._want("Portishead", "Dummy", "request")

        def search(text: str, _t: int) -> list[dict]:
            if text == "Portishead Dummy":
                raise SlskdError("slskd 400: no searchable token", status=400)
            return [_peer("p", "Portishead - Dummy", "flac")]

        self.slskd.search.side_effect = search
        code, body = self._post({"id": want_id})
        self.assertEqual(code, 200, f"ACQ-6: a rejected tier aborted the picker: {body}")
        self.assertEqual([c["username"] for c in body["candidates"]], ["p"])

    def test_rejected_tier_then_empty_answers_is_no_candidates_not_an_error(self) -> None:
        """Review D-26: once a later tier is answered, an earlier tier's 4xx
        is not the outcome: no folder found is an empty 200, not a 502."""
        want_id = self._want("Portishead", "Dummy", "request")

        def search(text: str, _t: int) -> list[dict]:
            if text == "Portishead Dummy":
                raise SlskdError("slskd 400: no searchable token", status=400)
            return []

        self.slskd.search.side_effect = search
        code, body = self._post({"id": want_id})
        self.assertEqual(code, 200, f"D-26: an answered search reported tier 1's rejection: {body}")
        self.assertEqual(body["candidates"], [])
        self.assertEqual([c.args[0] for c in self.slskd.search.call_args_list], ["Portishead Dummy", "dummy"])

    def test_transport_failure_is_a_502(self) -> None:
        """ACQ-6: an unreachable slskd is still reported as a gateway error."""
        want_id = self._want("Portishead", "Dummy", "request")
        self.slskd.search.side_effect = SlskdError("connection refused")
        code, _ = self._post({"id": want_id})
        self.assertEqual(code, 502)


if __name__ == "__main__":
    unittest.main()
