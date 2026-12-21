"""CI-8: .dockerignore keeps nested caches and local tooling out of the build context,
while everything the image needs stays in.

Patterns are evaluated the way Docker does: cleaned, anchored at the context root, ``*``/``?``
never cross ``/``, ``[...]`` is a character class, ``**`` spans any number of directories, a
match on a parent directory excludes everything below it, and the last matching pattern
(``!`` negates) wins.
"""
from __future__ import annotations

import posixpath
import re
import unittest

from tests.support.repo_files import read


def _compile(pattern: str) -> re.Pattern[str]:
    pat = posixpath.normpath(pattern).lstrip("/")
    out: list[str] = []
    i = 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pat.startswith("**", i):
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        elif pat[i] == "[" and "]" in pat[i + 1 :]:
            end = pat.index("]", i + 1)
            out.append(pat[i : end + 1])
            i = end + 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def _rules() -> list[tuple[bool, re.Pattern[str]]]:
    rules = []
    for line in read(".dockerignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        rules.append((negate, _compile(line[1:] if negate else line)))
    return rules


def _excluded(path: str, rules: list[tuple[bool, re.Pattern[str]]]) -> bool:
    parts = path.split("/")
    candidates = ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]
    excluded = False
    for negate, rx in rules:
        if any(rx.match(c) for c in candidates):
            excluded = not negate
    return excluded


class DockerignoreTests(unittest.TestCase):
    def test_nested_caches_and_tooling_are_excluded(self) -> None:
        rules = _rules()
        for path in (
            "__pycache__/x.cpython-312.pyc",
            "music_scout/__pycache__/config.cpython-312.pyc",
            "music_scout/web/routes/__pycache__/core.cpython-312.pyc",
            "music_scout/stray.pyc",
            "tests/test_config.py",
            ".git/HEAD",
            ".venv/bin/python",
            "music_scout/.mypy_cache/3.12/x.json",
            ".ruff_cache/0.1/x",
            "music_scout/.pytest_cache/v/cache",
            "htmlcov/index.html",
            ".coverage",
            "music_scout.egg-info/PKG-INFO",
            "state/music_scout.db",
            ".env",
        ):
            with self.subTest(path=path):
                self.assertTrue(_excluded(path, rules), f"CI-8: {path} must not reach the build context")

    def test_image_inputs_stay_in_the_context(self) -> None:
        rules = _rules()
        for path in (
            "Dockerfile",
            "requirements.txt",
            "music_scout/__init__.py",
            "music_scout/data/removal/library_remove.py",
            "music_scout/web/static/app.js",
            "music_scout/web/static/views/settings.js",
            "docker/entrypoint.sh",
            "docker/music-scout-cli.sh",
        ):
            with self.subTest(path=path):
                self.assertFalse(_excluded(path, rules), f"{path} is needed by the image build")


if __name__ == "__main__":
    unittest.main()
