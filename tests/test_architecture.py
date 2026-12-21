"""Strict AST architecture enforcement tests for music_scout.

Verifies across ALL ``music_scout/**/*.py`` (including lazy/function-level and relative imports):
  1. Every module is registered in ``music_scout.LAYER_MAP``.
  2. Zero upward layer imports (``tgt_layer > src_layer``).
  3. Zero circular imports (full directed-graph cycle detection).
  4. Zero ``web/routes/*`` imports of ``music_scout.web.server``.
  5. Zero sideways ``scheduler.py`` imports of ``music_scout.web.common``.
  6. Zero raw beets SQL (``FROM items`` / ``FROM albums``) outside the beets
     backend modules (``data.library.libquery.*`` excluding ``facade``,
     ``data.library.backends.beets*``) and standalone
     ``data/removal/library_remove.py``.
  7. Zero direct imports of concrete ``BeetsLibrary`` or concrete backend modules
     from Layer 4/5 modules (orchestrators/CLI/web must use the data-layer facades).
"""
from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

import music_scout

PKG_ROOT = Path(music_scout.__file__).resolve().parent

_RAW_BEETS_SQL_RE = re.compile(r"\bFROM\s+(?:items|albums)\b", re.IGNORECASE)
_BEETS_SQL_ALLOWED_PREFIXES = (
    "music_scout.data.library.backends.beets",
    "music_scout.data.removal.library_remove",
)
_PACKAGE_ROOTS = frozenset({
    "music_scout",
    "music_scout.core",
    "music_scout.infra",
    "music_scout.data",
    "music_scout.data.repos",
    "music_scout.data.library",
    "music_scout.data.library.backends",
    "music_scout.data.library.backends.navidrome",
    "music_scout.data.library.libquery",
    "music_scout.data.removal",
    "music_scout.clients",
    "music_scout.clients.ytmusic",
    "music_scout.services",
    "music_scout.services.jobs",
    "music_scout.services.beets",
    "music_scout.web",
    "music_scout.web.routes",
})


def _is_beets_libquery_impl(mod: str) -> bool:
    return (
        mod.startswith("music_scout.data.library.libquery.")
        and mod != "music_scout.data.library.libquery.facade"
    )


