"""SEC-1: the image runs music-scout unprivileged by default (PUID/PGID), and the docs stop calling
the Docker socket "read-only".

The entrypoint and the operator CLI wrapper are exercised for real against fixture
``/etc/passwd``, ``/etc/group``, ``/proc/self/status`` and ``/proc/self/mountinfo`` files: the
privileged tools they call (``id``, ``su-exec``, ``sed``, ``stat``, ``addgroup``, ``chown``,
``python3``) and ``awk`` are shims on ``PATH`` that read and edit those fixtures instead of the
host's, and record each call, so the root code paths run on any host without touching it and
with no test hook in the scripts. ``find`` and ``realpath`` are the host's own behind shims:
``find`` records its arguments and walks only inside the fixture, so the state-dir walk runs for
real and only its ``chown`` is recorded; ``realpath`` keeps a leading ``//`` as musl's does.
The shell is ``_SH``, read at call time, so the module can be run under another shell (dash).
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
CLI_WRAPPER = REPO_ROOT / "docker" / "music-scout-cli.sh"
_SH = shutil.which("sh")
_REAL_AWK = shutil.which("awk")
_REAL_SED = shutil.which("sed")
_REAL_FIND = shutil.which("find")
_REAL_REALPATH = shutil.which("realpath")

# Alpine-like accounts: root belongs to a few system groups (Docker passes those on as
# supplementary groups of a root container), and gid 999 exists as "ping".
_FIXTURE_PASSWD = """\
root:x:0:0:root:/root:/bin/sh
guest:x:405:100:guest:/dev/null:/sbin/nologin
music-scout:x:1000:1000:Linux User,,,:{home}:/sbin/nologin
"""
_FIXTURE_GROUP = """\
root:x:0:root
bin:x:1:root,bin,daemon
disk:x:6:root,adm
wheel:x:10:root
users:x:100:games
ping:x:999:
music-scout:x:1000:music-scout
"""
# The kernel's supplementary list (/proc/self/status `Groups:`) of a root container with no
# group_add, as Docker builds it: root's primary gid, then every fixture group listing root.
_ROOT_GROUPS = "0 0 1 6 10"

_RECORD = 'printf "%s\\n" "$(basename "$0") $*" >> "$SHIM_LOG"\n'
# Tab-separated, so paths with spaces can be read back.
_RECORD_ARGV = '{ printf "%s" "$(basename "$0")"; printf "\\t%s" "$@"; echo; } >> "$SHIM_LOG"\n'
_FIXTURE_ARGS = (  # rewrite /etc/<file> and /proc/<file> arguments to the fixture directories
    'for a; do shift; case "$a" in /etc/*) a="$FAKE_ETC/${a#/etc/}" ;; /proc/*) a="$FAKE_PROC/${a#/proc/}" ;; esac\n'
    'set -- "$@" "$a"; done\n'
)
_SHIMS = {
    # `id -u` / `id -G`: the entrypoint's own process (busybox `id -G`: the egid 0, then the
    # kernel's list without any 0); `id -u|-g|-G USER`: the fixture accounts.
    "id": _RECORD + """\
