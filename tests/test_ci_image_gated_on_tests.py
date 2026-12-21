"""CI-1: an image is only built (and published) by a workflow run whose test job passed;
pull requests build the image without pushing it."""
from __future__ import annotations

import re
import unittest

from tests.support.repo_files import top_level_block, workflow_jobs, workflow_texts

_BUILD_ACTION = "docker/build-push-action@"


def _needs(job_block: str) -> set[str]:
    m = re.search(r"^    needs:[ \t]*(.*)\n((?:      - .*\n)*)", job_block, re.M)
    if not m:
        return set()
    inline = m.group(1).strip().strip("[]")
    listed = re.findall(r"^      - (.+)$", m.group(2), re.M)
    return {n.strip().strip("'\"") for n in inline.split(",") + listed if n.strip()}


def _image_workflows() -> list[tuple[str, str, dict[str, str]]]:
    out = []
    for name, text in workflow_texts().items():
        jobs = workflow_jobs(text)
        if any(_BUILD_ACTION in body for body in jobs.values()):
            out.append((name, text, jobs))
    return out


class ImageGatedOnTestsTests(unittest.TestCase):
    def test_some_workflow_builds_the_image(self) -> None:
        self.assertTrue(_image_workflows(), "no workflow uses docker/build-push-action")

    def test_every_image_job_needs_a_passing_test_job(self) -> None:
        for name, _text, jobs in _image_workflows():
            test_jobs = {jid for jid, body in jobs.items() if "unittest discover" in body}
            for jid, body in jobs.items():
                if _BUILD_ACTION not in body:
                    continue
                with self.subTest(workflow=name, job=jid):
                    self.assertTrue(
                        _needs(body) & test_jobs,
                        f"CI-1: {name}:{jid} builds/publishes the image without `needs:` "
                        f"on a test job (test jobs here: {sorted(test_jobs) or 'none'})",
                    )
                    # N-9: a job-level status function would run the job after a failed test job.
                    for cond in re.findall(r"^    if:(.*)$", body, re.M):
                        self.assertNotRegex(
                            cond,
                            r"\b(always|failure|cancelled)\(\)",
                            f"N-9: {name}:{jid} `if:` must not override the test gate",
                        )

    def test_image_is_smoke_tested_before_it_is_published(self) -> None:
        """G-6: the built image itself must show the privilege drop and a passing healthcheck,
        on pull requests too, before any push."""
        for name, _text, jobs in _image_workflows():
            for jid, body in jobs.items():
                if "push: ${{" not in body:
                    continue
                with self.subTest(workflow=name, job=jid):
                    smoke = body[: body.index("push: ${{")]
                    self.assertIn("load: true", smoke, "G-6: build a local image to test before pushing")
                    # R2-1: `docker exec` runs as root, so only it reaches the wrapper's own drop.
                    checks = (
                        "PUID=1234", "1234 1234 1234:1234", "--group-add", "id -G", "music-scout health", "docker exec",
                        "music-scout user list", 'sudo find "$state" -user 0',
                    )
                    for check in checks:
                        self.assertIn(check, smoke, f"G-6/R3-3: smoke test is missing {check!r}")
                    self.assertRegex(smoke, r"(?m)^\s+docker exec \S+ music-scout health", "R2-1: health via docker exec")
                    self.assertRegex(
                        smoke, r"(?m)^\s+docker exec \S+ music-scout user list\b",
                        "R3-3: a CLI command that writes under /state must run through the wrapper",
                    )
                    self.assertRegex(
                        smoke, r'(?m)^\s+test -z "\$\(sudo find "\$state" -user 0\)" \|\|',
                        "R3-3: the smoke test must fail on any root-owned file under the state dir",
                    )
                    for step in re.split(r"(?m)^      - ", smoke):
                        if "load: true" in step or "music-scout health" in step:
                            self.assertNotRegex(step, r"(?m)^        if:", "G-6: the smoke test runs on every event")

    def test_release_triggers_survive_and_pull_requests_never_push(self) -> None:
        for name, text, jobs in _image_workflows():
            with self.subTest(workflow=name):
                triggers = top_level_block(text, "on") or ""
                self.assertRegex(triggers, r"tags:\s*\[\s*[\"']v\*[\"']\s*\]", "version tags must still publish")
                self.assertIn("workflow_dispatch", triggers)
                self.assertRegex(triggers, r"(?m)^  pull_request:", "PRs must build the image")
                image = "".join(body for body in jobs.values() if _BUILD_ACTION in body)
                self.assertIn("push: ${{ github.event_name != 'pull_request' }}", image)
                self.assertIn("if: github.event_name != 'pull_request'", image, "no registry login on PRs")


if __name__ == "__main__":
    unittest.main()
