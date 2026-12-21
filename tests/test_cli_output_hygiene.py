"""CLI output hygiene: the daily log file (account names, services, library
paths and their errors) is private to the service user, a verbose run logs no
secret from a request URL, no log line quotes one (the CLI's and the
service's), and `music-scout user` reports password problems on stderr (R1 A-15,
A-25; G1, G5)."""
from __future__ import annotations

import datetime as dt
import http.server
import io
import logging
import os
import socket
import stat
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import requests
from urllib3.exceptions import HeaderParsingError, ProtocolError
from urllib3.util.retry import Retry

from music_scout import cli, scheduler
from music_scout.core.config import MusicScoutConfig, clear_config_cache
from music_scout.infra.db import reset_schema_cache
from music_scout.infra.http_client import HttpError, HttpSession

# The module, not its TestCase: a TestCase bound here would also run here.
from tests import test_cli_password_input as password_input
from tests.test_cli_password_input import _Stdin
from tests.test_proxy_error_text import _PROXY_ENV, _ip_literals_only


class _CliCase(unittest.TestCase):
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
        restore_root_logger = password_input.CliPasswordInputTests._restore_root_logger
        self._restore_logging = restore_root_logger(logging.getLogger())
        self.addCleanup(self._restore_logging)
        self.forget_logging()

    def forget_logging(self) -> None:
        """Undo cli._setup_logging, as a fresh process starts (whatever an
        earlier test left configured)."""
        self._restore_logging()
        logging.getLogger().__dict__.pop("_music_scout_configured", None)

    def _run(self, argv: list[str], stdin: _Stdin) -> tuple[object, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", stdin), redirect_stdout(out), redirect_stderr(err):
            try:
                rc = cli.main(argv)
            except SystemExit as exc:
                rc = exc.code
        return rc, out.getvalue(), err.getvalue()


class LogFilePrivateModeTests(_CliCase):
    def setUp(self) -> None:
        super().setUp()
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)

    def _list_users(self) -> None:
        rc, _out, err = self._run(["user", "list"], _Stdin("", tty=False))
        self.assertEqual(rc, 0, err)

    def _mode(self, day: dt.datetime) -> int:
        path = self.state_dir / "logs" / f"music_scout_{day:%Y%m%d}.log"
        return stat.S_IMODE(path.stat().st_mode)

    def test_new_log_file_is_created_private(self) -> None:
        """A-15: a fresh daily log file is 0600 under a 022 umask."""
        self._list_users()
        mode = self._mode(dt.datetime.now())
        self.assertEqual(mode, 0o600, f"A-15: log file created {mode:o}")

    def test_next_days_file_and_a_reopened_file_are_private(self) -> None:
        """A-15: a 0644 file is tightened when reopened, and the next day's file is 0600."""
        today, tomorrow = dt.datetime.now(), dt.datetime.now() + dt.timedelta(days=1)
        logs = self.state_dir / "logs"
        logs.mkdir(parents=True)
        existing = logs / f"music_scout_{today:%Y%m%d}.log"
        existing.write_text("old line\n")
        existing.chmod(0o644)
        self._list_users()
        self.assertEqual(self._mode(today), 0o600, "A-15: an existing 0644 log file was left 0644")
        self.assertTrue(existing.read_text().startswith("old line\n"), "the log must be appended to")

        self.forget_logging()  # as a restart the next day would
        clock = mock.Mock(wraps=dt.datetime)
        clock.now.return_value = tomorrow
        with mock.patch.object(cli, "datetime", clock):
            self._list_users()
        self.assertEqual(self._mode(tomorrow), 0o600, "A-15: the next day's log file is not private")

    def test_a_log_file_whose_mode_cannot_change_is_still_used(self) -> None:
        """A-15: a file whose mode may not change (EPERM: another user's, or a
        filesystem without modes) is still logged to, and stderr says that
        others can open it."""
        logs = self.state_dir / "logs"
        logs.mkdir(parents=True)
        existing = logs / f"music_scout_{dt.datetime.now():%Y%m%d}.log"
        existing.write_text("old line\n")
        existing.chmod(0o644)
        refused = PermissionError(1, "Operation not permitted")
        with mock.patch("music_scout.cli.os.fchmod", side_effect=refused):
            try:
                rc, _out, err = self._run(["user", "list"], _Stdin("", tty=False))
            except PermissionError as exc:
                self.fail(f"A-15: the CLI failed on a log file it may not chmod: {exc!r}")
        self.assertEqual(rc, 0, err)
        self.assertIn(
            f"{existing} stays open to other users", err, "A-15: a 0644 log file was kept without a word"
        )
        logging.getLogger("music_scout").warning("A-15 probe line")
        lines = existing.read_text().splitlines()
        self.assertEqual(lines[0], "old line")
        self.assertTrue(any("A-15 probe line" in ln for ln in lines), "A-15: the log file was not appended to")

    def test_a_closed_or_broken_stderr_does_not_stop_the_cli(self) -> None:
        """A-15 (F3): with stderr closed (or a broken pipe, or none at all), the
        warning about a log file that stays open to others is dropped, not
        written to stdout; the CLI still runs and logs to the file."""
        closed = io.StringIO()
        closed.close()
        broken = mock.Mock(spec=io.TextIOBase)
        broken.write.side_effect = BrokenPipeError(32, "Broken pipe")
        existing = self.state_dir / "logs" / f"music_scout_{dt.datetime.now():%Y%m%d}.log"
        existing.parent.mkdir(parents=True)
        for name, stderr in (("closed", closed), ("broken pipe", broken), ("absent", None)):
            with self.subTest(stderr=name):
                self.forget_logging()
                existing.write_text("old line\n")
                existing.chmod(0o644)
                out = io.StringIO()
                with (
                    mock.patch("music_scout.cli.os.fchmod", side_effect=PermissionError(1, "denied")) as fchmod,
                    mock.patch("sys.stdin", _Stdin("", tty=False)),
                    redirect_stdout(out),
                    redirect_stderr(stderr),
                ):
                    try:
                        rc = cli.main(["user", "list"])
                    except (ValueError, OSError) as exc:
                        self.fail(f"A-15 (F3): a {name} stderr stopped the CLI: {exc!r}")
                self.assertEqual(rc, 0)
                fchmod.assert_called()  # the warning's path was taken: the file stayed 0644
                self.assertEqual(stat.S_IMODE(existing.stat().st_mode), 0o644)
                if stderr is broken:
                    broken.write.assert_called()  # and the warning was attempted
                self.assertNotIn("stays open", out.getvalue(), "A-15 (F3): the warning went to stdout")
                logging.getLogger("music_scout").warning("A-15 probe line")
                lines = existing.read_text().splitlines()
                self.assertTrue(
                    any("A-15 probe line" in ln for ln in lines), "A-15 (F3): the log file was not appended to"
                )


