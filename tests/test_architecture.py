"""Strict AST architecture enforcement tests for huntarr.

Verifies across ALL ``huntarr/**/*.py`` (including lazy/function-level and relative imports):
  1. Every module is registered in ``huntarr.LAYER_MAP``.
  2. Zero upward layer imports (``tgt_layer > src_layer``).
  3. Zero circular imports (full directed-graph cycle detection).
  4. Zero ``web/routes/*`` imports of ``huntarr.web.server``.
  5. Zero sideways ``scheduler.py`` imports of ``huntarr.web.common``.
  6. Zero raw beets SQL (``FROM items`` / ``FROM albums``) outside the beets
     backend modules (``libquery_*``, ``library_backends.beets*``) and
     standalone ``helpers/library_remove.py``.
  7. Zero direct imports of concrete ``BeetsLibrary`` or ``library_backends.beets*``
     from Layer 4/5 modules (orchestrators/CLI/web must use the data-layer facades).
"""
from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

import huntarr

PKG_ROOT = Path(huntarr.__file__).resolve().parent

_RAW_BEETS_SQL_RE = re.compile(r"\bFROM\s+(?:items|albums)\b", re.IGNORECASE)
_BEETS_SQL_ALLOWED_PREFIXES = (
    "huntarr.libquery_",
    "huntarr.library_backends.beets",
    "huntarr.helpers.library_remove",
)


def _discover_modules() -> dict[str, Path]:
    mods: dict[str, Path] = {}
    for py in sorted(PKG_ROOT.rglob("*.py")):
        if "__pycache__" in py.parts:
            continue
        rel = py.relative_to(PKG_ROOT).with_suffix("")
        parts = list(rel.parts)
        if parts == ["__init__"]:
            mod = "huntarr"
        elif parts[-1] == "__init__":
            mod = "huntarr." + ".".join(parts[:-1])
        else:
            mod = "huntarr." + ".".join(parts)
        mods[mod] = py
    return mods


def _resolve_import_targets(
    src_mod: str,
    src_path: Path,
    known_modules: set[str],
) -> set[str]:
    """Parse ALL imports (top-level + function/method/conditional) via AST."""
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    is_pkg = src_path.name == "__init__.py"
    pkg_parts = src_mod.split(".") if is_pkg else src_mod.split(".")[:-1]

    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                if name in known_modules:
                    targets.add(name)
                elif name.startswith("huntarr."):
                    # Walk up to deepest known module
                    parts = name.split(".")
                    while parts:
                        cand = ".".join(parts)
                        if cand in known_modules:
                            targets.add(cand)
                            break
                        parts.pop()
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                up = node.level - 1
                base_parts = pkg_parts[: len(pkg_parts) - up] if up else list(pkg_parts)
                if node.module:
                    base_parts.extend(node.module.split("."))
                base = ".".join(base_parts)
            else:
                base = node.module or ""

            if not (base == "huntarr" or base.startswith("huntarr.")):
                continue

            matched_sub = False
            for alias in node.names:
                if alias.name == "*":
                    continue
                cand = f"{base}.{alias.name}"
                if cand in known_modules:
                    targets.add(cand)
                    matched_sub = True
            # Don't add package root 'huntarr' when importing e.g. `from huntarr import domain`
            package_root = matched_sub and base in (
                "huntarr",
                "huntarr.web",
                "huntarr.repos",
                "huntarr.web.routes",
                "huntarr.library_backends",
            )
            if base in known_modules and (not matched_sub or base != "huntarr") and not package_root:
                targets.add(base)

    targets.discard(src_mod)
    return targets


class ArchitectureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.modules = _discover_modules()
        cls.known = set(cls.modules)
        cls.graph: dict[str, set[str]] = {
            mod: _resolve_import_targets(mod, path, cls.known)
            for mod, path in cls.modules.items()
        }

    def test_all_modules_registered_in_layer_map(self) -> None:
        unregistered = sorted(self.known - set(huntarr.LAYER_MAP))
        stale = sorted(set(huntarr.LAYER_MAP) - self.known)
        self.assertEqual(unregistered, [], f"Unregistered modules: {unregistered}")
        self.assertEqual(stale, [], f"Stale LAYER_MAP entries: {stale}")

    def test_no_upward_layer_imports(self) -> None:
        violations: list[str] = []
        for src, deps in sorted(self.graph.items()):
            src_layer = huntarr.LAYER_MAP[src]
            for tgt in sorted(deps):
                tgt_layer = huntarr.LAYER_MAP[tgt]
                if tgt_layer > src_layer:
                    violations.append(
                        f"{src} (L{src_layer}) -> {tgt} (L{tgt_layer})"
                    )
        self.assertEqual(
            violations,
            [],
            "Upward layer import violations detected:\n  " + "\n  ".join(violations),
        )

    def test_no_circular_imports(self) -> None:
        # Standard 3-color DFS over the full module graph
        WHITE, GRAY, BLACK = 0, 1, 2
        color = {m: WHITE for m in self.graph}
        stack: list[str] = []
        cycles: list[list[str]] = []

        def dfs(u: str) -> None:
            color[u] = GRAY
            stack.append(u)
            for v in sorted(self.graph.get(u, ())):
                if color[v] == GRAY:
                    idx = stack.index(v)
                    cycles.append([*stack[idx:], v])
                elif color[v] == WHITE:
                    dfs(v)
            stack.pop()
            color[u] = BLACK

        for mod in sorted(self.graph):
            if color[mod] == WHITE:
                dfs(mod)

        self.assertEqual(
            cycles,
            [],
            "Circular imports detected:\n  "
            + "\n  ".join(" -> ".join(c) for c in cycles),
        )

    def test_web_routes_never_import_web_server(self) -> None:
        bad = [
            mod
            for mod, deps in sorted(self.graph.items())
            if mod.startswith("huntarr.web.routes.") and "huntarr.web.server" in deps
        ]
        self.assertEqual(bad, [], f"Route modules importing web.server: {bad}")

    def test_scheduler_does_not_import_web_common(self) -> None:
        self.assertNotIn("huntarr.web.common", self.graph.get("huntarr.scheduler", set()))

    def test_no_raw_beets_sql_outside_library_layer(self) -> None:
        leaks: list[str] = []
        for mod, path in sorted(self.modules.items()):
            if any(mod == p or mod.startswith(p) for p in _BEETS_SQL_ALLOWED_PREFIXES):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and _RAW_BEETS_SQL_RE.search(node.value)
                ):
                    leaks.append(f"{mod}:{node.lineno}: {node.value.strip()[:90]!r}")
        self.assertEqual(
            leaks,
            [],
            "Raw beets SQL leaked outside beets backend modules:\n  "
            + "\n  ".join(leaks),
        )

    def test_upper_layers_do_not_couple_directly_to_beets_data_backend(self) -> None:
        violations: list[str] = []
        for mod, path in sorted(self.modules.items()):
            if huntarr.LAYER_MAP[mod] < 4:
                continue
            deps = self.graph.get(mod, set())
            for tgt in sorted(deps):
                if (
                    tgt.startswith("huntarr.library_backends.beets")
                    or tgt.startswith("huntarr.library_backends.navidrome")
                    or tgt.startswith("huntarr.libquery_")
                ):
                    violations.append(f"{mod} -> {tgt}")
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "huntarr.library":
                    for alias in node.names:
                        if alias.name == "BeetsLibrary":
                            violations.append(f"{mod}:{node.lineno} imports BeetsLibrary directly")
        self.assertEqual(
            violations,
            [],
            "Layer 4/5 modules coupled directly to concrete beets data backend:\n  "
            + "\n  ".join(violations),
        )


if __name__ == "__main__":
    unittest.main()
