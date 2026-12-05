"""SEC-1: the image runs huntarr unprivileged by default (PUID/PGID), and the docs stop calling
the Docker socket "read-only".

The entrypoint and the operator CLI wrapper are exercised for real: the privileged tools
they call (``id``, ``su-exec``, ``sed``, ``stat``, ``addgroup``, ``find``, ``chown``,
``python3``) are replaced by recording shims on ``PATH``, so the root code paths run on any
host without touching it.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.support.repo_files import REPO_ROOT, read

ENTRYPOINT = REPO_ROOT / "docker" / "entrypoint.sh"
CLI_WRAPPER = REPO_ROOT / "docker" / "huntarr-cli.sh"
_SH = shutil.which("sh")
_SOCK_GID = "48151"  # a gid no real host assigns, so the socket group must be created

_RECORD = 'printf "%s\\n" "$(basename "$0") $*" >> "$SHIM_LOG"\n'
_SHIMS = {
    "id": _RECORD + 'case "$1" in -u) echo "$FAKE_UID" ;; -G) echo "$FAKE_GROUPS" ;; esac\n',
    "su-exec": _RECORD + 'shift\nexec "$@"\n',
    "stat": _RECORD + f'echo {_SOCK_GID}\n',
    "sed": _RECORD,
    "addgroup": _RECORD,
    "find": _RECORD,
    "chown": _RECORD,
    "python3": _RECORD,
}


def _dockerfile_instructions() -> list[tuple[str, str]]:
    text = re.sub(r"\\\n", " ", read("Dockerfile"))
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            word, _, rest = line.partition(" ")
            out.append((word.upper(), rest.strip()))
    return out


class DockerfileTests(unittest.TestCase):
    def test_entrypoint_script_wraps_the_scheduler(self) -> None:
        instr = _dockerfile_instructions()
        entry = [json.loads(rest) for word, rest in instr if word == "ENTRYPOINT"]
        cmd = [json.loads(rest) for word, rest in instr if word == "CMD"]
        copies = " ".join(rest for word, rest in instr if word == "COPY")
        self.assertEqual(len(entry), 1, "SEC-1: exactly one ENTRYPOINT")
        self.assertEqual(len(entry[0]), 1, f"SEC-1: ENTRYPOINT must be the privilege-dropping script, got {entry[0]}")
        self.assertIn(f"docker/entrypoint.sh {entry[0][0]}", copies, "SEC-1: ENTRYPOINT must be docker/entrypoint.sh")
        self.assertEqual(cmd, [["python3", "-m", "huntarr.scheduler"]], "SEC-1: the scheduler is the CMD the entrypoint execs")

    def test_su_exec_installed_and_ids_declared(self) -> None:
        instr = _dockerfile_instructions()
        runs = " ".join(rest for word, rest in instr if word == "RUN")
        envs = " ".join(rest for word, rest in instr if word == "ENV")
        self.assertRegex(runs, r"apk add[^&]*\bsu-exec\b", "SEC-1: su-exec must be installed")
        self.assertRegex(envs, r"\bPUID=\d+", "SEC-1: PUID default must be declared")
        self.assertRegex(envs, r"\bPGID=\d+", "SEC-1: PGID default must be declared")
        self.assertNotIn(("USER", "root"), instr)

    def test_operator_cli_wrapper_is_the_shipped_script(self) -> None:
        copies = " ".join(rest for word, rest in _dockerfile_instructions() if word == "COPY")
        self.assertIn("docker/huntarr-cli.sh /usr/local/bin/huntarr", copies, "SEC-1: `huntarr` CLI must drop root too")


class ScriptStaticTests(unittest.TestCase):
    def test_scripts_exist_with_posix_shebang(self) -> None:
        for script in (ENTRYPOINT, CLI_WRAPPER):
            with self.subTest(script=script.name):
                self.assertTrue(script.is_file(), f"SEC-1: {script.relative_to(REPO_ROOT)} is missing")
                self.assertTrue(script.read_text(encoding="utf-8").startswith("#!/bin/sh\n"))
                self.assertTrue(script.stat().st_mode & stat.S_IXUSR, f"{script.name} must be executable")

    def test_entrypoint_execs_su_exec_and_never_chowns_recursively(self) -> None:
        self.assertTrue(ENTRYPOINT.is_file(), "SEC-1: docker/entrypoint.sh is missing")
        text = ENTRYPOINT.read_text(encoding="utf-8")
        self.assertRegex(text, r'(?m)^\s*exec su-exec huntarr "\$@"\s*$', "SEC-1: must exec su-exec (app stays PID 1)")
        self.assertNotRegex(text, r"chown\s+(-\w*\s+)*-\w*R", "SEC-1: no recursive chown (could reach the library)")
        self.assertIn("-xdev", text, "SEC-1: the state-dir walk must not cross into other mounts")

    @unittest.skipIf(_SH is None, "no POSIX sh on this host")
    def test_shell_syntax(self) -> None:
        for script in (ENTRYPOINT, CLI_WRAPPER):
            with self.subTest(script=script.name):
                self.assertTrue(script.is_file(), f"SEC-1: {script.relative_to(REPO_ROOT)} is missing")
                res = subprocess.run([_SH, "-n", str(script)], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, res.stderr)


@unittest.skipIf(_SH is None, "no POSIX sh on this host")
class EntrypointBehaviourTests(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(ENTRYPOINT.is_file(), "SEC-1: docker/entrypoint.sh is missing")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.bin = root / "bin"
        self.bin.mkdir()
        for name, body in _SHIMS.items():
            shim = self.bin / name
            shim.write_text(f"#!{_SH}\n{body}", encoding="utf-8")
            shim.chmod(0o755)
        self.log = root / "shim.log"
        self.state = root / "state"
        self.music = root / "music"
        self.sock = root / "docker.sock"

    def _run(
        self,
        *,
        uid: str = "0",
        puid: str = "1000",
        pgid: str = "1000",
        with_socket: bool = True,
        script: Path = ENTRYPOINT,
        argv: tuple[str, ...] = (_SH or "sh", "-c", 'echo "app pid $$"'),
    ):
        if with_socket:
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(self.sock))
            self.addCleanup(server.close)
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "SHIM_LOG": str(self.log),
            "FAKE_UID": uid,
            "FAKE_GROUPS": pgid,
            "PUID": puid,
            "PGID": pgid,
            "HUNTARR_STATE_DIR": str(self.state),
            "HUNTARR_MUSIC_ROOT": str(self.music),
            "DOCKER_SOCK": str(self.sock),
        }
        proc = subprocess.Popen(
            [_SH, str(script), *argv],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        out, err = proc.communicate(timeout=10)
        calls = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        return proc, out, err, calls

    def test_root_start_drops_to_the_app_account_and_keeps_the_pid(self) -> None:
        proc, out, err, calls = self._run()
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(out.strip(), f"app pid {proc.pid}", "SEC-1: the app must replace the entrypoint (PID 1)")
        self.assertEqual(calls[-1], f"su-exec huntarr {_SH} -c echo \"app pid $$\"", "SEC-1: last step drops to huntarr")
        self.assertTrue(self.state.is_dir(), "the state dir is created for the unprivileged app")

    def test_state_dir_is_chowned_without_following_links_or_reaching_the_library(self) -> None:
        _proc, _out, err, calls = self._run()
        finds = [c.split()[1:] for c in calls if c.startswith(f"find {self.state} ")]
        self.assertEqual(len(finds), 1, err)
        args = finds[0]
        self.assertEqual(args[0], str(self.state))
        self.assertIn("-xdev", args)
        self.assertEqual(args[args.index("-path") + 1 : args.index("-path") + 3], [str(self.music), "-prune"])
        self.assertEqual(args[args.index("-exec") + 1 : args.index("-exec") + 3], ["chown", "-h"])
        for call in calls:
            if call.startswith("chown "):
                self.assertNotIn(str(self.music), call)
                self.assertNotRegex(call, r"\s-\w*R")

    def test_joins_the_docker_socket_group_when_mounted(self) -> None:
        _proc, _out, err, calls = self._run()
        self.assertIn(f"addgroup -S -g {_SOCK_GID} dockersock{_SOCK_GID}", calls, err)
        self.assertIn(f"addgroup huntarr dockersock{_SOCK_GID}", calls, err)

    def test_no_socket_means_no_group_changes(self) -> None:
        _proc, _out, err, calls = self._run(with_socket=False)
        self.assertFalse([c for c in calls if c.startswith("addgroup ")], err)

    def test_puid_zero_opts_out_with_a_warning(self) -> None:
        proc, out, err, calls = self._run(puid="0")
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("WARNING", err)
        self.assertIn("PUID=0", err)
        self.assertEqual(out.strip(), f"app pid {proc.pid}")
        self.assertFalse([c for c in calls if c.startswith(("su-exec ", "chown ", "find "))])

    def test_non_numeric_ids_refuse_to_start(self) -> None:
        proc, out, err, _calls = self._run(puid="abc")
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(out, "")
        self.assertIn("PUID", err)

    def test_already_unprivileged_start_just_execs(self) -> None:
        proc, out, err, calls = self._run(uid="1000")
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(out.strip(), f"app pid {proc.pid}")
        self.assertFalse([c for c in calls if not c.startswith("id ")])

    def test_cli_under_docker_exec_runs_as_the_app_account(self) -> None:
        proc, _out, err, calls = self._run(script=CLI_WRAPPER, argv=("health",), with_socket=False)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(
            [c for c in calls if not c.startswith("id ")],
            ["su-exec huntarr python3 -m huntarr.cli health", "python3 -m huntarr.cli health"],
            "SEC-1: root `docker exec huntarr huntarr ...` must not write root-owned state",
        )

    def test_cli_keeps_the_caller_when_unprivileged_or_opted_out(self) -> None:
        for uid, puid in (("1000", "1000"), ("0", "0")):
            with self.subTest(uid=uid, puid=puid):
                self.log.unlink(missing_ok=True)
                proc, _out, err, calls = self._run(
                    uid=uid, puid=puid, script=CLI_WRAPPER, argv=("status",), with_socket=False
                )
                self.assertEqual(proc.returncode, 0, err)
                self.assertEqual([c for c in calls if not c.startswith("id ")], ["python3 -m huntarr.cli status"])


class DockerSocketDocsTests(unittest.TestCase):
    _DOCS = ("README.md", "docker-compose.example.yml", ".env.example")

    def test_socket_is_not_called_read_only(self) -> None:
        for rel in self._DOCS:
            for line in read(rel).splitlines():
                if re.search(r"docker\.sock|docker socket", line, re.I):
                    with self.subTest(doc=rel, line=line.strip()):
                        self.assertNotRegex(line, r"(?i)read-only|:ro\b", "SEC-1: :ro does not restrict the Docker API")

    def test_readme_explains_the_risk_and_the_proxy_allowlist(self) -> None:
        readme = read("README.md")
        self.assertTrue(re.search(r"(?i)socket proxy", readme), "SEC-1: recommend a socket proxy")
        self.assertTrue(re.search(r"(?i)root-equivalent", readme), "SEC-1: state what the socket grants")
        for endpoint in (
            "GET /containers/{name}/json",
            "GET /containers/{name}/logs",
            "POST /containers/{name}/exec",
            "POST /exec/{id}/start",
            "GET /exec/{id}/json",
        ):
            with self.subTest(endpoint=endpoint):
                self.assertIn(endpoint, readme, "SEC-1: list exactly the Docker API calls huntarr makes")


if __name__ == "__main__":
    unittest.main()