class _Ok(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_args: object) -> None:
        pass


class VerboseLogTests(_CliCase):
    def test_a_verbose_run_logs_no_url_secrets(self) -> None:
        """G1: with -v the root logger takes DEBUG, where urllib3 names each
        request's path and query (Subsonic's t and s) and the host:port it
        connects to, which for a malformed proxy URL is its user name and
        password. Neither reaches the log file or stdout."""
        target = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Ok)
        threading.Thread(target=target.serve_forever, daemon=True).start()
        self.addCleanup(target.server_close)
        self.addCleanup(target.shutdown)
        urllib3_log = logging.getLogger("urllib3")
        self.addCleanup(urllib3_log.setLevel, urllib3_log.level)
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, dict.fromkeys(_PROXY_ENV, "")),
            mock.patch.object(socket, "getaddrinfo", side_effect=_ip_literals_only),
            redirect_stdout(out),
        ):
            cli._setup_logging(MusicScoutConfig.from_env(), verbose=True)
            with HttpSession(user_agent="music-scout-tests") as session:
                session.request(
                    "GET",
                    f"http://127.0.0.1:{target.server_address[1]}/rest/ping.view"
                    "?u=alice&t=TokEn5ecret&s=5altSecret",
                    retries=0,
                )
            with (
                HttpSession(user_agent="music-scout-tests", proxy="http://proxyuser:4321/zz@proxy.invalid:3128") as session,
                self.assertRaises(HttpError),
            ):
                session.request("GET", "http://lidarr:8686/api", retries=0, timeout=2)
            logging.getLogger("music_scout").debug("G1 probe line")
        for h in logging.getLogger().handlers:
            h.flush()
        logged = (self.state_dir / "logs" / f"music_scout_{dt.datetime.now():%Y%m%d}.log").read_text()
        self.assertIn("G1 probe line", logged, "the verbose run did not log at DEBUG")
        for where, text in (("log file", logged), ("stdout", out.getvalue())):
            leaked = [s for s in ("TokEn5ecret", "5altSecret", "proxyuser", "4321") if s in text]
            self.assertEqual(leaked, [], f"G1: a verbose run's {where} quotes {leaked}")


