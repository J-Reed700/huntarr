"""CI-9: workflows default to read-only tokens, the test matrix covers every supported
CPython plus Node for the frontend tests, and the version has one source of truth."""
from __future__ import annotations

import re
import subprocess
import tomllib
import unittest
from pathlib import Path

import music_scout
from tests.support.repo_files import (
    REPO_ROOT,
    read,
    top_level_block,
    workflow_jobs,
    workflow_texts,
)

_SUPPORTED_PYTHONS = ("3.11", "3.12", "3.13", "3.14")


def _steps(job_block: str) -> list[str]:
    return re.split(r"(?m)^      - ", job_block)[1:]


_SHELL_SHEBANG = re.compile(rb"#!.*\b(sh|ash|dash|bash)\b")


def _tracked_files() -> list[str]:
    """The repository's tracked files (repo-relative); skips the test outside a git checkout,
    since a filesystem walk would take in local worktrees and virtualenvs."""
    try:
        top = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--show-toplevel"], capture_output=True, text=True,
        )
    except FileNotFoundError:
        raise unittest.SkipTest("git is not installed, so the tracked files are unknown") from None
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != REPO_ROOT:
        raise unittest.SkipTest(f"{REPO_ROOT} is not a git checkout, so the tracked files are unknown")
    out = subprocess.run(["git", "-C", str(REPO_ROOT), "ls-files", "-z"], capture_output=True, check=True).stdout
    return [rel for rel in out.decode("utf-8", "surrogateescape").split("\0") if rel]


def _first_line(path: Path) -> bytes:
    """The first line of a regular file; empty for a link or a file missing from the work tree."""
    if path.is_symlink() or not path.is_file():
        return b""
    with path.open("rb") as fh:
        return fh.readline(4096)


def _test_jobs() -> list[tuple[str, str, str]]:
    return [
        (name, jid, body)
        for name, text in workflow_texts().items()
        for jid, body in workflow_jobs(text).items()
        if "unittest discover" in body
    ]


class TokenPermissionTests(unittest.TestCase):
    def test_every_workflow_defaults_to_read_only_contents(self) -> None:
        for name, text in workflow_texts().items():
            with self.subTest(workflow=name):
                perms = top_level_block(text, "permissions")
                self.assertIsNotNone(perms, f"CI-9: {name} has no top-level permissions block")
                self.assertEqual(
                    [line.strip() for line in perms.splitlines() if line.strip()],
                    ["contents: read"],
                    f"CI-9: {name} top-level token must be contents: read only",
                )

    def test_packages_write_only_on_the_image_job(self) -> None:
        for name, text in workflow_texts().items():
            for jid, body in workflow_jobs(text).items():
                if "packages: write" in body:
                    with self.subTest(workflow=name, job=jid):
                        self.assertIn("docker/build-push-action@", body, "CI-9: packages: write outside the image job")
            with self.subTest(workflow=name):
                self.assertNotIn("packages: write", top_level_block(text, "permissions") or "")


