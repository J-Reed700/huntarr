"""``proc_registry.run_group`` owns a child's process group (INT-proc 1, ledger
D-5). The child runs in its own session, so its own children (yt-dlp's ffmpeg)
share its group. A timeout, Ctrl-C (KeyboardInterrupt) or SIGTERM (SystemExit)
kills that whole group before the exception propagates, and the child stays
registered until its exit status is collected, so the PID-1 reaper never takes
it."""
from __future__ import annotations

import ast
import contextlib
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import music_scout
from music_scout.infra import proc_registry
from tests.support.processes import gone

_SPAWN_OR_SIGNAL = {
    ("os", "kill"), ("os", "killpg"), ("os", "fork"), ("os", "posix_spawn"),
    ("subprocess", "Popen"), ("subprocess", "run"), ("subprocess", "call"),
    ("subprocess", "check_call"), ("subprocess", "check_output"),
}

# Starts a grandchild (as yt-dlp starts ffmpeg), publishes its pid, then waits
# for it.
_WITH_GRANDCHILD = 'sleep 30 & echo $! > "$1.tmp" && mv "$1.tmp" "$1"; wait'
# The same, but the child exits at once and leaves its own child running.
_LEAVES_GRANDCHILD = 'sleep 30 </dev/null >/dev/null 2>&1 & echo $! > "$1.tmp" && mv "$1.tmp" "$1"'
_POPEN = subprocess.Popen  # the real class: RunGroupTests spies on the name


def _kill_if_alive(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)


class _SignalWhenStarted:
    """Sends *signum* to the main thread once the grandchild's pid is published,
    unless the run has already ended: no signal outlives the test."""

    def __init__(self, pid_file: Path, signum: int) -> None:
        self._pid_file, self._signum = pid_file, signum
        self._lock = threading.Lock()
        self._over = False
        self._main = threading.get_ident()  # built on the main thread
        self._thread = threading.Thread(target=self._fire, daemon=True)

    def _fire(self) -> None:
        end = time.monotonic() + 10
        while not self._pid_file.exists() and time.monotonic() < end:
            time.sleep(0.01)
        with self._lock:
            if not self._over:
                signal.pthread_kill(self._main, self._signum)

    def __enter__(self) -> None:
        self._thread.start()

    def __exit__(self, *_exc: object) -> None:
        with self._lock:
            self._over = True
        self._thread.join()


