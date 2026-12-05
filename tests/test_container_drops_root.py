"""SEC-1: the image runs huntarr unprivileged by default (PUID/PGID), and the docs stop calling
the Docker socket "read-only".

The entrypoint and the operator CLI wrapper are exercised for real against fixture
``/etc/passwd`` and ``/etc/group`` files: the privileged tools they call (``id``, ``su-exec``,
``sed``, ``stat``, ``addgroup``, ``chown``, ``python3``) and ``awk`` are shims on ``PATH`` that
read and edit those fixtures instead of the host's, and record each call, so the root code paths
run on any host without touching it and with no test hook in the scripts. ``find`` is the host's
own, so the state-dir walk runs for real and only its ``chown`` is recorded.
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
_REAL_AWK = shutil.which("awk")
_REAL_SED = shutil.which("sed")

# Alpine-like accounts: root belongs to a few system groups (Docker passes those on as
# supplementary groups of a root container), and gid 999 exists as "ping".
_FIXTURE_PASSWD = """\
root:x:0:0:root:/root:/bin/sh
guest:x:405:100:guest:/dev/null:/sbin/nologin
huntarr:x:1000:1000:Linux User,,,:{home}:/sbin/nologin
"""
_FIXTURE_GROUP = """\
root:x:0:root
bin:x:1:root,bin,daemon
disk:x:6:root,adm
wheel:x:10:root
users:x:100:games
ping:x:999:
huntarr:x:1000:huntarr
"""
_ROOT_GROUPS = "0 1 6 10"  # `id -G` of a root container with no group_add

_RECORD = 'printf "%s\\n" "$(basename "$0") $*" >> "$SHIM_LOG"\n'
_ETC_ARGS = (  # rewrite /etc/<file> arguments to the fixture directory
    'for a; do shift; case "$a" in /etc/*) a="$FAKE_ETC/${a#/etc/}" ;; esac; set -- "$@" "$a"; done\n'
)
_SHIMS = {
    # `id -u` / `id -G`: the entrypoint's own process; `id -u|-g|-G USER`: the fixture accounts.
    "id": _RECORD + """\
if [ "$#" = 1 ]; then
    case "$1" in -u) echo "$FAKE_UID" ;; -G) echo "$FAKE_GROUPS" ;; esac
    exit 0
fi
gid="$("$REAL_AWK" -F: -v u="$2" '$1 == u { print $4 }' "$FAKE_ETC/passwd")"
[ -n "$gid" ] || { echo "id: unknown user $2" >&2; exit 1; }
case "$1" in
    -u) "$REAL_AWK" -F: -v u="$2" '$1 == u { print $3 }' "$FAKE_ETC/passwd" ;;
    -g) echo "$gid" ;;
    -G) "$REAL_AWK" -F: -v u="$2" -v g="$gid" '
            BEGIN { out = g }
            $3 != g { n = split($4, m, ","); for (i = 1; i <= n; i++) if (m[i] == u) out = out " " $3 }
            END { print out }' "$FAKE_ETC/group" ;;
esac
""",
    # busybox addgroup: `-S -g GID NAME` creates a group, `USER GROUP` adds a member.
    # FAKE_ETC_READONLY: every write fails, as on a `read_only: true` container.
    "addgroup": _RECORD + """\
[ -z "$FAKE_ETC_READONLY" ] || { echo "addgroup: /etc/group: Read-only file system" >&2; exit 1; }
g="$FAKE_ETC/group"
if [ "$1" = "-S" ] && [ "$2" = "-g" ]; then
    if "$REAL_AWK" -F: -v n="$4" -v id="$3" '$1 == n || $3 == id { f = 1 } END { exit !f }' "$g"; then
        echo "addgroup: group $4 or gid $3 in use" >&2; exit 1
    fi
    echo "$4:x:$3:" >> "$g"
    exit 0
fi
"$REAL_AWK" -F: -v n="$2" -v u="$1" '$1 == n { split($4, m, ","); for (i in m) if (m[i] == u) d = 1; f = 1 }
    END { exit !(f && !d) }' "$g" || { echo "addgroup: no group $2, or $1 already in it" >&2; exit 1; }
