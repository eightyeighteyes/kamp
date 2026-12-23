"""Observe mpv directly over its JSON IPC (KAMP-815).

The daemon reports what it believes; mpv's own properties say what is really
loaded (``path``, ``playlist``, ``time-pos``). ``IsolatedDaemon.mpv_ipc()``
gives the endpoint of the daemon's mpv; :class:`MpvIpcClient` connects as a
second client next to the daemon.

``--ao=null`` caveat (KAMP-508): the harness runs mpv with no audio device by
default. Playback still advances in real time, but there is no device buffer,
so bugs that depend on buffer timing (a fade landing late, an underrun at a
gapless boundary, the mute gate on a refill) cannot show up. Verify those on
a real device.
"""

from __future__ import annotations

import json
import socket
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import IO, TYPE_CHECKING, Any, Iterator, Sequence

from .media import find_mpv

if TYPE_CHECKING:
    from kamp_core.playback import MpvPlaybackEngine

_IS_WINDOWS = sys.platform == "win32"


class MpvIpcError(RuntimeError):
    """mpv answered a command with an error."""


@dataclass(frozen=True)
class PropertyChange:
    at: float
    name: str
    data: Any


class MpvIpcClient:
    """A synchronous JSON-IPC client for one mpv.

    POSIX: an AF_UNIX socket. Windows: the named pipe opened as a plain file,
    one request then its reply. That is safe only because nothing reads and
    writes at once; :meth:`observe` would need concurrent I/O, which
    deadlocks on a non-overlapped pipe handle (see the playback.py
    ``_WindowsNamedPipeTransport`` docstring), so it is POSIX-only. The
    Windows path is unverified as a second client; if it fails, observe
    through the API and daemon.log instead.
    """

    def __init__(self, server_arg: str, timeout: float = 5.0) -> None:
        self.server_arg = server_arg
        self.timeout = timeout
        self._next_id = 0
        self._buf = b""
        self._sock: socket.socket | None = None
        self._pipe: IO[bytes] | None = None
        if _IS_WINDOWS:
            self._pipe = open(server_arg, "r+b", buffering=0)
        else:
            sock = socket.socket(getattr(socket, "AF_UNIX"), socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect(server_arg)
            self._sock = sock

    def _write(self, msg: dict[str, Any]) -> None:
        data = json.dumps(msg).encode() + b"\n"
        if self._sock is not None:
            self._sock.sendall(data)
        elif self._pipe is not None:
            self._pipe.write(data)

    def _read_line(self, deadline: float) -> dict[str, Any] | None:
        """The next JSON line, or None when *deadline* passes first."""
        while b"\n" not in self._buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            if self._sock is not None:
                self._sock.settimeout(remaining)
                try:
                    chunk = self._sock.recv(65536)
                except TimeoutError:
                    return None
            elif self._pipe is not None:
                chunk = self._pipe.read(65536) or b""
            else:
                raise RuntimeError("client closed")
            if not chunk:
                raise MpvIpcError("mpv closed the IPC connection")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        result: dict[str, Any] = json.loads(line)
        return result

    def command(self, *args: Any) -> Any:
        """Send one command and return its ``data``, skipping event lines."""
        self._next_id += 1
        rid = self._next_id
        self._write({"command": list(args), "request_id": rid})
        deadline = time.monotonic() + self.timeout
        while True:
            msg = self._read_line(deadline)
            if msg is None:
                raise TimeoutError(f"no reply to {args!r} within {self.timeout}s")
            if msg.get("request_id") != rid:
                continue  # an event or another client's reply
            if msg.get("error") != "success":
                raise MpvIpcError(f"{args!r}: {msg.get('error')}")
            return msg.get("data")

    def get(self, prop: str) -> Any:
        return self.command("get_property", prop)

    def observe(self, props: Sequence[str], seconds: float) -> list[PropertyChange]:
        """Collect ``property-change`` events for *props* over *seconds*."""
        if _IS_WINDOWS:
            raise NotImplementedError(
                "observe() needs concurrent pipe I/O on Windows; observe through"
                " the API (ApiClient.wait_for) and daemon.log (LogTail) instead"
            )
        for i, prop in enumerate(props, start=1):
            self.command("observe_property", i, prop)
        events: list[PropertyChange] = []
        deadline = time.monotonic() + seconds
        while True:
            msg = self._read_line(deadline)
            if msg is None:
                return events
            if msg.get("event") == "property-change" and msg.get("name") in props:
                events.append(PropertyChange(time.time(), msg["name"], msg.get("data")))

    def close(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None
        if self._pipe is not None:
            self._pipe.close()
            self._pipe = None

    def __enter__(self) -> "MpvIpcClient":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


@contextmanager
def headless_engine(
    mpv_bin: Path | None = None, metering: bool = False
) -> Iterator["MpvPlaybackEngine"]:
    """An in-process ``MpvPlaybackEngine`` with ``--ao=null``, shut down on exit.

    For engine-level scenarios that need no daemon. Imports kamp_core from
    whatever this process has on its path; for another tree, run the script
    with that tree first on PYTHONPATH.
    """
    from kamp_core.playback import MpvPlaybackEngine

    class _Headless(MpvPlaybackEngine):
        def _spawn_mpv(self, metering_args: list[str], creationflags: int) -> Any:
            return super()._spawn_mpv([*metering_args, "--ao=null"], creationflags)

    engine = _Headless(str(mpv_bin or find_mpv()), metering=metering)
    try:
        yield engine
    finally:
        engine.shutdown()
