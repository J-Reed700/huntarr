"""`music-scout user` never takes a password from argv (SEC-12, CLI part)."""
from __future__ import annotations

import io
import logging
import os
import tempfile
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from music_scout import cli
from music_scout.core.config import clear_config_cache
from music_scout.data.auth import Auth
from music_scout.infra.db import reset_schema_cache
from music_scout.infra.passwords import verify_password


class _Stdin(io.StringIO):
    def __init__(self, text: str, *, tty: bool) -> None:
        super().__init__(text)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


class CliPasswordInputTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_dir = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        clear_config_cache()
        reset_schema_cache()
        self.addCleanup(clear_config_cache)
        self.addCleanup(reset_schema_cache)
        self.addCleanup(self._restore_root_logger(logging.getLogger()))

    @staticmethod
    def _restore_root_logger(root: logging.Logger) -> Callable[[], None]:
        """Undo cli._setup_logging (handlers, level, configured flag)."""
        level, handlers = root.level, list(root.handlers)
        configured = getattr(root, "_music_scout_configured", None)

        def restore() -> None:
            for h in root.handlers:
                if h not in handlers:
                    h.close()
            root.handlers[:] = handlers
            root.setLevel(level)
            if configured is None:
                root.__dict__.pop("_music_scout_configured", None)
            else:
                root._music_scout_configured = configured

        return restore

    def _run(self, argv: list[str], stdin: _Stdin) -> int | str | None:
        out = io.StringIO()
        with (
            mock.patch("sys.stdin", stdin),
            redirect_stdout(out),
            redirect_stderr(out),
        ):
            try:
                return cli.main(argv)
            except SystemExit as exc:
                return exc.code

    def _pw_ok(self, username: str, password: str) -> bool:
        with Auth(self.state_dir / "music_scout.db") as a:
            row = a._conn.execute("SELECT pw FROM users WHERE username=?", (username,)).fetchone()
        return bool(row) and verify_password(password, row[0])

    def test_password_flag_on_argv_is_rejected(self) -> None:
        """SEC-12: `--password <secret>` is gone (argv is world-readable via ps//proc)."""
        rc = self._run(
            ["user", "add", "alice", "--role", "admin", "--password", "Passw0rd-argv"],
            _Stdin("", tty=False),
        )
        self.assertEqual(rc, 2, "SEC-12: --password on argv was accepted")
        self.assertFalse(self._pw_ok("alice", "Passw0rd-argv"))

    def test_non_tty_stdin_needs_explicit_password_stdin(self) -> None:
        """SEC-12: a piped password is only read with --password-stdin."""
        rc = self._run(["user", "add", "alice", "--role", "admin"], _Stdin("Passw0rd-piped\n", tty=False))
        self.assertEqual(rc, 2, "SEC-12: password silently read from non-tty stdin")
        self.assertFalse(self._pw_ok("alice", "Passw0rd-piped"))

    def test_password_stdin_for_add_and_passwd(self) -> None:
        """SEC-12: --password-stdin reads the first stdin line for add and passwd."""
        rc_add = self._run(
            ["user", "add", "alice", "--role", "admin", "--password-stdin"],
            _Stdin("Passw0rd-one\n", tty=False),
        )
        rc_pw = self._run(
            ["user", "passwd", "alice", "--password-stdin"], _Stdin("Passw0rd-two\n", tty=False)
        )
        self.assertEqual((rc_add, rc_pw), (0, 0), "SEC-12: --password-stdin unsupported")
        self.assertTrue(self._pw_ok("alice", "Passw0rd-two"))

    def test_password_stdin_strips_a_crlf_line_ending(self) -> None:
        """SEC-12: a CRLF-terminated line (Windows pipe) is read without its \\r."""
        rc = self._run(
            ["user", "add", "alice", "--role", "admin", "--password-stdin"],
            _Stdin("Passw0rd-crlf\r\n", tty=False),
        )
        self.assertEqual(rc, 0, "SEC-12: CRLF-terminated --password-stdin line refused")
        self.assertTrue(self._pw_ok("alice", "Passw0rd-crlf"))

    def test_tty_prompts_with_getpass_twice(self) -> None:
        """SEC-12: on a terminal the password comes from getpass (typed twice)."""
        with mock.patch("music_scout.cli.getpass.getpass", side_effect=["Passw0rd-tty", "Passw0rd-tty"]) as gp:
            rc = self._run(["user", "add", "alice", "--role", "admin"], _Stdin("", tty=True))
        self.assertEqual(rc, 0)
        self.assertEqual(gp.call_count, 2)
        self.assertTrue(self._pw_ok("alice", "Passw0rd-tty"))


if __name__ == "__main__":
    unittest.main()