if [ "$#" = 1 ]; then
    case "$1" in
        -u) echo "$FAKE_UID" ;;
        -G) "$REAL_AWK" '$1 == "Groups:" { out = "0"; for (i = 2; i <= NF; i++) if ($i != 0) out = out " " $i; print out }' \\
                "$FAKE_PROC/self/status" ;;
    esac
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
    # `sed -i EXPR FILE` on a fixture file (portable across BSD/GNU sed); fails like busybox
    # on a read-only /etc.
    "sed": _RECORD + _FIXTURE_ARGS + """\
[ "$1" = "-i" ] || exec "$REAL_SED" "$@"
[ -z "$FAKE_ETC_READONLY" ] || { echo "sed: can't create temp file '$3XXXXXX': Read-only file system" >&2; exit 1; }
"$REAL_SED" -e "$2" "$3" > "$3.new" && mv "$3.new" "$3"
""",
    "awk": _FIXTURE_ARGS + 'exec "$REAL_AWK" "$@"\n',
    # `stat -c FMT SOCKET`: the socket's group and mode come from FAKE_SOCK_GID / FAKE_SOCK_PERM.
    "stat": _RECORD + """\
printf '%s\\n' "$2" | "$REAL_SED" -e "s/%g/$FAKE_SOCK_GID/g" -e "s/%A/$FAKE_SOCK_PERM/g"
""",
    # The host's realpath, keeping a leading // as busybox (musl) does: "//home/.." gives "//".
    "realpath": """\
out="$("$REAL_REALPATH" "$@")" || exit
case "$1" in ///*) ;; //*) out="/$out" ;; esac
printf '%s\\n' "$out"
""",
    # The host's find, refusing any walk that does not start inside the fixture.
    "find": _RECORD_ARGV + """\
case "$("$REAL_REALPATH" "$1" 2>/dev/null)" in "$FIXTURE_ROOT"/*) exec "$REAL_FIND" "$@" ;; esac
echo "find: not walking $1, which is outside the test fixture" >&2
exit 1
""",
    "su-exec": _RECORD + 'shift\nexec "$@"\n',
    "chown": _RECORD_ARGV,
    "python3": _RECORD,
}


def _mountinfo(mounts: tuple[Path, ...]) -> str:
    """/proc/self/mountinfo with the root filesystem and MOUNTS, escaped as the kernel does."""
    def escape(path: Path) -> str:
        text = str(path).replace("\\", "\\134").replace(" ", "\\040")
        return text.replace("\t", "\\011").replace("\n", "\\012")

    lines = ["21 1 0:31 / / rw,relatime - overlay overlay rw"]
    lines += [f"{30 + i} 21 8:1 /v{i} {escape(m)} rw,relatime - ext4 /dev/sda1 rw" for i, m in enumerate(mounts)]
    return "\n".join(lines) + "\n"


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
        self.assertEqual(cmd, [["python3", "-m", "music_scout.scheduler"]], "SEC-1: the scheduler is the CMD the entrypoint execs")

    def test_su_exec_installed_and_ids_declared(self) -> None:
        instr = _dockerfile_instructions()
        runs = " ".join(rest for word, rest in instr if word == "RUN")
        envs = " ".join(rest for word, rest in instr if word == "ENV")
        self.assertRegex(runs, r"apk add[^&]*\bsu-exec\b", "SEC-1: su-exec must be installed")
        self.assertRegex(envs, r"\bPUID=\d+", "SEC-1: PUID default must be declared")
        self.assertRegex(envs, r"\bPGID=\d+", "SEC-1: PGID default must be declared")
        self.assertNotIn(("USER", "root"), instr)

    def test_app_account_home_is_its_own_directory(self) -> None:
        """R3-6: the entrypoint hands music-scout's home to PUID:PGID, so it must be a directory of
        its own; the entrypoint refuses / or anything else that is not one."""
        runs = " ".join(rest for word, rest in _dockerfile_instructions() if word == "RUN")
        self.assertRegex(runs, r"adduser [^&]*-h /home/music-scout ", "R3-6: music-scout's home must be /home/music-scout")

    def test_operator_cli_wrapper_is_the_shipped_script(self) -> None:
        copies = " ".join(rest for word, rest in _dockerfile_instructions() if word == "COPY")
        self.assertIn("docker/music-scout-cli.sh /usr/local/bin/music-scout", copies, "SEC-1: `music-scout` CLI must drop root too")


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
        self.assertRegex(text, r'(?m)^\s*exec su-exec music-scout "\$@"\s*$', "SEC-1: must exec su-exec (app stays PID 1)")
        self.assertNotRegex(text, r"chown\s+(-\w*\s+)*-\w*R", "SEC-1: no recursive chown (could reach the library)")

    @unittest.skipIf(_SH is None, "no POSIX sh on this host")
    def test_shell_syntax(self) -> None:
        for script in (ENTRYPOINT, CLI_WRAPPER):
            with self.subTest(script=script.name):
                self.assertTrue(script.is_file(), f"SEC-1: {script.relative_to(REPO_ROOT)} is missing")
                res = subprocess.run([_SH, "-n", str(script)], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, res.stderr)


