"""CI-7: the README layer list, the compose comments and the annotated .env.example describe
what the code actually does."""
from __future__ import annotations

import ast
import operator
import re
import unittest

from huntarr import LAYER_MAP
from tests.support.repo_files import REPO_ROOT, read

_ENV_READERS = {
    "_env_str", "_env_int", "_env_float", "_env_bool", "_env_int_tuple", "_env_csv",
    "env_get", "env_present",
}
_BOUNDED_READERS = {"_env_int", "_env_float", "_env_int_tuple"}
_ARITH = {ast.Mult: operator.mul, ast.Add: operator.add, ast.LShift: operator.lshift}


def _const(node: ast.expr) -> int | float:
    """Evaluate the constant arithmetic used for env bounds (e.g. ``30 * 86_400``)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _ARITH:
        return _ARITH[type(node.op)](_const(node.left), _const(node.right))
    raise ValueError(f"non-constant env bound: {ast.unparse(node)}")


def _config_env_reads() -> dict[str, tuple[int | float, int | float] | None]:
    """Every env var ``huntarr/config.py`` reads, with its accepted range when it has one."""
    tree = ast.parse((REPO_ROOT / "huntarr" / "config.py").read_text(encoding="utf-8"))
    out: dict[str, tuple[int | float, int | float] | None] = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        if node.func.id not in _ENV_READERS or not node.args:
            continue
        first = node.args[0]
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            continue
        bounds = None
        if node.func.id in _BOUNDED_READERS:
            kw = {k.arg: k.value for k in node.keywords}
            lo = node.args[2] if len(node.args) > 2 else kw.get("minimum")
            hi = node.args[3] if len(node.args) > 3 else kw.get("maximum")
            if lo is not None and hi is not None:
                bounds = (_const(lo), _const(hi))
        out[first.value] = out.get(first.value) or bounds
    return out


def _spellings(v: int | float) -> set[str]:
    if isinstance(v, float) and v.is_integer():
        return {repr(v), str(int(v))}
    return {repr(v)}


def _comment_block_above(lines: list[str], name: str) -> str | None:
    """The contiguous comment lines directly above ``NAME=`` (active or commented out)."""
    rx = re.compile(rf"^#?\s*{re.escape(name)}=")
    for i, line in enumerate(lines):
        if rx.match(line):
            j = i
            while j > 0 and lines[j - 1].startswith("#") and not re.match(r"^#\s*[A-Z][A-Z0-9_]*=", lines[j - 1]):
                j -= 1
            return "\n".join(lines[j:i])
    return None


def _readme_layers() -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for m in re.finditer(r"\*\*Layer (\d)(?:[–-](\d))? — [^(\n]*\(([^)\n]*)\)", read("README.md")):
        lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
        for name in re.findall(r"`([^`]+)`", m.group(3)):
            module = "huntarr." + name.removesuffix("/").removesuffix(".py").replace("/", ".")
            out[module] = (lo, hi)
    return out


class LayerListTests(unittest.TestCase):
    def test_readme_layers_agree_with_layer_map(self) -> None:
        listed = _readme_layers()
        self.assertGreater(len(listed), 20, "README layer list not found")
        wrong = {
            mod: (span, LAYER_MAP.get(mod))
            for mod, span in listed.items()
            if LAYER_MAP.get(mod) is None or not span[0] <= LAYER_MAP[mod] <= span[1]
        }
        self.assertEqual(wrong, {}, "CI-7: module -> (README layer span, LAYER_MAP layer)")


class ComposeTests(unittest.TestCase):
    def test_compose_does_not_claim_media_is_never_written(self) -> None:
        claims = [
            line.strip()
            for line in read("docker-compose.example.yml").splitlines()
            if re.search(r"(?i)never (writes|deletes|modifies)", line)
        ]
        self.assertEqual(
            claims,
            [],
            "CI-7: removals/undo move library files (via the beets container) and the "
            "YouTube Music fallback writes to its drop folder",
        )


class EnvExampleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.reads = _config_env_reads()
        self.lines = read(".env.example").splitlines()

    def test_every_config_env_var_is_in_env_example(self) -> None:
        self.assertGreater(len(self.reads), 50, "config env reads not found")
        missing = sorted(n for n in self.reads if _comment_block_above(self.lines, n) is None)
        self.assertEqual(missing, [], "CI-7: env vars read by huntarr/config.py but absent from .env.example")

    def test_every_bounded_env_var_documents_its_range(self) -> None:
        undocumented = {}
        for name, bounds in sorted(self.reads.items()):
            if bounds is None:
                continue
            block = _comment_block_above(self.lines, name) or ""
            ok = any(
                f"Range {lo}-{hi}" in block
                for lo in _spellings(bounds[0])
                for hi in _spellings(bounds[1])
            )
            if not ok:
                undocumented[name] = bounds
        self.assertEqual(
            undocumented,
            {},
            "CI-7: add 'Range lo-hi' to the comment directly above each of these .env.example entries",
        )


if __name__ == "__main__":
    unittest.main()
