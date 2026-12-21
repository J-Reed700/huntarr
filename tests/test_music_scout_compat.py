"""Regression tests for music-scout branding, MUSIC_SCOUT_* env vars, and acyclic web imports."""
from __future__ import annotations

import ast
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.core import config, domain
from music_scout.data import blocklist
from music_scout.infra import http_client


class MusicScoutCompatTests(unittest.TestCase):
    def test_env_get_reads_music_scout_env_vars(self) -> None:
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_INTERVAL": "1200"}, clear=True):
            self.assertEqual(domain.env_get("MUSIC_SCOUT_INTERVAL"), "1200")
            cfg = config.MusicScoutConfig.from_env()
            self.assertEqual(cfg.interval, 1200)

        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(domain.env_get("MUSIC_SCOUT_INTERVAL"))
            cfg = config.MusicScoutConfig.from_env()
            self.assertEqual(cfg.interval, 1800)

    def test_env_vars_work_in_http_client_blocklist_and_storage(self) -> None:
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch.dict(
                os.environ,
                {
                    "MUSIC_SCOUT_APP_NAME": "CustomApp",
                    "MUSIC_SCOUT_USER_AGENT_CONTACT": "ops@example.com",
                    "MUSIC_SCOUT_STATE_DIR": td,
                    "MUSIC_SCOUT_BEETS_AUTOMATION": str(Path(td) / "missing"),
                },
                clear=True,
            ),
        ):
            ua = http_client.default_user_agent(config.MusicScoutConfig.from_env())
            self.assertIn("CustomApp-music-scout/", ua)
            self.assertIn("ops@example.com", ua)
            self.assertEqual(blocklist.path(config.MusicScoutConfig.from_env()), Path(td) / "artist_blocklist.txt")

    def test_state_db_uses_music_scout_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": td}, clear=True):
                cfg = config.MusicScoutConfig.from_env()
                self.assertEqual(cfg.state_db, state_dir / "music_scout.db")

    def test_web_routes_do_not_import_web_server(self) -> None:
        """Prevent reintroducing the web.server <-> web.routes import cycle."""
        routes_dir = Path(__file__).resolve().parent.parent / "music_scout" / "web" / "routes"
        offenders: list[str] = []
        for py in sorted(routes_dir.glob("*.py")):
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    imported = [node.module]
                elif isinstance(node, ast.Import):
                    imported = [a.name for a in node.names]
                else:
                    continue
                if "music_scout.web.server" in imported:
                    offenders.append(py.name)
        self.assertEqual(offenders, [], f"Routes must import from music_scout.web.context, not server: {offenders}")


if __name__ == "__main__":
    unittest.main()
