"""Daemon startup when mpv cannot start, and the persisted daemon log (KAMP-788).

On Windows an MpvStartError used to escape _cmd_daemon, so the frozen app
showed PyInstaller's "Failed to execute script" traceback dialog and Electron
never learned why. The daemon now exits with a dedicated code and one marker
line on stderr that Electron turns into a readable dialog. Because the packaged
daemon's stderr was never persisted, the failing launches left no evidence, so
the daemon also writes a bounded log file in the state dir.
"""

from __future__ import annotations

import logging
import logging.handlers
import sys
from pathlib import Path
from typing import Iterator
from unittest.mock import MagicMock, patch

import pytest

from kamp_core.playback import MpvStartError
from kamp_daemon import __main__ as daemon_main


class TestStartPlaybackEngine:
    def test_returns_the_engine_when_mpv_starts(self) -> None:
        engine = MagicMock(name="engine")
        with patch("kamp_core.playback.MpvPlaybackEngine", return_value=engine) as cls:
            assert daemon_main._start_playback_engine("C:/mpv/mpv.exe") is engine
        cls.assert_called_once_with(mpv_bin="C:/mpv/mpv.exe")

    def test_mpv_start_failure_exits_with_the_dedicated_code(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with patch(
            "kamp_core.playback.MpvPlaybackEngine",
            side_effect=MpvStartError("pipe never appeared"),
        ):
            with pytest.raises(SystemExit) as exc:
                daemon_main._start_playback_engine("mpv")
        assert exc.value.code == daemon_main.EXIT_MPV_START
        assert daemon_main.EXIT_MPV_START == 78
        err = capsys.readouterr().err
        assert "KAMP_FATAL mpv_start: pipe never appeared\n" in err

    def test_marker_stays_on_one_line(self, capsys: pytest.CaptureFixture[str]) -> None:
        # Electron parses the marker line by line; a multi-line message (mpv
        # stderr is embedded in it) must not split the detail across lines.
        with patch(
            "kamp_core.playback.MpvPlaybackEngine",
            side_effect=MpvStartError("mpv exited: line one\nline two"),
        ):
            with pytest.raises(SystemExit):
                daemon_main._start_playback_engine("mpv")
        markers = [
            line
            for line in capsys.readouterr().err.splitlines()
            if line.startswith("KAMP_FATAL")
        ]
        assert markers == ["KAMP_FATAL mpv_start: mpv exited: line one line two"]

    def test_other_errors_are_not_swallowed(self) -> None:
        # Only a known mpv start failure gets the clean exit; anything else is
        # a bug and must keep its traceback.
        with patch(
            "kamp_core.playback.MpvPlaybackEngine", side_effect=ValueError("bug")
        ):
            with pytest.raises(ValueError):
                daemon_main._start_playback_engine("mpv")


@pytest.fixture
def root_logger_restored() -> Iterator[logging.Logger]:
    root = logging.getLogger()
    before = list(root.handlers)
    yield root
    for handler in list(root.handlers):
        if handler not in before:
            root.removeHandler(handler)
            handler.close()


class TestDaemonLogFile:
    def test_writes_log_records_under_the_state_dir(
        self, tmp_path: Path, root_logger_restored: logging.Logger
    ) -> None:
        handler = daemon_main._add_daemon_log_file(tmp_path)
        assert handler is not None
        logging.getLogger("kamp_core.playback").warning("mpv IPC ready after 0.07s")
        handler.flush()
        text = (tmp_path / "logs" / "daemon.log").read_text(encoding="utf-8")
        assert "mpv IPC ready after 0.07s" in text

    def test_is_bounded(
        self, tmp_path: Path, root_logger_restored: logging.Logger
    ) -> None:
        handler = daemon_main._add_daemon_log_file(tmp_path)
        assert isinstance(handler, logging.handlers.RotatingFileHandler)
        assert 0 < handler.maxBytes <= 2 * 1024 * 1024
        assert handler.backupCount >= 1

    def test_an_unwritable_state_dir_does_not_stop_the_daemon(
        self, tmp_path: Path, root_logger_restored: logging.Logger
    ) -> None:
        # A file where the logs directory should be makes mkdir fail.
        (tmp_path / "logs").write_text("not a directory")
        assert daemon_main._add_daemon_log_file(tmp_path) is None


@pytest.mark.skipif(sys.platform == "win32", reason="SIGQUIT is POSIX-only")
class TestThreadDump:
    """KAMP-822: a stuck thread leaves no log line. SIGQUIT dumps every
    thread's stack so a live hang can be read instead of guessed at."""

    def test_sigquit_writes_every_threads_stack(self, tmp_path: Path) -> None:
        import faulthandler
        import os
        import signal
        import threading

        parked = threading.Event()
        release = threading.Event()

        def _kamp_822_parked_thread() -> None:
            parked.set()
            release.wait(10)

        t = threading.Thread(target=_kamp_822_parked_thread, daemon=True)
        t.start()
        parked.wait(5)
        try:
            dump = daemon_main._register_thread_dump(tmp_path)
            assert dump is not None
            os.kill(os.getpid(), signal.SIGQUIT)
            dump.flush()
            text = (tmp_path / "logs" / "threads.txt").read_text()
            # Every thread, not just the one that took the signal.
            assert "_kamp_822_parked_thread" in text
        finally:
            faulthandler.unregister(signal.SIGQUIT)
            release.set()
            t.join(5)

    def test_the_pipeline_signals_do_not_take_the_dump_signal(self) -> None:
        """SIGUSR1/2 pause and resume the pipeline (daemon_core). The first
        version of the hook used SIGUSR1, and the pipeline's handler, set
        later, replaced it: the dump stayed empty and the pipeline paused."""
        import inspect

        from kamp_daemon import daemon_core

        src = inspect.getsource(daemon_core)
        assert "SIGQUIT" not in src
        assert "SIGQUIT" in inspect.getsource(daemon_main._register_thread_dump)

    def test_an_unwritable_state_dir_does_not_stop_the_daemon(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "logs").write_text("not a directory")
        assert daemon_main._register_thread_dump(tmp_path) is None