"$REAL_AWK" -F: -v OFS=: -v n="$2" -v u="$1" '$1 == n { $4 = ($4 == "" ? u : $4 "," u) } { print }' "$g" > "$g.new"
mv "$g.new" "$g"
""",
    # `sed -i EXPR FILE` on a fixture file (portable across BSD/GNU sed).
    "sed": _RECORD + _ETC_ARGS + """\
[ "$1" = "-i" ] || exec "$REAL_SED" "$@"
"$REAL_SED" -e "$2" "$3" > "$3.new" && mv "$3.new" "$3"
""",
    "awk": _ETC_ARGS + 'exec "$REAL_AWK" "$@"\n',
    # `stat -c FMT SOCKET`: the socket's group and mode come from FAKE_SOCK_GID / FAKE_SOCK_PERM.
    "stat": _RECORD + """\
printf '%s\\n' "$2" | "$REAL_SED" -e "s/%g/$FAKE_SOCK_GID/g" -e "s/%A/$FAKE_SOCK_PERM/g"
""",
    "su-exec": _RECORD + 'shift\nexec "$@"\n',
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


@unittest.skipIf(None in (_SH, _REAL_AWK, _REAL_SED), "needs POSIX sh, awk and sed on this host")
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
        self.etc = root / "etc"
        self.etc.mkdir()
        self.home = root / "home"
        self.home.mkdir()
        (self.etc / "passwd").write_text(_FIXTURE_PASSWD.format(home=self.home), encoding="utf-8")
        (self.etc / "group").write_text(_FIXTURE_GROUP, encoding="utf-8")
        self.log = root / "shim.log"
        self.state = root / "state"
        self.music = root / "music"
        self.beets_dir = root / "beets"
        self.sock = root / "docker.sock"

    def _mount_socket(self) -> None:
        if not self.sock.exists():
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(self.sock))
            self.addCleanup(server.close)

    def _run(
        self,
        *,
        uid: str = "0",
        puid: str = "1000",
        pgid: str = "1000",
        groups: str = _ROOT_GROUPS,
        with_socket: bool = True,
        sock_gid: str = "48151",
        sock_perm: str = "srw-rw----",
        etc_readonly: bool = False,
        script: Path = ENTRYPOINT,
        argv: tuple[str, ...] = (_SH or "sh", "-c", 'echo "app pid $$"'),
    ):
        if with_socket:
            self._mount_socket()
        self.log.unlink(missing_ok=True)
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "SHIM_LOG": str(self.log),
            "FAKE_ETC": str(self.etc),
            "REAL_AWK": _REAL_AWK,
            "REAL_SED": _REAL_SED,
            "FAKE_UID": uid,
            "FAKE_GROUPS": groups,
            "FAKE_SOCK_GID": sock_gid,
            "FAKE_SOCK_PERM": sock_perm,
            "FAKE_ETC_READONLY": "1" if etc_readonly else "",
            "PUID": puid,
            "PGID": pgid,
            "HUNTARR_STATE_DIR": str(self.state),
            "HUNTARR_MUSIC_ROOT": str(self.music),
            "HUNTARR_BEETS_DB": str(self.beets_dir / "musiclibrary.db"),
            "DOCKER_SOCK": str(self.sock),
        }
        proc = subprocess.Popen(
            [_SH, str(script), *argv],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        out, err = proc.communicate(timeout=10)
        calls = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        return proc, out, err, calls

    def _group(self, name: str) -> list[str] | None:
        """The fixture group's members, or None when it does not exist."""
        for line in (self.etc / "group").read_text(encoding="utf-8").splitlines():
            fields = line.split(":")
            if fields[0] == name:
                return [m for m in fields[3].split(",") if m]
        return None

    @staticmethod
    def _addgroups(calls: list[str]) -> list[str]:
        return [c for c in calls if c.startswith("addgroup ")]

    def test_root_start_drops_to_the_app_account_and_keeps_the_pid(self) -> None:
        proc, out, err, calls = self._run()
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(out.strip(), f"app pid {proc.pid}", "SEC-1: the app must replace the entrypoint (PID 1)")
        self.assertEqual(calls[-1], f"su-exec huntarr {_SH} -c echo \"app pid $$\"", "SEC-1: last step drops to huntarr")
        self.assertTrue(self.state.is_dir(), "the state dir is created for the unprivileged app")

    def test_puid_and_pgid_renumber_the_app_account(self) -> None:
        proc, _out, err, _calls = self._run(puid="1234", pgid="1234", with_socket=False)
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("huntarr:x:1234:1234:Linux User", (self.etc / "passwd").read_text(encoding="utf-8"))
        self.assertIn("huntarr:x:1234:huntarr", (self.etc / "group").read_text(encoding="utf-8"))

    def test_state_dir_is_chowned_without_following_links_or_reaching_the_library(self) -> None:
        """N2-5: the host's find walks a real tree. A link out of the state dir is chowned
        itself (-h), never followed, and the library inside it is pruned whole."""
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (outside / "secret").write_text("x", encoding="utf-8")
        self.music = self.state / "music"
        self.music.mkdir(parents=True)
        (self.music / "x.flac").write_text("x", encoding="utf-8")
        (self.state / "file").write_text("x", encoding="utf-8")
        (self.state / "link").symlink_to(outside)
        # ids nobody here owns, so every file is "not yet owned" and reaches chown
        puid, pgid = str(os.getuid() + 1), str(os.getgid() + 1)
        proc, _out, err, calls = self._run(puid=puid, pgid=pgid, with_socket=False)
        self.assertEqual(proc.returncode, 0, err)
        chowns = [c.split()[1:] for c in calls if c.startswith("chown ")]
        self.assertTrue(chowns, err)
        for args in chowns:
            self.assertEqual(args[:2], ["-h", f"{puid}:{pgid}"], "N2-5: chown must not follow links")
        chowned = {path for args in chowns for path in args[2:]}
        expected = {str(self.state), str(self.state / "file"), str(self.state / "link"), str(self.home)}
        self.assertEqual(chowned, expected, "N2-5: the walk must skip the library and not follow the link")

    def test_socket_group_is_created_and_joined_when_no_group_has_its_gid(self) -> None:
        proc, _out, err, calls = self._run(sock_gid="48151")
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(
            self._addgroups(calls), ["addgroup -S -g 48151 dockersock48151", "addgroup huntarr dockersock48151"]
        )
        self.assertEqual(self._group("dockersock48151"), ["huntarr"])

    def test_socket_group_is_joined_by_name_when_its_gid_exists(self) -> None:
        proc, _out, err, calls = self._run(sock_gid="999")
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(self._addgroups(calls), ["addgroup huntarr ping"], "G-6: reuse the existing group")
        self.assertEqual(self._group("ping"), ["huntarr"])

    def test_socket_owned_by_the_app_group_needs_no_change(self) -> None:
        proc, _out, err, calls = self._run(sock_gid="1000")
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(self._addgroups(calls), [], "G-6: huntarr's own group is already its primary group")

    def test_group_writable_socket_owned_by_gid_0_is_joined_with_a_warning(self) -> None:
        """R2-2: a root:root 0660 socket already makes group root root-equivalent, so refusing
        to join buys nothing; join, and say so."""
        proc, _out, err, calls = self._run(sock_gid="0")
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(self._addgroups(calls), ["addgroup huntarr root"], "R2-2: join the socket's group")
        self.assertEqual(self._group("root"), ["root", "huntarr"])
        self.assertIn("WARNING: " + str(self.sock) + " belongs to group 0; huntarr joins group root", err)
        self.assertNotIn("stays off", err)

    def test_pgid_0_already_reaches_a_gid_0_socket(self) -> None:
        """N2-2: with PGID=0 a group-writable gid-0 socket works as is; do not claim it is off."""
        proc, _out, err, calls = self._run(pgid="0", sock_gid="0")
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(self._addgroups(calls), [])
        self.assertNotIn("stays off", err, "N2-2: huntarr can use this socket")

    def test_world_writable_socket_needs_no_group(self) -> None:
        """N2-2: anyone may connect to an o+w socket; joining or warning would both be wrong."""
        for gid in ("0", "48151"):
            with self.subTest(sock_gid=gid):
                proc, _out, err, calls = self._run(sock_gid=gid, sock_perm="srwxrwxrwx")
                self.assertEqual(proc.returncode, 0, err)
                self.assertEqual(self._addgroups(calls), [], "N2-2: no group is needed")
                self.assertNotIn(str(self.sock), err, "N2-2: nothing to warn about")

    def test_socket_that_is_not_group_writable_is_not_joined_and_warns(self) -> None:
        """G-4: group membership cannot open a socket its group may not write."""
        proc, _out, err, calls = self._run(sock_gid="48151", sock_perm="srwxr-xr-x")
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(self._addgroups(calls), [], "G-4: joining would not grant access")
        self.assertIn("WARNING", err, "G-4: a socket without group write must be reported")
        self.assertIn("not group- or world-writable", err)
        self.assertIn("stays off", err)

    def test_no_socket_means_no_group_changes(self) -> None:
        _proc, _out, err, calls = self._run(with_socket=False)
        self.assertEqual(self._addgroups(calls), [], err)

    def test_group_add_gids_become_the_app_accounts_groups(self) -> None:
        """G-5: su-exec drops the root process's supplementary groups (compose `group_add`), so
        huntarr joins them itself; root's own system groups and gid 0 are not passed on."""
        proc, _out, err, calls = self._run(groups=f"{_ROOT_GROUPS} 999 2000 1000", with_socket=False)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(
            self._addgroups(calls),
            ["addgroup huntarr ping", "addgroup -S -g 2000 extra2000", "addgroup huntarr extra2000"],
            "G-5: group_add gids 999 and 2000 must be huntarr's after the drop",
        )
        for name in ("root", "bin", "disk", "wheel"):
            with self.subTest(group=name):
                self.assertNotIn("huntarr", self._group(name) or [], f"G-5: root's {name} group is not passed on")
        self.assertIn(
            f"not passing root's own groups ({_ROOT_GROUPS}) on to huntarr", err,
            "N2-2: a group_add gid root already has is skipped, so the skip must be visible",
        )

    def test_read_only_root_filesystem_still_starts(self) -> None:
        """N2-6: with `read_only: true` addgroup cannot write /etc/group; under `set -e` that
        used to stop the container. Joining is best effort: warn and start."""
        proc, out, err, calls = self._run(groups=f"{_ROOT_GROUPS} 2000", sock_gid="999", etc_readonly=True)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(out.strip(), f"app pid {proc.pid}", "N2-6: the app must still start")
        self.assertTrue(self._addgroups(calls), "the joins were attempted")
        for gid in ("999", "2000"):
            with self.subTest(gid=gid):
                self.assertIn(f"WARNING: cannot add huntarr to group {gid}", err)
        self.assertEqual(_FIXTURE_GROUP, (self.etc / "group").read_text(encoding="utf-8"))

    def test_restart_changes_nothing_twice(self) -> None:
        first = self._run(puid="1234", pgid="1234", groups=f"{_ROOT_GROUPS} 2000")
        self.assertEqual(first[0].returncode, 0, first[2])
        proc, _out, err, calls = self._run(puid="1234", pgid="1234", groups=f"{_ROOT_GROUPS} 2000")
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual([c for c in calls if c.startswith(("addgroup ", "sed "))], [])
        self.assertEqual(self._group("extra2000"), ["huntarr"])
        self.assertEqual(self._group("dockersock48151"), ["huntarr"])

    def test_ids_with_leading_zeros_refuse_to_start(self) -> None:
        """G-3: "00" is root but would pass the PUID=0 check unnoticed."""
        for puid, pgid in (("00", "1000"), ("01000", "1000"), ("1000", "00")):
            with self.subTest(puid=puid, pgid=pgid):
                proc, out, err, calls = self._run(puid=puid, pgid=pgid, with_socket=False)
                self.assertEqual(proc.returncode, 64, f"G-3: PUID={puid} PGID={pgid} must be refused")
                self.assertEqual(out, "")
                self.assertFalse([c for c in calls if c.startswith(("su-exec ", "sed "))], err)

    def test_pgid_zero_warns(self) -> None:
        """G-3: PGID=0 gives huntarr the root group; allowed, but never silently."""
        proc, _out, err, _calls = self._run(pgid="0", with_socket=False)
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("WARNING: PGID=0", err, "G-3: PGID=0 must be reported")

    @unittest.skipIf(os.geteuid() == 0, "root can write any directory")
    def test_beets_dir_the_app_cannot_write_warns(self) -> None:
        """G-2: SQLite creates the -shm/-wal files beside the beets DB even for read-only opens."""
        self.beets_dir.mkdir(mode=0o555)
        self.addCleanup(self.beets_dir.chmod, 0o755)
        proc, _out, err, calls = self._run(with_socket=False)
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn(f"su-exec huntarr test -w {self.beets_dir}", calls, "G-2: check as the app account")
        self.assertIn(f"WARNING: {self.beets_dir} is not writable", err, "G-2: an unwritable beets dir must be reported")

    def test_writable_or_absent_beets_dir_is_quiet(self) -> None:
        for create in (False, True):
            with self.subTest(beets_dir_exists=create):
                if create:
                    self.beets_dir.mkdir()
                proc, _out, err, _calls = self._run(with_socket=False)
                self.assertEqual(proc.returncode, 0, err)
                self.assertNotIn("WARNING", err)

    def test_puid_zero_opts_out_with_a_warning(self) -> None:
        """R2-2: PUID=0 is right under rootless Docker and wrong under rootful; say both."""
        proc, out, err, calls = self._run(puid="0")
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("WARNING: PUID=0", err)
        self.assertIn("right under rootless Docker", err, "R2-2: rootless users should not be told off")
        self.assertIn("under rootful Docker it is host root", err)
        self.assertEqual(out.strip(), f"app pid {proc.pid}")
        self.assertFalse([c for c in calls if c.startswith(("su-exec ", "chown "))])

    def test_non_numeric_ids_refuse_to_start(self) -> None:
        proc, out, err, _calls = self._run(puid="abc")
        self.assertEqual(proc.returncode, 64)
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
                proc, _out, err, calls = self._run(
                    uid=uid, puid=puid, script=CLI_WRAPPER, argv=("status",), with_socket=False
                )
                self.assertEqual(proc.returncode, 0, err)
                self.assertEqual([c for c in calls if not c.startswith("id ")], ["python3 -m huntarr.cli status"])


