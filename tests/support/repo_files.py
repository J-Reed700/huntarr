"""Readers for the repository's non-Python artefacts (workflows, Dockerfile, env and docs files)."""
from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"


def read(rel: str) -> str:
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


def workflow_texts() -> dict[str, str]:
    """Every GitHub Actions workflow, keyed by file name."""
    return {
        p.name: p.read_text(encoding="utf-8")
        for p in sorted(WORKFLOWS_DIR.glob("*.y*ml"))
    }


def top_level_block(text: str, key: str) -> str | None:
    """The indented body under a top-level YAML *key*, or None when the key is absent."""
    m = re.search(rf"^{re.escape(key)}:[ \t]*\n((?:[ \t]+.*\n|[ \t]*\n)*)", text, re.M)
    return m.group(1) if m else None


def workflow_jobs(text: str) -> dict[str, str]:
    """A workflow's jobs keyed by job id, each as its raw (indented) text block."""
    body = top_level_block(text, "jobs") or ""
    parts = re.split(r"^  ([A-Za-z0-9_-]+):[ \t]*$", body, flags=re.M)
    return {parts[i]: parts[i + 1] for i in range(1, len(parts), 2)}


def env_file_assignments(text: str) -> dict[str, str]:
    """Active (uncommented) ``NAME=value`` lines of a dotenv file."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
        if m:
            out[m.group(1)] = m.group(2)
    return out
