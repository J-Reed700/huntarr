"""CI-9: workflows default to read-only tokens, the test matrix covers every supported
CPython plus Node for the frontend tests, and the version has one source of truth."""
from __future__ import annotations

import re
import tomllib
import unittest

import huntarr
from tests.support.repo_files import REPO_ROOT, read, top_level_block, workflow_jobs, workflow_texts

_SUPPORTED_PYTHONS = ("3.11", "3.12", "3.13", "3.14")


def _steps(job_block: str) -> list[str]:
    return re.split(r"(?m)^      - ", job_block)[1:]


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
        """R4-4: shellcheck gates the test job, over every script the image ships, as POSIX sh."""
        scripts = sorted(p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "docker").glob("*.sh"))
        self.assertTrue(scripts)
        for name, jid, body in _test_jobs():
            with self.subTest(workflow=name, job=jid):
                lint = [s for s in _steps(body) if re.search(r"(?m)^        run: shellcheck ", s)]
                self.assertEqual(len(lint), 1, "R4-4: the test job must run shellcheck")
                self.assertNotRegex(lint[0], r"(?m)\|\||continue-on-error|^(?:        )?if:", "R4-4: a lint failure must fail the job")
                self.assertRegex(lint[0], r"run: shellcheck -s sh ", "R4-4: check as POSIX sh, the image's /bin/sh")
                for script in scripts:
                    self.assertIn(f" {script}", lint[0], f"R4-4: {script} is not shellchecked")

    def test_node_is_installed_and_required_by_the_suite(self) -> None:
        for name, jid, body in _test_jobs():
            with self.subTest(workflow=name, job=jid):
                self.assertIn("uses: actions/setup-node@", body, "CI-9: frontend tests need Node")
                runner = [s for s in _steps(body) if "unittest discover" in s]
                self.assertEqual(len(runner), 1)
                self.assertRegex(
                    runner[0],
                    r"(?m)^        env:\n(?:          .*\n)*?          HUNTARR_REQUIRE_NODE: [\"']1[\"']",
                    "CI-9: the unittest step must set HUNTARR_REQUIRE_NODE=1 so JS tests cannot skip",
                )


class SingleVersionSourceTests(unittest.TestCase):
    def test_pyproject_reads_the_package_version(self) -> None:
        meta = tomllib.loads(read("pyproject.toml"))
        self.assertNotIn("version", meta["project"], "CI-9: pyproject must not hard-code the version")
        self.assertIn("version", meta["project"].get("dynamic", []))
        self.assertEqual(
            meta.get("tool", {}).get("setuptools", {}).get("dynamic", {}).get("version"),
            {"attr": "huntarr.__version__"},
        )

    def test_docs_do_not_repeat_the_version(self) -> None:
        # G-7: the whole version only, so "15.0.0" or "5.0.0.1" do not count as a repeat of
        # "5.0.0"; a sentence-ending "5.0.0." still does.
        version = re.compile(rf"(?<![\d.])v?{re.escape(huntarr.__version__)}(?!\.?\d)")
        for rel in ("README.md", ".env.example"):
            with self.subTest(doc=rel):
                self.assertIsNone(version.search(read(rel)), f"CI-9: {rel} duplicates huntarr.__version__")


if __name__ == "__main__":
    unittest.main()