def _discover_modules() -> dict[str, Path]:
    mods: dict[str, Path] = {}
    for py in sorted(PKG_ROOT.rglob("*.py")):
        if "__pycache__" in py.parts:
            continue
        rel = py.relative_to(PKG_ROOT).with_suffix("")
        parts = list(rel.parts)
        if parts == ["__init__"]:
            mod = "music_scout"
        elif parts[-1] == "__init__":
            mod = "music_scout." + ".".join(parts[:-1])
        else:
            mod = "music_scout." + ".".join(parts)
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
                elif name.startswith("music_scout."):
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

            if not (base == "music_scout" or base.startswith("music_scout.")):
                continue

            matched_sub = False
            for alias in node.names:
                if alias.name == "*":
                    continue
                cand = f"{base}.{alias.name}"
                if cand in known_modules:
                    targets.add(cand)
                    matched_sub = True
            # Don't add a namespace/package root when importing a submodule from it,
            # e.g. `from music_scout.core import domain` records `music_scout.core.domain`.
            package_root = matched_sub and base in _PACKAGE_ROOTS
            if base in known_modules and (not matched_sub or base != "music_scout") and not package_root:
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
        unregistered = sorted(self.known - set(music_scout.LAYER_MAP))
        stale = sorted(set(music_scout.LAYER_MAP) - self.known)
        self.assertEqual(unregistered, [], f"Unregistered modules: {unregistered}")
        self.assertEqual(stale, [], f"Stale LAYER_MAP entries: {stale}")

    def test_no_upward_layer_imports(self) -> None:
        violations: list[str] = []
        for src, deps in sorted(self.graph.items()):
            src_layer = music_scout.LAYER_MAP[src]
            for tgt in sorted(deps):
                tgt_layer = music_scout.LAYER_MAP[tgt]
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
            if mod.startswith("music_scout.web.routes.") and "music_scout.web.server" in deps
        ]
        self.assertEqual(bad, [], f"Route modules importing web.server: {bad}")

    def test_scheduler_does_not_import_web_common(self) -> None:
        self.assertNotIn("music_scout.web.common", self.graph.get("music_scout.scheduler", set()))

    def test_no_raw_beets_sql_outside_library_layer(self) -> None:
        leaks: list[str] = []
        for mod, path in sorted(self.modules.items()):
            if _is_beets_libquery_impl(mod) or any(
                mod == p or mod.startswith(p) for p in _BEETS_SQL_ALLOWED_PREFIXES
            ):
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
            if music_scout.LAYER_MAP[mod] < 4:
                continue
            deps = self.graph.get(mod, set())
            for tgt in sorted(deps):
                if (
                    tgt.startswith("music_scout.data.library.backends.beets")
                    or tgt.startswith("music_scout.data.library.backends.navidrome")
                    or _is_beets_libquery_impl(tgt)
                ):
                    violations.append(f"{mod} -> {tgt}")
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "music_scout.data.library.library":
                    for alias in node.names:
                        if alias.name == "BeetsLibrary":
                            violations.append(f"{mod}:{node.lineno} imports BeetsLibrary directly")
        self.assertEqual(
            violations,
            [],
            "Layer 4/5 modules coupled directly to concrete beets data backend:\n  "
            + "\n  ".join(violations),
        )

    def test_no_raw_sql_outside_persistence_layer(self) -> None:
        sql_exec_allowed_prefixes = (
            "music_scout.infra.db",
            "music_scout.data.repos.",
            "music_scout.data.library.backends.",
            "music_scout.data.removal.library_remove",
        )
        # Non-persistence modules that catch sqlite3.Error / OperationalError only;
        # zero SQL execution or connection creation is permitted outside persistence.
        sqlite_catch_only = frozenset({
            "music_scout.data.audit",
            "music_scout.data.auth",
            "music_scout.services.backup_service",
            "music_scout.services.count_backfill",
            "music_scout.services.cover_art",
            "music_scout.services.discover_service",
            "music_scout.services.jobs.queue",
            "music_scout.services.jobs.runners",
            "music_scout.services.jobs.manager",
            "music_scout.data.library.library",
            "music_scout.services.pipeline",
            "music_scout.services.reconcile",
            "music_scout.services.recovery",
            "music_scout.data.removal.plan",
            "music_scout.scheduler",
            "music_scout.services.system_status",
        })
        exec_violations: list[str] = []
        sqlite_import_violations: list[str] = []

        def _is_persistence(mod: str) -> bool:
            return _is_beets_libquery_impl(mod) or any(
                mod == p or mod.startswith(p) for p in sql_exec_allowed_prefixes
            )

        def _runtime_sqlite_lines(tree: ast.AST) -> list[int]:
            lines: list[int] = []
            for parent in ast.walk(tree):
                if isinstance(parent, ast.If) and (
                    (isinstance(parent.test, ast.Name) and parent.test.id == "TYPE_CHECKING")
                    or (
                        isinstance(parent.test, ast.Attribute)
                        and parent.test.attr == "TYPE_CHECKING"
                    )
                ):
                    continue
                for child in ast.iter_child_nodes(parent):
                    if (isinstance(child, ast.Import) and any(
                        a.name == "sqlite3" for a in child.names
                    )) or (isinstance(child, ast.ImportFrom) and (child.module or "") == "sqlite3"):
                        lines.append(child.lineno)
            return lines

        for mod, path in sorted(self.modules.items()):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            if not _is_persistence(mod):
                for node in ast.walk(tree):
                    if isinstance(node, ast.Attribute) and node.attr in (
                        "execute",
                        "executemany",
                        "executescript",
                    ):
                        exec_violations.append(f"{mod}:{node.lineno} calls .{node.attr}()")
                if mod not in sqlite_catch_only:
                    for ln in _runtime_sqlite_lines(tree):
                        sqlite_import_violations.append(f"{mod}:{ln} imports sqlite3")

        self.assertEqual(
            exec_violations,
            [],
            "SQL execute/executemany/executescript outside persistence layer:\n  "
            + "\n  ".join(exec_violations),
        )
        self.assertEqual(
            sqlite_import_violations,
            [],
            "Unexpected runtime sqlite3 imports outside persistence/catch allowlist:\n  "
            + "\n  ".join(sqlite_import_violations),
        )

    def test_web_routes_are_thin_adapters(self) -> None:
        forbidden_names = frozenset(
            {"libquery", "db", "dockerctl", "mutagen", "sqlite3", "BeetsLibrary"}
        )
        forbidden_modules = frozenset({
            "music_scout.data.library.libquery",
            "music_scout.infra.db",
            "music_scout.infra.dockerctl",
        })
        violations: list[str] = []
        for mod, path in sorted(self.modules.items()):
            if not mod.startswith("music_scout.web.routes."):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if (
                            top in forbidden_names
                            or alias.name in forbidden_modules
                            or alias.name.startswith("music_scout.data.library.libquery.")
                        ):
                            violations.append(f"{mod}:{node.lineno} imports {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    target = node.module or ""
                    if (
                        target in forbidden_names
                        or target in forbidden_modules
                        or target.startswith("music_scout.data.library.libquery.")
                    ):
                        violations.append(f"{mod}:{node.lineno} imports from {target}")
                    for alias in node.names:
                        if alias.name in forbidden_names:
                            violations.append(
                                f"{mod}:{node.lineno} imports {alias.name} from {target}"
                            )
                elif (
                    isinstance(node, ast.Attribute)
                    and node.attr in ("scandir", "walk")
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "os"
                ):
                    violations.append(f"{mod}:{node.lineno} calls os.{node.attr}")
        self.assertEqual(
            violations,
            [],
            "Thin-adapter violations in web/routes/*:\n  " + "\n  ".join(violations),
        )

    def test_no_private_cache_or_conn_breaches(self) -> None:
        conn_owners = frozenset({
            "music_scout.data.audit",
            "music_scout.infra.db",
            "music_scout.infra.dockerctl",
            "music_scout.data.removal.library_remove",
            "music_scout.data.repos.audit",
            "music_scout.data.state",
        })
        violations: list[str] = []
        for mod, path in sorted(self.modules.items()):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Attribute):
                    continue
                if node.attr in ("_d", "_evict_locked") and mod != "music_scout.infra.ttl_cache":
                    violations.append(f"{mod}:{node.lineno} accesses .{node.attr}")
                elif (
                    node.attr == "_conn"
                    and mod not in conn_owners
                    and not mod.startswith("music_scout.data.repos.")
                ):
                    violations.append(f"{mod}:{node.lineno} accesses ._conn")
        self.assertEqual(
            violations,
            [],
            "Private cache/connection encapsulation breaches:\n  " + "\n  ".join(violations),
        )

    def test_no_unregistered_background_threads(self) -> None:
        allowed_thread_mods = frozenset({
            "music_scout.services.count_backfill",
            "music_scout.services.downloads",
            "music_scout.services.jobs.runners",
            "music_scout.services.playlist_sync",
            "music_scout.scheduler",
            "music_scout.services.spsync",
            "music_scout.infra.ttl_cache",
            "music_scout.web.server",
        })
        violations: list[str] = []
        for mod, path in sorted(self.modules.items()):
            if mod in allowed_thread_mods:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = node.func
                    is_thread = (isinstance(fn, ast.Name) and fn.id == "Thread") or (
                        isinstance(fn, ast.Attribute) and fn.attr == "Thread"
                    )
                    if is_thread:
                        violations.append(f"{mod}:{node.lineno} spawns Thread()")
        self.assertEqual(
            violations,
            [],
            "Unregistered background Thread() instantiations:\n  " + "\n  ".join(violations),
        )

    def test_function_and_module_complexity_budgets(self) -> None:
        func_budgets = (
            ("music_scout.services.reconcile", "reconcile", 70),
            ("music_scout.services.hunting", "hunt", 70),
            ("music_scout.services.pipeline", "run_pass", 90),
        )
        mod_budgets = (
            ("music_scout.data.library.backends.navidrome", 200),
            ("music_scout.web.routes.core", 200),
        )
        violations: list[str] = []
        for mod, func_name, max_loc in func_budgets:
            path = self.modules[mod]
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            matches = [
                n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == func_name
            ]
            self.assertEqual(len(matches), 1, f"{mod}.{func_name} missing")
            loc = (matches[0].end_lineno or 0) - matches[0].lineno + 1
            if loc > max_loc:
                violations.append(f"{mod}.{func_name}: {loc} LOC > {max_loc}")
        for mod, max_lines in mod_budgets:
            lines = len(self.modules[mod].read_text(encoding="utf-8").splitlines())
            if lines > max_lines:
                violations.append(f"{mod}: {lines} lines > {max_lines}")
        self.assertEqual(
            violations,
            [],
            "Complexity budget violations:\n  " + "\n  ".join(violations),
        )


if __name__ == "__main__":
    unittest.main()
