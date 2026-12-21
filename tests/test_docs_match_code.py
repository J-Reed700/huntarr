"""CI-7: the README layer list, the compose comments and the annotated .env.example describe
what the code actually does."""
from __future__ import annotations

import contextlib
import inspect
import os
import re
import tempfile
import unittest
from unittest import mock

from music_scout import LAYER_MAP
from music_scout.core import config, envparse
from tests.support.repo_files import read

# Every config env read goes through one of these; the bounded ones take minimum/maximum.
_ENV_READERS = ("env_str", "env_int", "env_float", "env_bool", "env_int_tuple", "env_csv")

Bounds = tuple[int | float, int | float]


def _recorded_env_reads() -> dict[str, Bounds | None]:
    """Every env var ``MusicScoutConfig.from_env()`` reads, with the range it accepts, as recorded
    while it builds a config from an empty environment (G-8: bounds computed at runtime, such
    as those taken from ``UI_TUNABLE``, are seen exactly as the code applies them)."""
    reads: dict[str, Bounds | None] = {}

    def recording(real):
        sig = inspect.signature(real)

        def reader(*args, **kwargs):
            call = sig.bind(*args, **kwargs)
            call.apply_defaults()
            a = call.arguments
            bounds = (a["minimum"], a["maximum"]) if "minimum" in a else None
            reads[a["name"]] = reads.get(a["name"]) or bounds
            return real(*args, **kwargs)

        return reader

    with tempfile.TemporaryDirectory() as state_dir, contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": state_dir}, clear=True))
        for name in _ENV_READERS:
            stack.enter_context(mock.patch.object(envparse, name, recording(getattr(envparse, name))))
        config.clear_config_cache()
        config.MusicScoutConfig.from_env()
    config.clear_config_cache()
    return reads


def _spellings(v: int | float) -> set[str]:
    if isinstance(v, float) and v.is_integer():
        return {repr(v), str(int(v))}
    return {repr(v)}


def _documents_range(text: str, bounds: Bounds, pattern: str) -> bool:
    return any(
        re.search(pattern.format(lo=re.escape(lo), hi=re.escape(hi)), text)
        for lo in _spellings(bounds[0])
        for hi in _spellings(bounds[1])
    )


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


def _readme_ranges() -> dict[str, str]:
    """README env-table rows that state a range: variable -> the row's description."""
    out: dict[str, str] = {}
    for m in re.finditer(r"^\| `([A-Z][A-Z0-9_]*)` \|[^|\n]*\|([^\n]*)\|$", read("README.md"), re.M):
        if re.search(r"`[\d.]+`–`[\d.]+`", m.group(2)):
            out[m.group(1)] = m.group(2)
    return out


def _readme_layers() -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for m in re.finditer(r"\*\*Layer (\d)(?:[–-](\d))? — [^(\n]*\(([^)\n]*)\)", read("README.md")):
        lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
        for name in re.findall(r"`([^`]+)`", m.group(3)):
            module = "music_scout." + name.removesuffix("/").removesuffix(".py").replace("/", ".")
            out[module] = (lo, hi)
    return out


def _covering_entry(module: str, listed: dict[str, tuple[int, int]]) -> str | None:
    """The README entry naming *module*, or the deepest listed package that contains it."""
    hits = [e for e in listed if module == e or module.startswith(e + ".")]
    return max(hits, key=len) if hits else None


class LayerListTests(unittest.TestCase):
    def test_readme_layers_agree_with_layer_map(self) -> None:
        listed = _readme_layers()
        self.assertGreater(len(listed), 20, "README layer list not found")
        self.assertEqual(
            sorted(set(listed) - set(LAYER_MAP)), [], "CI-7: README lists modules LAYER_MAP does not"
        )
        wrong = {}
        for mod, layer in LAYER_MAP.items():
            if mod == "music_scout":  # the package root, home of LAYER_MAP itself
                continue
            entry = _covering_entry(mod, listed)
            if entry is None or not listed[entry][0] <= layer <= listed[entry][1]:
                wrong[mod] = (entry and listed[entry], layer)
        self.assertEqual(
            wrong, {}, "N-10: LAYER_MAP module -> (README layer span covering it, LAYER_MAP layer)"
        )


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


class EnvDocsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.reads = _recorded_env_reads()
        cls.lines = read(".env.example").splitlines()

    def test_every_config_env_var_is_in_env_example(self) -> None:
        self.assertGreater(len(self.reads), 50, "config env reads not recorded")
        missing = sorted(n for n in self.reads if _comment_block_above(self.lines, n) is None)
        self.assertEqual(missing, [], "CI-7: env vars read by music_scout/core/config.py but absent from .env.example")

    def test_every_bounded_env_var_documents_its_range(self) -> None:
        undocumented = {
            name: bounds
            for name, bounds in sorted(self.reads.items())
            if bounds is not None
            and not _documents_range(_comment_block_above(self.lines, name) or "", bounds, "Range {lo}-{hi}")
        }
        self.assertEqual(
            undocumented,
            {},
            "CI-7: add 'Range lo-hi' to the comment directly above each of these .env.example entries",
        )

    def test_readme_ranges_match_the_code(self) -> None:
        stated = _readme_ranges()
        self.assertTrue(stated, "README range rows not found")
        wrong = {
            name: self.reads.get(name)
            for name, row in stated.items()
            if self.reads.get(name) is None or not _documents_range(row, self.reads[name], "`{lo}`–`{hi}`")
        }
        self.assertEqual(wrong, {}, "G-8: README variable -> the range the code accepts")


if __name__ == "__main__":
    unittest.main()