@unittest.skipIf(
    None in (_SH, _REAL_AWK, _REAL_SED, _REAL_FIND, _REAL_REALPATH),
    "needs POSIX sh, awk, sed, find and realpath on this host",
)
class EntrypointBehaviourTests(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(ENTRYPOINT.is_file(), "SEC-1: docker/entrypoint.sh is missing")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Canonical, as the entrypoint's walks are (macOS keeps temp dirs behind /var -> /private/var).
        self.root = root = Path(self.tmp.name).resolve()
        self.bin = root / "bin"
        self.bin.mkdir()
        for name, body in _SHIMS.items():
            shim = self.bin / name
            shim.write_text(f"#!{_SH}\n{body}", encoding="utf-8")
            shim.chmod(0o755)
        self.etc = root / "etc"
        self.etc.mkdir()
        self.proc = root / "proc"
        (self.proc / "self").mkdir(parents=True)
        self.home = root / "home"
        self.home.mkdir()
        self._set_home(str(self.home))
        (self.etc / "group").write_text(_FIXTURE_GROUP, encoding="utf-8")
        self.log = root / "shim.log"
        self.state = root / "state"
        self.music = root / "music"
        self.beets_dir = root / "beets"
        self.sock = root / "docker.sock"

    def _set_home(self, home: str) -> None:
        (self.etc / "passwd").write_text(_FIXTURE_PASSWD.format(home=home), encoding="utf-8")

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
        mounts: tuple[Path, ...] | None = (),
        script: Path = ENTRYPOINT,
        argv: tuple[str, ...] | None = None,
    ):
        """Run SCRIPT as a container start would. GROUPS is the kernel's supplementary list and
        MOUNTS the mount points besides / (None: no /proc/self/mountinfo)."""
        if argv is None:
            argv = (_SH, "-c", 'echo "app pid $$"')
        if with_socket:
            self._mount_socket()
        self.log.unlink(missing_ok=True)
        (self.proc / "self" / "status").write_text(f"Name:\tsh\nGroups:\t{groups} \n", encoding="utf-8")
        mountinfo = self.proc / "self" / "mountinfo"
        if mounts is None:
            mountinfo.unlink(missing_ok=True)
        else:
            mountinfo.write_text(_mountinfo(mounts), encoding="utf-8")
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "SHIM_LOG": str(self.log),
            "FAKE_ETC": str(self.etc),
            "FAKE_PROC": str(self.proc),
            "FIXTURE_ROOT": str(self.root),
            "REAL_AWK": _REAL_AWK,
            "REAL_SED": _REAL_SED,
            "REAL_FIND": _REAL_FIND,
            "REAL_REALPATH": _REAL_REALPATH,
            "FAKE_UID": uid,
            "FAKE_SOCK_GID": sock_gid,
            "FAKE_SOCK_PERM": sock_perm,
            "FAKE_ETC_READONLY": "1" if etc_readonly else "",
            "PUID": puid,
            "PGID": pgid,
            "MUSIC_SCOUT_STATE_DIR": str(self.state),
            "MUSIC_SCOUT_MUSIC_ROOT": str(self.music),
            "MUSIC_SCOUT_BEETS_DB": str(self.beets_dir / "musiclibrary.db"),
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

    @staticmethod
    def _argvs(calls: list[str], tool: str) -> list[list[str]]:
        """The arguments of each recorded call to TOOL (find, chown)."""
        return [c.split("\t")[1:] for c in calls if c.startswith(tool + "\t")]

    def _chowned(self, calls: list[str]) -> set[str]:
        return {path for args in self._argvs(calls, "chown") for path in args[2:]}

    def test_root_start_drops_to_the_app_account_and_keeps_the_pid(self) -> None:
        proc, out, err, calls = self._run()
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(out.strip(), f"app pid {proc.pid}", "SEC-1: the app must replace the entrypoint (PID 1)")
        self.assertEqual(calls[-1], f"su-exec music-scout {_SH} -c echo \"app pid $$\"", "SEC-1: last step drops to music-scout")
        self.assertTrue(self.state.is_dir(), "the state dir is created for the unprivileged app")

    def test_puid_and_pgid_renumber_the_app_account(self) -> None:
        proc, _out, err, _calls = self._run(puid="1234", pgid="1234", with_socket=False)
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("music-scout:x:1234:1234:Linux User", (self.etc / "passwd").read_text(encoding="utf-8"))
        self.assertIn("music-scout:x:1234:music-scout", (self.etc / "group").read_text(encoding="utf-8"))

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
        # Files are already the PUID's but not the PGID's: only `! -group` sends them to chown.
        puid, pgid = str(os.getuid()), str(os.getgid() + 1)
        proc, _out, err, calls = self._run(puid=puid, pgid=pgid, with_socket=False)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(
            [args[:2] for args in self._argvs(calls, "find")], [[str(self.state), "-xdev"], [str(self.home), "-xdev"]],
            "R3-1: each walk stays on its own filesystem (-xdev)",
        )
        chowns = self._argvs(calls, "chown")
        self.assertTrue(chowns, "R3-3: a PGID change alone must reach chown: " + err)
        for args in chowns:
            self.assertEqual(args[:2], ["-h", f"{puid}:{pgid}"], "N2-5: chown must not follow links")
        expected = {str(self.state), str(self.state / "file"), str(self.state / "link"), str(self.home)}
        self.assertEqual(self._chowned(calls), expected, "N2-5: the walk must skip the library and not follow the link")

    def test_nested_mounts_are_not_chowned(self) -> None:
        """R3-1: bind mounts and volumes from the host's own filesystem share its st_dev, so -xdev
        walks into them; the mount table keeps the walk out of every mount below the state dir,
        whatever its name."""
        names = ("sub", "my mount", "odd [1]*?\\name\twith tab", "new\nline")
        mounts = tuple(self.state / name for name in names)
        for mount in mounts:
            (mount / "deep").mkdir(parents=True)
            (mount / "deep" / "f").write_text("x", encoding="utf-8")
        (self.state / "subdir").mkdir()  # a sibling that shares the mount's prefix
        (self.state / "subdir" / "f").write_text("x", encoding="utf-8")
        beside = self.root / "state2" / "x"  # below a sibling of the state dir itself
        puid, pgid = str(os.getuid() + 1), str(os.getgid() + 1)
        proc, _out, err, calls = self._run(
            puid=puid, pgid=pgid, with_socket=False, mounts=(*mounts, mounts[0], beside)
        )
        self.assertEqual(proc.returncode, 0, err)
        expected = {str(self.state), str(self.state / "subdir"), str(self.state / "subdir" / "f"), str(self.home)}
        self.assertEqual(self._chowned(calls), expected, "R3-1: nothing under a nested mount is chowned")
        for mount in mounts:
            with self.subTest(mount=mount.name):
                shown = str(mount).replace("\n", "\\012")
                self.assertEqual(
                    err.count(f"not chowning nested mount {shown}; chown it on the host"), 1,
                    "R3-1: each skipped mount is logged once",
                )
        self.assertNotIn(str(beside), err, "R3-1: only mounts strictly below the walked directory")

    def test_library_in_a_state_dir_reached_through_a_link_is_not_chowned(self) -> None:
        """R4-1: the walk runs on the canonical state dir, so the library is pruned by its canonical
        path, quoted as a find pattern ([1] would match "1"). A mount whose path holds the state
        dir's further along is not below it."""
        library = self.state / "music[1]"
        (library / "album").mkdir(parents=True)
        (library / "album" / "x.flac").write_text("x", encoding="utf-8")
        (self.state / "file").write_text("x", encoding="utf-8")
        state, link = self.state, self.root / "statelink"
        link.symlink_to(state)
        self.state, self.music = link, link / library.name
        elsewhere = Path("/elsewhere", *state.parts[1:], "x")
        puid, pgid = str(os.getuid() + 1), str(os.getgid() + 1)
        proc, _out, err, calls = self._run(puid=puid, pgid=pgid, with_socket=False, mounts=(elsewhere,))
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(
            self._chowned(calls), {str(state), str(state / "file"), str(self.home)},
            "R4-1: nothing in the library is chowned, however the state dir is reached",
        )
        self.assertNotIn(str(elsewhere), err, "R4-1: only a mount whose path starts with the state dir's is nested")

    def test_missing_mountinfo_still_walks_the_state_dir(self) -> None:
        """R3-1: without a mount table the walk runs as before; the log says it was missing."""
        self.state.mkdir()
        (self.state / "file").write_text("x", encoding="utf-8")
        puid, pgid = str(os.getuid() + 1), str(os.getgid() + 1)
        proc, _out, err, calls = self._run(puid=puid, pgid=pgid, with_socket=False, mounts=None)
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("mountinfo", err, "R3-1: a walk without the mount table must not go unnoticed")
        self.assertEqual(
            self._chowned(calls), {str(self.state), str(self.state / "file"), str(self.home)},
            "R3-1: a missing mount table must not stop the walk",
        )

    def test_home_that_is_not_a_directory_of_its_own_is_not_walked(self) -> None:
        """R3-6: a home of / (or anything resolving to it) would chown the whole root filesystem.
        The `..` case climbs from the fixture: on macOS /home/.. resolves to /System/Volumes/Data."""
        up_to_root = str(self.root) + "/.." * (len(self.root.parts) - 1)
        for home in ("/", "//", "/.", "//.", up_to_root, "/" + up_to_root, "", "home", str(self.root / "missing")):
            with self.subTest(home=home):
                self._set_home(home)
                proc, _out, err, calls = self._run(with_socket=False)
                self.assertEqual(proc.returncode, 0, err)
                self.assertEqual(
                    [args[0] for args in self._argvs(calls, "find")], [str(self.state)],
                    "R3-6: only the state dir may be walked",
                )
                self.assertIn(f"WARNING: music-scout has no usable home ({home})", err, "R3-6: say why")

    def test_state_dir_of_root_is_not_walked(self) -> None:
        """R3-6: the same check guards MUSIC_SCOUT_STATE_DIR."""
        self.state = Path("/")
        proc, _out, err, calls = self._run(with_socket=False)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual([args[0] for args in self._argvs(calls, "find")], [str(self.home)], "R3-6: / is never walked")
        self.assertIn("WARNING: the state directory (/) is not an absolute path to a directory other than /", err)

    def test_socket_group_is_created_and_joined_when_no_group_has_its_gid(self) -> None:
        proc, _out, err, calls = self._run(sock_gid="48151")
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(
            self._addgroups(calls), ["addgroup -S -g 48151 dockersock48151", "addgroup music-scout dockersock48151"]
        )
        self.assertEqual(self._group("dockersock48151"), ["music-scout"])

    def test_socket_group_is_joined_by_name_when_its_gid_exists(self) -> None:
        proc, _out, err, calls = self._run(sock_gid="999")
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(self._addgroups(calls), ["addgroup music-scout ping"], "G-6: reuse the existing group")
        self.assertEqual(self._group("ping"), ["music-scout"])

    def test_socket_owned_by_the_app_group_needs_no_change(self) -> None:
        proc, _out, err, calls = self._run(sock_gid="1000")
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(self._addgroups(calls), [], "G-6: music-scout's own group is already its primary group")

    def test_group_writable_socket_owned_by_gid_0_is_joined_with_a_warning(self) -> None:
        """R2-2: a root:root 0660 socket already makes group root root-equivalent, so refusing
        to join buys nothing; join, and say so."""
        proc, _out, err, calls = self._run(sock_gid="0")
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(self._addgroups(calls), ["addgroup music-scout root"], "R2-2: join the socket's group")
        self.assertEqual(self._group("root"), ["root", "music-scout"])
        self.assertIn(f"WARNING: music-scout joins group root (gid 0) for Docker access ({self.sock} belongs to it)", err)
        self.assertNotIn("stays off", err)

    def test_pgid_0_already_reaches_a_gid_0_socket(self) -> None:
        """N2-2: with PGID=0 a group-writable gid-0 socket works as is; do not claim it is off."""
        proc, _out, err, calls = self._run(pgid="0", sock_gid="0")
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(self._addgroups(calls), [])
        self.assertNotIn("stays off", err, "N2-2: music-scout can use this socket")
        self.assertNotIn("joins group root", err, "R3-3: music-scout's primary group is already root; it joins nothing")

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
        music-scout joins them itself; root's own system groups and gid 0 are not passed on."""
        proc, _out, err, calls = self._run(groups=f"{_ROOT_GROUPS} 999 1000 2000", with_socket=False)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(
            self._addgroups(calls),
            ["addgroup music-scout ping", "addgroup -S -g 2000 extra2000", "addgroup music-scout extra2000"],
            "G-5: group_add gids 999 and 2000 must be music-scout's after the drop",
        )
        for name in ("root", "bin", "disk", "wheel"):
            with self.subTest(group=name):
                self.assertNotIn("music-scout", self._group(name) or [], f"G-5: root's {name} group is not passed on")

    def test_default_start_is_quiet(self) -> None:
        """R3-7: nothing to report on a default start, root's own groups included."""
        proc, _out, err, _calls = self._run()
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(err, "", "R3-7: a default start logs nothing")

    def test_group_add_gid_root_already_has_is_passed_on(self) -> None:
        """R3-7: Docker lists a group_add gid that root already has once more than root's own
        groups do; that repeat is the group_add one."""
        proc, _out, err, calls = self._run(groups=f"{_ROOT_GROUPS} 10", with_socket=False)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(self._addgroups(calls), ["addgroup music-scout wheel"], "R3-7: group_add 10 is music-scout's too")
        for name in ("root", "bin", "disk"):
            with self.subTest(group=name):
                self.assertNotIn("music-scout", self._group(name) or [], f"R3-7: root's {name} group is not passed on")
        self.assertEqual(err, "")

    def test_group_add_gid_0_joins_root_with_a_warning(self) -> None:
        """R3-7: a third 0 (primary gid, root's membership, group_add) is a compose
        `group_add: ["0"]`: pass it on, never silently. busybox `id -G` would hide it."""
        proc, _out, err, calls = self._run(groups=f"0 {_ROOT_GROUPS}", with_socket=False)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(self._addgroups(calls), ["addgroup music-scout root"], "R3-7: group_add 0 is music-scout's too")
        self.assertIn(
            "WARNING: music-scout joins group root (gid 0) because the container gave it to root (compose group_add or user:)",
            err, "R4-2: the log cannot know which of the two gave it",
        )

    def test_group_naming_root_twice_is_still_one_of_roots_groups(self) -> None:
        """R4-2: Docker gives root each image group that lists it once, however often the member
        list names root, so a group_add gid among them is still the one repeat."""
        group = self.etc / "group"
        group.write_text(_FIXTURE_GROUP.replace("disk:x:6:root,adm", "disk:x:6:root,root,adm"), encoding="utf-8")
        self.assertEqual(self._group("disk"), ["root", "root", "adm"])
        for groups, joined in ((_ROOT_GROUPS, []), (f"{_ROOT_GROUPS} 6", ["addgroup music-scout disk"])):
            with self.subTest(groups=groups):
                proc, _out, err, calls = self._run(groups=groups, with_socket=False)
                self.assertEqual(proc.returncode, 0, err)
                self.assertEqual(self._addgroups(calls), joined, "R4-2: group_add 6 is music-scout's, root's own 6 is not")

    def test_user_with_a_group_gives_root_no_image_groups(self) -> None:
        """R4-2: for compose `user: "0:2000"` with `group_add: ["10"]` Docker gives root 10 and 2000
        only. 2000 is passed on; 10, among root's image groups, cannot be told apart and is
        dropped, as the README says."""
        proc, _out, err, calls = self._run(groups="10 2000", with_socket=False)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(
            self._addgroups(calls), ["addgroup -S -g 2000 extra2000", "addgroup music-scout extra2000"],
            "R4-2: the documented user: \"0:G\" behaviour",
        )

    def test_renumbering_on_a_read_only_root_filesystem_stops_with_a_reason(self) -> None:
        """R3-5: sed cannot rewrite a read-only /etc; say what to do instead of dying with
        sed's own message."""
        proc, out, err, calls = self._run(puid="1234", pgid="1234", etc_readonly=True, with_socket=False)
        self.assertEqual(proc.returncode, 1, err)
        self.assertEqual(out, "")
        self.assertIn(
            "cannot give music-scout 1234:1234: /etc is read-only; use compose user: instead (see README)", err,
            "R3-5: the entrypoint must explain the failure",
        )
        self.assertFalse([c for c in calls if c.startswith("su-exec ")])
        self.assertEqual(_FIXTURE_GROUP, (self.etc / "group").read_text(encoding="utf-8"))

    def test_read_only_root_filesystem_still_starts(self) -> None:
        """N2-6: with `read_only: true` addgroup cannot write /etc/group; under `set -e` that
        used to stop the container. Joining is best effort: warn and start."""
        proc, out, err, calls = self._run(groups=f"{_ROOT_GROUPS} 2000", sock_gid="999", etc_readonly=True)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(out.strip(), f"app pid {proc.pid}", "N2-6: the app must still start")
        self.assertTrue(self._addgroups(calls), "the joins were attempted")
        for gid in ("999", "2000"):
            with self.subTest(gid=gid):
                self.assertIn(f"WARNING: cannot add music-scout to group {gid}", err)
        self.assertEqual(_FIXTURE_GROUP, (self.etc / "group").read_text(encoding="utf-8"))

    def test_restart_changes_nothing_twice(self) -> None:
        first = self._run(puid="1234", pgid="1234", groups=f"{_ROOT_GROUPS} 2000")
        self.assertEqual(first[0].returncode, 0, first[2])
        proc, _out, err, calls = self._run(puid="1234", pgid="1234", groups=f"{_ROOT_GROUPS} 2000")
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual([c for c in calls if c.startswith(("addgroup ", "sed "))], [])
        self.assertEqual(self._group("extra2000"), ["music-scout"])
        self.assertEqual(self._group("dockersock48151"), ["music-scout"])

    def test_ids_with_leading_zeros_refuse_to_start(self) -> None:
        """G-3: "00" is root but would pass the PUID=0 check unnoticed."""
        for puid, pgid in (("00", "1000"), ("01000", "1000"), ("1000", "00")):
            with self.subTest(puid=puid, pgid=pgid):
                proc, out, err, calls = self._run(puid=puid, pgid=pgid, with_socket=False)
                self.assertEqual(proc.returncode, 64, f"G-3: PUID={puid} PGID={pgid} must be refused")
                self.assertEqual(out, "")
                self.assertFalse([c for c in calls if c.startswith(("su-exec ", "sed "))], err)

    def test_pgid_zero_warns(self) -> None:
        """G-3: PGID=0 gives music-scout the root group; allowed, but never silently."""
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
        self.assertIn(f"su-exec music-scout test -w {self.beets_dir}", calls, "G-2: check as the app account")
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
        self.assertFalse([c for c in calls if c.startswith(("su-exec ", "chown\t", "find\t"))])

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
            ["su-exec music-scout python3 -m music_scout.cli health", "python3 -m music_scout.cli health"],
            "SEC-1: root `docker exec music-scout music-scout ...` must not write root-owned state",
        )

    def test_cli_keeps_the_caller_when_unprivileged_or_opted_out(self) -> None:
        for uid, puid in (("1000", "1000"), ("0", "0")):
            with self.subTest(uid=uid, puid=puid):
                proc, _out, err, calls = self._run(
                    uid=uid, puid=puid, script=CLI_WRAPPER, argv=("status",), with_socket=False
                )
                self.assertEqual(proc.returncode, 0, err)
                self.assertEqual([c for c in calls if not c.startswith("id ")], ["python3 -m music_scout.cli status"])


def _comment_blocks(text: str) -> list[str]:
    """Runs of consecutive ``#`` comment lines, each joined into one string."""
    blocks, run = [], []
    for line in [*text.splitlines(), ""]:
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
                self.assertIn(endpoint, readme, "SEC-1: list exactly the Docker API calls music-scout makes")


if __name__ == "__main__":
    unittest.main()
