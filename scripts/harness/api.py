"""Talk to a harness daemon: HTTP API, WebSocket events, daemon.log (KAMP-815).

Three observers, because the daemon reports through three channels: state
over HTTP, transitions (``track.changed``) over the WebSocket, and engine
internals (gapless ``eof: had_lookahead=``) only in daemon.log.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

State = dict[str, Any]


class ApiError(RuntimeError):
    """A non-2xx answer from the daemon."""

    def __init__(self, method: str, path: str, status: int, body: str) -> None:
        super().__init__(f"{method} {path} -> {status}: {body[:300]}")
        self.status = status
        self.body = body


def describe_state(state: State) -> str:
    """One line of the player state, for timeout and failure messages."""
    track = state.get("current_track") or {}
    position = state.get("position")
    pos = f"{position:.2f}s" if isinstance(position, (int, float)) else "?"
    return (
        f"position={pos} playing={state.get('playing')}"
        f" track={track.get('title')!r} duration={state.get('duration')}"
    )


class ApiClient:
    """Authenticated JSON client for one daemon.

    Ignores proxy environment variables on purpose: the harness parent talks
    only to 127.0.0.1, and a developer's proxy must not intercept that.
    """

    def __init__(self, base_url: str, token: str, timeout: float = 60.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(self, method: str, path: str, body: Any = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.base_url + path,
            method=method,
            data=data,
            headers={"X-Kamp-Token": self.token, "Content-Type": "application/json"},
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raise ApiError(
                method, path, exc.code, exc.read().decode("utf-8", "replace")
            ) from None
        return json.loads(raw) if raw else None

    def get(self, path: str) -> Any:
        return self.call("GET", path)

    def post(self, path: str, body: Any = None) -> Any:
        return self.call("POST", path, {} if body is None else body)

    def delete(self, path: str) -> Any:
        return self.call("DELETE", path)

    def state(self) -> State:
        result: State = self.get("/api/v1/player/state")
        return result

    def title(self) -> str | None:
        track = self.state().get("current_track")
        return None if not track else str(track.get("title"))

    def wait_for(
        self,
        pred: Callable[[State], bool],
        timeout: float,
        what: str,
        interval: float = 0.05,
    ) -> State:
        """Poll the player state until *pred* holds; return that state.

        The timeout message carries the last state seen, so a failed scenario
        can be diagnosed from its output alone.
        """
        deadline = time.monotonic() + timeout
        while True:
            state = self.state()
            if pred(state):
                return state
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"timed out after {timeout}s waiting for {what}:"
                    f" {describe_state(state)}"
                )
            time.sleep(interval)


@dataclass(frozen=True)
class WsEvent:
    at: float  # time.time() when received
    type: str
    data: dict[str, Any]


class WsRecorder:
    """Records every WebSocket message from the daemon, with arrival times.

    A negative assertion ("no track.changed on a restart") only means
    something next to a positive one on the same recorder ("a real step does
    broadcast track.changed"); otherwise a deaf socket passes it.
    """

    def __init__(self, port: int, token: str, host: str = "127.0.0.1") -> None:
        from websockets.sync.client import connect

        self.events: list[WsEvent] = []
        self._lock = threading.Lock()
        # proxy=None: websockets reads proxy env vars by default (since 15.0).
        self._ws = connect(f"ws://{host}:{port}/api/v1/ws?token={token}", proxy=None)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            for msg in self._ws:
                try:
                    data = json.loads(msg)
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                event = WsEvent(time.time(), str(data.get("type", "?")), data)
                with self._lock:
                    self.events.append(event)
        except Exception:
            pass  # closed; close() or the daemon going away ends recording

    def snapshot(self) -> list[WsEvent]:
        with self._lock:
            return list(self.events)

    def count(self, kind: str, since: float, until: float) -> int:
        return sum(
            1 for e in self.snapshot() if e.type == kind and since <= e.at <= until
        )

    def wait_for(self, kind: str, timeout: float, since: float = 0.0) -> WsEvent:
        deadline = time.monotonic() + timeout
        while True:
            for event in self.snapshot():
                if event.type == kind and event.at >= since:
                    return event
            if time.monotonic() > deadline:
                seen = sorted({e.type for e in self.snapshot()})
                raise TimeoutError(
                    f"no {kind!r} event within {timeout}s; saw types {seen}"
                )
            time.sleep(0.02)

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass
        self._thread.join(timeout=5)

    def __enter__(self) -> "WsRecorder":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class LogTail:
    """Reads a log by byte offset, so a scenario sees only its own lines."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def mark(self) -> int:
        """The current end of the log; pass it to lines_since later."""
        try:
            return self.path.stat().st_size
        except FileNotFoundError:
            return 0

    def lines_since(self, mark: int, contains: str | None = None) -> list[str]:
        try:
            with self.path.open("rb") as fh:
                fh.seek(mark)
                text = fh.read().decode("utf-8", "replace")
        except FileNotFoundError:
            return []
        lines = text.splitlines()
        if contains is not None:
            lines = [line for line in lines if contains in line]
        return lines

    def wait_for_line(self, contains: str, mark: int, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        while True:
            found = self.lines_since(mark, contains)
            if found:
                return found[0]
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"no line containing {contains!r} in {self.path} within {timeout}s"
                )
            time.sleep(0.05)