_SECRET_URL = "http://alice:s3cr3t@navidrome:4533/rest/ping.view?u=alice&t=TokEn5ecret&s=5altSecret"
# What urllib3 quotes as the request target when no proxy is in between.
_SECRET_TARGET = "/rest/ping.view?u=alice&t=TokEn5ecret&s=5altSecret"
_URL_SECRETS = ("alice", "s3cr3t", "TokEn5ecret", "5altSecret")


class _Stop(Exception):
    pass


class LogRedactionTests(_CliCase):
    """G5: urllib3 quotes whole URLs at INFO and WARNING (connection:643,
    connectionpool:874 through an HTTP proxy, poolmanager:507), or the bare
    request target without a proxy, and a traceback of a failed request
    quotes its path and query. The handlers reduce every URL in a record as
    error text does."""

    def _log_url_secrets(self) -> None:
        try:
            raise HeaderParsingError(defects=[], unparsed_data="x")
        except HeaderParsingError as hpe:
            logging.getLogger("urllib3.connection").warning(
                "Failed to parse headers (url=%s): %s", _SECRET_URL, hpe, exc_info=True
            )
        logging.getLogger("urllib3.connectionpool").warning(
            "Retrying (%r) after connection broken by '%r': %s",
            Retry(total=2),
            ProtocolError("Connection aborted."),
            _SECRET_URL,
        )
        logging.getLogger("urllib3.connectionpool").warning(
            "Retrying (%r) after connection broken by '%r': %s",
            Retry(total=1),
            ProtocolError("Connection aborted."),
            _SECRET_TARGET,
        )
        logging.getLogger("urllib3.poolmanager").info("Redirecting %s -> %s", _SECRET_URL, _SECRET_URL)
        try:
            raise requests.exceptions.ConnectionError(
                "HTTPConnectionPool(host='navidrome', port=4533): Max retries exceeded with"
                " url: /rest/ping.view?u=alice&t=TokEn5ecret&s=5altSecret"
            )
        except requests.exceptions.ConnectionError:
            logging.getLogger("music_scout.pipeline").exception("G5 traceback probe")
        for h in logging.getLogger().handlers:
            h.flush()

    def _assert_redacted(self, where: str, text: str) -> None:
        for line in ("Failed to parse headers", "Retrying (", "Redirecting", "G5 traceback probe"):
            self.assertIn(line, text, f"G5: the {where} lost a line")
        self.assertIn("http://navidrome:4533/…", text, f"G5: the {where} lost the URL's host")
        leaked = [s for s in _URL_SECRETS if s in text]
        self.assertEqual(leaked, [], f"G5: the {where} quotes {leaked}:\n{text}")

    def test_the_cli_logs_no_url_secrets(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            cli._setup_logging(MusicScoutConfig.from_env(), verbose=False)
            self._log_url_secrets()
        logged = (self.state_dir / "logs" / f"music_scout_{dt.datetime.now():%Y%m%d}.log").read_text()
        self._assert_redacted("log file", logged)
        self._assert_redacted("stdout", out.getvalue())

    def test_the_service_logs_no_url_secrets(self) -> None:
        logging.getLogger().handlers[:] = []  # a fresh process: basicConfig configures
        out = io.StringIO()
        with (
            redirect_stdout(out),
            mock.patch.object(scheduler.signal, "signal"),
            mock.patch.object(scheduler.MusicScoutConfig, "from_env", side_effect=_Stop),
        ):
            with self.assertRaises(_Stop):
                scheduler.run_forever()
            self._log_url_secrets()
        self._assert_redacted("service's stdout", out.getvalue())


class PasswordErrorStreamTests(_CliCase):
    def test_password_errors_go_to_stderr(self) -> None:
        """A-25: a policy error, mismatched prompts and a missing terminal print to stderr."""
        add = ["user", "add", "alice", "--role", "admin"]
        cases = (
            ([*add, "--password-stdin"], _Stdin("short\n", tty=False), []),
            (add, _Stdin("", tty=False), []),
            (add, _Stdin("", tty=True), ["Passw0rd-one", "Passw0rd-two"]),
        )
        for argv, stdin, prompts in cases:
            with self.subTest(argv=argv, tty=stdin.isatty()):
                with mock.patch("music_scout.cli.getpass.getpass", side_effect=prompts):
                    rc, out, err = self._run(argv, stdin)
                self.assertNotEqual(rc, 0)
                self.assertTrue(err.strip(), f"A-25: password error not on stderr (stdout: {out!r})")
                self.assertEqual(out, "", "A-25: the password error also went to stdout")


if __name__ == "__main__":
    unittest.main()