def _comment_blocks(text: str) -> list[str]:
    """Runs of consecutive ``#`` comment lines, each joined into one string."""
    blocks, run = [], []
    for line in text.splitlines() + [""]:
        stripped = line.strip()
        if stripped.startswith("#"):
            run.append(stripped.lstrip("#").strip())
        elif run:
            blocks.append(" ".join(run))
            run = []
    return blocks


def _markdown_section(text: str, heading: str) -> str:
    m = re.search(rf"(?ms)^{re.escape(heading)}\s*$(.*?)(?=^## |\Z)", text)
    return m.group(1) if m else ""


class DockerSocketDocsTests(unittest.TestCase):
    _DOCS = ("README.md", "docker-compose.example.yml", ".env.example")

    def test_no_doc_mounts_the_socket_read_only(self) -> None:
        """G-9: a `docker.sock:...:ro` mount suggests a restriction the Docker API ignores."""
        for rel in self._DOCS:
            with self.subTest(doc=rel):
                self.assertNotRegex(read(rel), r"docker\.sock:\S*:ro\b", "G-9: :ro does not restrict the Docker API")

    def test_socket_docs_say_what_the_socket_grants(self) -> None:
        section = _markdown_section(read("README.md"), "## Docker Socket")
        self.assertIn("root-equivalent", section, "G-9: the README socket section must state the risk")
        blocks = [b for b in _comment_blocks(read("docker-compose.example.yml")) if "docker.sock" in b]
        self.assertTrue(blocks, "the compose file's socket comment was not found")
        for block in blocks:
            with self.subTest(block=block[:60]):
                self.assertIn("root-equivalent", block, "G-9: the compose socket comment must state the risk")

    def test_readme_lists_the_proxy_allowlist(self) -> None:
        readme = read("README.md")
        self.assertTrue(re.search(r"(?i)socket proxy", readme), "SEC-1: recommend a socket proxy")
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