@unittest.skipUnless(threading.current_thread() is threading.main_thread(), "signals reach the main thread only")
class RunGroupTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.pid_file = Path(tmp.name) / "grandchild"
        self.spawned: list[subprocess.Popen] = []
        real_popen = subprocess.Popen

        def spy(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            self.spawned.append(proc)
            return proc

        patcher = mock.patch("subprocess.Popen", side_effect=spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        for signum, handler in ((signal.SIGINT, signal.default_int_handler), (signal.SIGTERM, self._stray_sigterm)):
            self.addCleanup(signal.signal, signum, signal.signal(signum, handler))

    @staticmethod
    def _stray_sigterm(_signum: int, _frame: object) -> None:
        raise AssertionError("SIGTERM reached the test's own handler: run_group did not take it")

    def _run(self, *, timeout: float) -> subprocess.CompletedProcess:
        return proc_registry.run_group(
            ["sh", "-c", _WITH_GRANDCHILD, "sh", str(self.pid_file)],
            timeout=timeout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def _assert_group_killed_and_child_collected(self) -> None:
        self.assertEqual(len(self.spawned), 1, self.spawned)
        proc = self.spawned[0]
        self.assertIsNotNone(proc.returncode, "INT-proc 1: the child was released before its exit status was collected")
        with proc_registry.held() as tracked:
            self.assertNotIn(proc, tracked.values(), "INT-proc 1: the child stayed registered")
        self.assertTrue(self.pid_file.exists(), "the child never started its own child")
        self.assertTrue(gone(int(self.pid_file.read_text())), "INT-proc 1: the child's own child survived")

    def test_a_timeout_kills_the_whole_group(self) -> None:
        """INT-proc 1: a child that outlives its timeout is killed with every
        process of its group; TimeoutExpired propagates."""
        with self.assertRaises(subprocess.TimeoutExpired):
            self._run(timeout=0.5)
        self._assert_group_killed_and_child_collected()

    def test_ctrl_c_kills_the_whole_group(self) -> None:
        """INT-proc 1: KeyboardInterrupt while the child runs kills its group,
        and the child is collected before it is released."""
        with _SignalWhenStarted(self.pid_file, signal.SIGINT), self.assertRaises(KeyboardInterrupt):
            self._run(timeout=30)
        self._assert_group_killed_and_child_collected()

    def test_sigterm_kills_the_whole_group_as_system_exit(self) -> None:
        """INT-proc 1: SIGTERM (a job cancel, the scheduler's deadline) never
        reaches a child in its own session, so while one runs it becomes
        SystemExit, which kills the group; the earlier handler is back after."""
        previous = signal.getsignal(signal.SIGTERM)
        with _SignalWhenStarted(self.pid_file, signal.SIGTERM), self.assertRaises(SystemExit) as raised:
            self._run(timeout=30)
        self.assertEqual(raised.exception.code, 128 + signal.SIGTERM)
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)
        self._assert_group_killed_and_child_collected()

    def test_an_interrupt_after_the_reap_still_kills_the_group(self) -> None:
        """A reaped child's group outlives it while any member lives, and that
        member keeps the PGID reserved. So an interrupt that lands after
        communicate() reaped the child still kills the group, and its own child
        (yt-dlp's ffmpeg) does not survive it."""
        real_communicate = _POPEN.communicate

        def communicate(proc, *args, **kwargs):
            real_communicate(proc, *args, **kwargs)
            assert proc.returncode is not None, "the child was not reaped"
            raise KeyboardInterrupt

        with mock.patch.object(_POPEN, "communicate", communicate), self.assertRaises(KeyboardInterrupt):
            proc_registry.run_group(
                ["sh", "-c", _LEAVES_GRANDCHILD, "sh", str(self.pid_file)],
                timeout=30,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        grandchild = int(self.pid_file.read_text())
        self.addCleanup(_kill_if_alive, grandchild)
        self.assertTrue(gone(grandchild), "the reaped child's own child survived the interrupt")

    def test_a_finished_child_returns_its_output(self) -> None:
        """INT-proc 1: a child that exits by itself is collected, released and
        its output returned."""
        out = proc_registry.run_group(
            ["sh", "-c", "echo out; echo err >&2; exit 3"],
            timeout=30,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual((out.returncode, out.stdout, out.stderr), (3, "out\n", "err\n"))
        (proc,) = self.spawned
        with proc_registry.held() as tracked:
            self.assertNotIn(proc, tracked.values(), "INT-proc 1: the child stayed registered")


class OneOwnerTests(unittest.TestCase):
    def test_only_proc_registry_spawns_or_signals_a_process(self) -> None:
        """INT-proc 1: every child is spawned, put in its own session and
        signalled through proc_registry. ``data/removal/library_remove.py``
        runs inside the beets container and is exempt."""
        package = Path(music_scout.__file__).parent
        offending = []
        for path in sorted(package.rglob("*.py")):
            rel = path.relative_to(package)
            if rel == Path("data/removal/library_remove.py") or path == Path(proc_registry.__file__):
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                        and (func.value.id, func.attr) in _SPAWN_OR_SIGNAL):
                    offending.append(f"{rel}:{node.lineno} {func.value.id}.{func.attr}()")
                offending += [f"{rel}:{node.lineno} {kw.arg}=" for kw in node.keywords
                              if kw.arg in ("start_new_session", "process_group", "preexec_fn")]
        self.assertEqual(offending, [], "INT-proc 1: process handling outside proc_registry")


@unittest.skipUnless(sys.platform.startswith("linux"), "parent-death signals are Linux-only")
class DieWithParentTests(unittest.TestCase):
    def test_a_threaded_process_sets_no_pre_exec_hook(self) -> None:
        """INT-proc 1: a pre-exec hook runs Python in the forked child, where a
        lock another thread held at the fork stays held, so a child asked to
        die with its parent gets one only while this process runs a single
        thread. Otherwise it goes without, with a warning, and relies on the
        group kill."""
        release = threading.Event()
        other = threading.Thread(target=release.wait, daemon=True)
        other.start()
        self.addCleanup(other.join)
        self.addCleanup(release.set)
        spawned: list[dict] = []
        real_popen = subprocess.Popen

        def spy(*args, **kwargs):
            spawned.append(kwargs)
            return real_popen(*args, **kwargs)

        with mock.patch("subprocess.Popen", side_effect=spy), \
                self.assertLogs("music_scout.proc_registry", "WARNING") as logs:
            out = proc_registry.run_group(["sh", "-c", "exit 0"], timeout=30, die_with_parent=True)
        self.assertEqual(out.returncode, 0)
        self.assertIsNone(spawned[0].get("preexec_fn"), "INT-proc 1: a threaded process ran a pre-exec hook")
        self.assertIn("will not die with this process", logs.output[0])


if __name__ == "__main__":
    unittest.main()
