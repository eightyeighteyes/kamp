"""Start a process tree and take all of it down again (KAMP-815).

POSIX: the child leads a new session, so it and everything it starts (mpv,
spawn workers) share one process group, and teardown signals the group.
Windows: there is no process-group signal, so teardown is ``taskkill /T /F``,
which walks the parent/child tree. The daemon does install a SIGTERM handler
on Windows (``daemon_core.py``), but another process can't deliver SIGTERM
there, so a Windows stop is always a hard kill.

Platform-only names are looked up with ``getattr`` so the module type-checks
the same on every platform without ``type: ignore`` (see root CLAUDE.md).
"""

from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import TracebackType
from typing import IO, Any, Mapping, Sequence

_IS_WINDOWS = sys.platform == "win32"


class HarnessTeardownError(RuntimeError):
    """Part of a process tree survived teardown."""


def pid_alive(pid: int) -> bool:
    """True while *pid* names a running (not exited) process."""
    if _IS_WINDOWS:
        kernel32: Any = getattr(ctypes, "windll").kernel32
        process_query_limited_information = 0x1000
        still_active = 259
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


class ProcessTree:
    """One child process and every descendant it starts.

    Output (stdout and stderr merged) goes to *log_path* when given, otherwise
    to the null device: a harness must never block on a full pipe.
    """

    def __init__(
        self,
        args: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
        log_path: Path | None = None,
    ) -> None:
        self.args = list(args)
        self.cwd = cwd
        self.env = dict(env) if env is not None else None
        self.log_path = log_path
        self._proc: subprocess.Popen[bytes] | None = None
        self._log: IO[bytes] | None = None

    def start(self) -> "ProcessTree":
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log = open(self.log_path, "ab")
        out: Any = self._log if self._log is not None else subprocess.DEVNULL
        self._proc = subprocess.Popen(
            self.args,
            cwd=self.cwd,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            # Ignored on Windows; there the flag below does the equivalent.
            start_new_session=not _IS_WINDOWS,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        return self

    @property
    def pid(self) -> int:
        if self._proc is None:
            raise RuntimeError("ProcessTree not started")
        return self._proc.pid

    def poll(self) -> int | None:
        return None if self._proc is None else self._proc.poll()

    def group_alive(self) -> bool:
        """True while any member of the tree's process group still exists.

        On Windows there is no group to ask about; this reports the child.
        """
        if self._proc is None:
            return False
        if _IS_WINDOWS:
            return pid_alive(self._proc.pid)
        killpg = getattr(os, "killpg")
        try:
            killpg(self._proc.pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def stop(
        self, grace: float = 5.0, hard: bool = False, timeout: float = 15.0
    ) -> None:
        """Terminate the whole tree, then wait until none of it is left.

        *hard* skips the polite signal. That is what a crash looks like, so
        scenarios that test start-up recovery (a restore) want it.
        """
        proc = self._proc
        if proc is None:
            return
        try:
            if _IS_WINDOWS:
                if proc.poll() is None:
                    subprocess.run(
                        ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                        capture_output=True,
                    )
                proc.wait(timeout=timeout)
            else:
                self._stop_posix(proc, grace, hard, timeout)
        finally:
            if self._log is not None:
                self._log.close()
                self._log = None

    def _stop_posix(
        self, proc: subprocess.Popen[bytes], grace: float, hard: bool, timeout: float
    ) -> None:
        killpg = getattr(os, "killpg")
        sigkill = getattr(signal, "SIGKILL")

        def signal_group(sig: int) -> None:
            try:
                killpg(proc.pid, sig)
            except ProcessLookupError:
                pass

        if not hard:
            signal_group(signal.SIGTERM)
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                pass
        # Always follow with SIGKILL to the group: the leader may have exited
        # cleanly while a grandchild (mpv) ignored or never saw SIGTERM.
        signal_group(sigkill)
        proc.wait(timeout=timeout)
        deadline = time.monotonic() + timeout
        while self.group_alive():
            if time.monotonic() > deadline:
                raise HarnessTeardownError(
                    f"process group {proc.pid} still has members after SIGKILL"
                )
            time.sleep(0.05)

    def __enter__(self) -> "ProcessTree":
        return self.start() if self._proc is None else self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()
