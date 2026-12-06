"""Regression tests for huntarr branding, legacy HUNTER_* compatibility, and acyclic web imports."""
from __future__ import annotations

import ast
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from huntarr import blocklist, config, domain, http_client


class HuntarrCompatTests(unittest.TestCase):
    def test_env_get_prefers_huntarr_and_falls_back_to_legacy_hunter(self) -> None:
        with mock.patch.dict(os.environ, {"HUNTER_INTERVAL": "900"}, clear=True):
            self.assertEqual(domain.env_get("HUNTARR_INTERVAL"), "900")
            cfg = config.HuntarrConfig.from_env()
            self.assertEqual(cfg.interval, 900)

        with mock.patch.dict(
            os.environ,
            {"HUNTER_INTERVAL": "900", "HUNTARR_INTERVAL": "1200"},
            clear=True,
        ):
            self.assertEqual(domain.env_get("HUNTARR_INTERVAL"), "1200")
            cfg = config.HuntarrConfig.from_env()
            self.assertEqual(cfg.interval, 1200)

    def test_legacy_env_vars_work_in_http_client_blocklist_and_storage(self) -> None:
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch.dict(
                os.environ,
                {
                    "HUNTER_APP_NAME": "CustomApp",
                    "HUNTER_USER_AGENT_CONTACT": "ops@example.com",
                    "HUNTER_STATE_DIR": td,
                    "HUNTER_BEETS_AUTOMATION": str(Path(td) / "missing"),
                },
                clear=True,
            ),
        ):
            ua = http_client.default_user_agent(config.HuntarrConfig.from_env())
            self.assertIn("CustomApp-huntarr/", ua)
            self.assertIn("ops@example.com", ua)
            self.assertEqual(blocklist.path(config.HuntarrConfig.from_env()), Path(td) / "artist_blocklist.txt")

    def test_legacy_hunter_db_fallback_when_huntarr_db_absent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            legacy = state_dir / "hunter.db"
            legacy.write_bytes(b"")
            with mock.patch.dict(os.environ, {"HUNTARR_STATE_DIR": td}, clear=True):
                cfg = config.HuntarrConfig.from_env()
                self.assertEqual(cfg.state_db, legacy)

            modern = state_dir / "huntarr.db"
            modern.write_bytes(b"")
            with mock.patch.dict(os.environ, {"HUNTARR_STATE_DIR": td}, clear=True):
                cfg2 = config.HuntarrConfig.from_env()
                self.assertEqual(cfg2.state_db, modern)

    def test_web_routes_do_not_import_web_server(self) -> None:
        """Prevent reintroducing the web.server <-> web.routes import cycle."""
        routes_dir = Path(__file__).resolve().parent.parent / "huntarr" / "web" / "routes"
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
                if "huntarr.web.server" in imported:
                    offenders.append(py.name)
        self.assertEqual(offenders, [], f"Routes must import from huntarr.web.context, not server: {offenders}")


if __name__ == "__main__":
    unittest.main()