class TestMatrixTests(unittest.TestCase):
    def test_there_is_a_test_job(self) -> None:
        self.assertTrue(_test_jobs())

    def test_matrix_covers_every_supported_python(self) -> None:
        for name, jid, body in _test_jobs():
            with self.subTest(workflow=name, job=jid):
                m = re.search(r"python-version:\s*\[([^\]]*)\]", body)
                self.assertIsNotNone(m, "CI-9: python-version matrix missing")
                versions = tuple(v.strip().strip("'\"") for v in m.group(1).split(","))
                self.assertEqual(versions, _SUPPORTED_PYTHONS, "CI-9: test every supported CPython")

    def test_suite_imports_the_tests_package_first(self) -> None:
        """R3-2: with the repo root as top-level directory, discovery imports `tests` before any
        module, so its host-mount-table guard is on in every run, single-module ones included."""
        for name, jid, body in _test_jobs():
            with self.subTest(workflow=name, job=jid):
                runner = [s for s in _steps(body) if "unittest discover" in s]
                self.assertEqual(len(runner), 1)
                self.assertRegex(
                    runner[0], r"(?m)^        run: python -m unittest discover -s tests -t \. ",
                    "R3-2: run the suite as `python -m unittest discover -s tests -t .`",
                )

    def test_every_shell_script_is_shellchecked(self) -> None:
        """R4-4, R5-1: each test job has one shellcheck step, made of a name and the run line
        `shellcheck -s sh <files>` and nothing else (no if:, env:, continue-on-error or added
        options or commands), whose files are exactly the tracked files with a sh, ash, dash or
        bash shebang. Neither SHELLCHECK_OPTS nor a tracked .shellcheckrc may relax the check."""
        tracked = _tracked_files()
        scripts = sorted(rel for rel in tracked if _SHELL_SHEBANG.match(_first_line(REPO_ROOT / rel)))
        self.assertIn("docker/entrypoint.sh", scripts)
        self.assertFalse(
            [rel for rel in tracked if rel.rsplit("/", 1)[-1] == ".shellcheckrc"],
            "R5-1: a tracked .shellcheckrc would change what the CI step checks",
        )
        for name, jid, body in _test_jobs():
            with self.subTest(workflow=name, job=jid):
                self.assertNotIn("SHELLCHECK_OPTS", workflow_texts()[name], "R5-1: options must not hide in the env")
                lint = [s for s in _steps(body) if "shellcheck" in s]
                self.assertEqual(len(lint), 1, "R4-4: the test job must run shellcheck, once")
                m = re.fullmatch(r"name: [^\n]+\n        run: shellcheck -s sh ((?:\S+ )*\S+)\n*", lint[0])
                self.assertIsNotNone(m, f"R5-1: the step must be a name and `run: shellcheck -s sh <files>`:\n{lint[0]}")
                self.assertEqual(sorted(m.group(1).split(" ")), scripts, "R5-1: lint exactly the tracked shell scripts")

    def test_node_is_installed_and_required_by_the_suite(self) -> None:
        for name, jid, body in _test_jobs():
            with self.subTest(workflow=name, job=jid):
                self.assertIn("uses: actions/setup-node@", body, "CI-9: frontend tests need Node")
                runner = [s for s in _steps(body) if "unittest discover" in s]
                self.assertEqual(len(runner), 1)
                self.assertRegex(
                    runner[0],
                    r"(?m)^        env:\n(?:          .*\n)*?          MUSIC_SCOUT_REQUIRE_NODE: [\"']1[\"']",
                    "CI-9: the unittest step must set MUSIC_SCOUT_REQUIRE_NODE=1 so JS tests cannot skip",
                )


class SingleVersionSourceTests(unittest.TestCase):
    def test_pyproject_reads_the_package_version(self) -> None:
        meta = tomllib.loads(read("pyproject.toml"))
        self.assertNotIn("version", meta["project"], "CI-9: pyproject must not hard-code the version")
        self.assertIn("version", meta["project"].get("dynamic", []))
        self.assertEqual(
            meta.get("tool", {}).get("setuptools", {}).get("dynamic", {}).get("version"),
            {"attr": "music_scout.__version__"},
        )

    def test_docs_do_not_repeat_the_version(self) -> None:
        # G-7: the whole version only, so "15.0.0" or "5.0.0.1" do not count as a repeat of
        # "5.0.0"; a sentence-ending "5.0.0." still does.
        version = re.compile(rf"(?<![\d.])v?{re.escape(music_scout.__version__)}(?!\.?\d)")
        for rel in ("README.md", ".env.example"):
            with self.subTest(doc=rel):
                self.assertIsNone(version.search(read(rel)), f"CI-9: {rel} duplicates music_scout.__version__")


if __name__ == "__main__":
    unittest.main()
