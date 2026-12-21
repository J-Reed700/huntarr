"""D-11: MusicBrainz and ListenBrainz lookups run on the caller's config.

A lookup without a config fell back to ``MusicScoutConfig.from_env()``, so a web
route's lookup used the environment's state dir (its rate-limit slot) and
User-Agent instead of the server's own config."""
from __future__ import annotations

import ast
import inspect
import json
import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType
from unittest import mock

import music_scout
from music_scout.clients import listenbrainz, mb
from music_scout.core.config import MusicScoutConfig
from music_scout.data.audit import RefusalTally
from music_scout.infra.http_client import HttpSession
from music_scout.infra.throttle import Throttle
from music_scout.web import common
from music_scout.web.context import Ctx
from music_scout.web.routes import discover
from tests.support.configs import make_cfg

PACKAGE = Path(music_scout.__file__).parent
MB_LOOKUPS = {"mb_get", "rg_track_count", "search", "search_page", "artist_release_groups"}
LB_LOOKUPS = {"release_group_listens_checked", "canon_scores_checked", "canon_scores"}
_MODULES = {"mb": MB_LOOKUPS, "lb": LB_LOOKUPS, "listenbrainz": LB_LOOKUPS}
_OWN = {"clients/mb.py": MB_LOOKUPS, "clients/listenbrainz.py": LB_LOOKUPS}


def _lookup_name(call: ast.Call, own: set[str]) -> str | None:
    """The lookup *call* makes, as ``mb.search(...)`` or, inside the client, ``search(...)``."""
    f = call.func
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.attr in _MODULES.get(f.value.id, ()):
        return f"{f.value.id}.{f.attr}"
    if isinstance(f, ast.Name) and f.id in own:
        return f.id
    return None


class _Resp:
    status_code = 200
    headers = MappingProxyType({})
    text = ""

    def json(self) -> dict:
        return {"count": 1, "artists": [{"id": "a1", "name": "Air"}]}


class LookupsTakeTheCallersConfig(unittest.TestCase):
    def test_every_lookup_requires_a_cfg(self) -> None:
        for module, names in ((mb, MB_LOOKUPS), (listenbrainz, LB_LOOKUPS)):
            for name in sorted(names):
                with self.subTest(f"{module.__name__}.{name}"):
                    param = inspect.signature(getattr(module, name)).parameters.get("cfg")
                    self.assertIsNotNone(param, "D-11: the lookup takes no cfg")
                    self.assertIs(param.default, inspect.Parameter.empty,
                                  "D-11: cfg is optional, so a caller can leave it out")

    def test_production_callers_pass_cfg(self) -> None:
        missing = []
        for path in sorted(PACKAGE.rglob("*.py")):
            own = _OWN.get(path.relative_to(PACKAGE).as_posix(), set())
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not isinstance(node, ast.Call):
                    continue
                name = _lookup_name(node, own)
                if name and not any(k.arg == "cfg" for k in node.keywords):
                    missing.append(f"{path.relative_to(PACKAGE.parent)}:{node.lineno} {name}")
        self.assertEqual(missing, [], "D-11: these lookups fall back to the environment's config")

    def test_a_route_lookup_never_reads_the_environment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(state_dir=Path(tmp))
            query = {"kind": ["artist"], "q": ["d11 route lookup"]}
            with mock.patch.object(MusicScoutConfig, "from_env",
                                   side_effect=AssertionError("D-11: read the environment's config")), \
                 mock.patch.object(HttpSession, "get", return_value=_Resp()), \
                 mock.patch.object(common, "annotate_owned", side_effect=lambda _cfg, rows: rows):
                resp = discover.search(Ctx(None, cfg, "GET", "/api/search", query, {}, throttle=Throttle(), refusals=RefusalTally()))
            self.assertEqual(resp.code, 200, resp.body)
            self.assertEqual([r["id"] for r in json.loads(resp.body)["results"]], ["a1"])
            self.assertTrue((Path(tmp) / "mb_rate.slot").exists(),
                            "D-11: the lookup did not use the server's MusicBrainz budget")


if __name__ == "__main__":
    unittest.main()
