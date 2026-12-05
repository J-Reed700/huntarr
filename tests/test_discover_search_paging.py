"""UI-5: Discover search pages by MusicBrainz's own counts, not by the size of
the (filtered, deduplicated) page. HTTP is mocked at ``mb.mb_get``."""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from huntarr import mb
from huntarr.web import common
from huntarr.web.context import Ctx
from huntarr.web.routes import discover


def _artists(n: int, start: int = 0) -> list[dict]:
    return [{"id": f"a{i}", "name": f"Air {i}", "type": "Group"} for i in range(start, start + n)]


def _rg(i: int, ptype: str = "Album") -> dict:
    return {"id": f"rg{i}", "title": f"T{i}", "primary-type": ptype,
            "artist-credit": [{"name": "Air"}], "first-release-date": "1998"}


class DiscoverSearchPagingTest(unittest.TestCase):
    def setUp(self) -> None:
        owned = patch.object(common, "annotate_owned", side_effect=lambda _cfg, rows: rows)
        owned.start()
        self.addCleanup(owned.stop)

    def _search(self, kind: str, offset: int = 0) -> dict:
        query = {"kind": [kind], "q": ["air"], "offset": [str(offset)]}
        resp = discover.search(Ctx(None, None, "GET", "/api/search", query, {}))
        self.assertEqual(resp.code, 200, resp.body)
        return json.loads(resp.body)

    def test_short_artist_page_still_has_more(self) -> None:
        """UI-5: an 8-row artist page out of 50 must offer the next page at offset 8."""
        with patch.object(mb, "mb_get", return_value={"count": 50, "artists": _artists(8)}):
            out = self._search("artist")
        self.assertEqual(len(out["results"]), 8)
        self.assertIs(out.get("has_more"), True, "UI-5: 50 MusicBrainz artists but the page reported no more")
        self.assertEqual(out.get("next_offset"), 8, "UI-5: the next artist page must start after the rows MB returned")

    def test_last_artist_page(self) -> None:
        """UI-5: the page that reaches MB's count reports no more."""
        with patch.object(mb, "mb_get", return_value={"count": 10, "artists": _artists(2, 8)}) as get:
            out = self._search("artist", offset=8)
        self.assertEqual(get.call_args.args[1]["offset"], 8)
        self.assertIs(out.get("has_more"), False, "UI-5: the final artist page must not offer more")
        self.assertEqual(out.get("next_offset"), 10)

    def test_filtered_album_page_still_has_more(self) -> None:
        """UI-5: dropping non-album release groups must not end paging early."""
        rgs = [_rg(i) for i in range(5)] + [_rg(i, "Broadcast") for i in range(5, 20)]
        with patch.object(mb, "mb_get", return_value={"count": 300, "release-groups": rgs}):
            out = self._search("album")
        self.assertEqual(len(out["results"]), 5)
        self.assertIs(out.get("has_more"), True, "UI-5: a filtered album page hid the remaining 280 results")
        self.assertEqual(out.get("next_offset"), 20, "UI-5: paging must advance by the raw MB page, not the filtered one")

    def test_deduplicated_song_page_still_has_more(self) -> None:
        """UI-5: recordings collapsed onto one release group must not end paging early."""
        rel = {"status": "Official", "date": "1998", "release-group": _rg(1)}
        recs = [{"title": f"Song {i}", "artist-credit": [{"name": "Air"}], "releases": [rel]} for i in range(20)]
        with patch.object(mb, "mb_get", return_value={"count": 120, "recordings": recs}):
            out = self._search("song")
        self.assertEqual(len(out["results"]), 1)
        self.assertIs(out.get("has_more"), True, "UI-5: a deduplicated song page hid the remaining results")
        self.assertEqual(out.get("next_offset"), 20)

    def test_empty_page_never_claims_more(self) -> None:
        """UI-5: an empty page ends paging even if MB's count says otherwise."""
        with patch.object(mb, "mb_get", return_value={"count": 50, "artists": []}):
            out = self._search("artist", offset=50)
        self.assertIs(out.get("has_more"), False, "UI-5: an empty page must not loop on Load more")
        self.assertEqual(out.get("next_offset"), 50)

    def test_missing_count_falls_back_to_a_full_page(self) -> None:
        """UI-5: without MB's count, a full raw page means there may be more."""
        with patch.object(mb, "mb_get", return_value={"release-groups": [_rg(i) for i in range(20)]}):
            out = self._search("album")
        self.assertIs(out.get("has_more"), True, "UI-5: a full page without a count must offer more")
        self.assertEqual(out.get("next_offset"), 20)


if __name__ == "__main__":
    unittest.main()
