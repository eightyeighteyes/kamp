"""KAMP-815: reading mpv over its JSON IPC, as a second client next to the daemon."""

from __future__ import annotations

import json
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterator

import pytest

from scripts.harness.daemon import IsolatedDaemon
from scripts.harness.media import build_library
from scripts.harness.mpv import MpvIpcClient, MpvIpcError, headless_engine

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="the fake IPC server is an AF_UNIX socket"
)


class FakeMpv:
    """A minimal mpv JSON-IPC server: properties, errors, and observed events."""

    def __init__(self, props: dict[str, Any]) -> None:
        # Short path: macOS caps AF_UNIX paths at 104 bytes, and pytest's
        # tmp_path is longer than that on its own.
        self.dir = tempfile.mkdtemp(prefix="hmpv")
        self.path = str(Path(self.dir) / "s")
        self.props = props
        self.srv = socket.socket(getattr(socket, "AF_UNIX"), socket.SOCK_STREAM)
        self.srv.bind(self.path)
        self.srv.listen()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        conn, _ = self.srv.accept()
        buf = b""
        while True:
            chunk = conn.recv(4096)
            if not chunk:
                return
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                self._handle(conn, json.loads(line))

    def _send(self, conn: socket.socket, msg: dict[str, Any]) -> None:
        conn.sendall(json.dumps(msg).encode() + b"\n")

    def _handle(self, conn: socket.socket, msg: dict[str, Any]) -> None:
        cmd, rid = msg["command"], msg.get("request_id")
        # An unrelated event first, as real mpv interleaves them.
        self._send(conn, {"event": "audio-reconfig"})
        if cmd[0] == "get_property":
            if cmd[1] in self.props:
                self._send(
                    conn,
                    {"data": self.props[cmd[1]], "error": "success", "request_id": rid},
                )
            else:
                self._send(conn, {"error": "property not found", "request_id": rid})
        elif cmd[0] == "observe_property":
            self._send(conn, {"error": "success", "request_id": rid})
            for value in (1.0, 2.0):
                self._send(
                    conn,
                    {
                        "event": "property-change",
                        "id": cmd[1],
                        "name": cmd[2],
                        "data": value,
                    },
                )

    def close(self) -> None:
        self.srv.close()
        shutil.rmtree(self.dir, ignore_errors=True)


@pytest.fixture
def fake() -> Iterator[FakeMpv]:
    f = FakeMpv({"path": "/music/01.mp3", "pause": False})
    yield f
    f.close()


@posix_only
def test_get_reads_a_property_skipping_interleaved_events(fake: FakeMpv) -> None:
    with MpvIpcClient(fake.path) as mpv:
        assert mpv.get("path") == "/music/01.mp3"
        assert mpv.get("pause") is False


@posix_only
def test_get_raises_on_an_mpv_error(fake: FakeMpv) -> None:
    with MpvIpcClient(fake.path) as mpv:
        with pytest.raises(MpvIpcError, match="property not found"):
            mpv.get("no-such-prop")


@posix_only
def test_observe_collects_property_changes(fake: FakeMpv) -> None:
    with MpvIpcClient(fake.path) as mpv:
        events = mpv.observe(["time-pos"], seconds=0.5)
    assert [(e.name, e.data) for e in events] == [("time-pos", 1.0), ("time-pos", 2.0)]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only limitation")
def test_observe_is_refused_on_windows() -> None:
    client = MpvIpcClient.__new__(MpvIpcClient)
    with pytest.raises(NotImplementedError, match="API"):
        client.observe(["time-pos"], seconds=0.1)


# ---------------------------------------------------------------- real mpv


@pytest.mark.harness
def test_reads_the_daemons_mpv_over_ipc(tmp_path: Path) -> None:
    lib = build_library(tmp_path / "media" / "library", {"AlbumA": 2})
    with IsolatedDaemon(tmp_path / "run", seed=lib) as d:
        d.api.post("/api/v1/library/scan")
        d.api.post("/api/v1/player/volume", {"volume": 0})
        d.api.post(
            "/api/v1/player/play",
            {"album_artist": "Harness", "album": "AlbumA", "track_index": 0},
        )
        d.api.wait_for(lambda s: s["playing"] and s["duration"] > 0, 20, "playing")
        with MpvIpcClient(d.mpv_ipc()) as mpv:
            assert str(mpv.get("path")).endswith("01.mp3")
            # The guard's --ao=null really reached the daemon's mpv.
            assert mpv.get("current-ao") == "null"


@pytest.mark.harness
def test_headless_engine_plays_with_no_audio_device(tmp_path: Path) -> None:
    lib = build_library(tmp_path / "library", {"A": 1}, seconds=16)
    with headless_engine() as engine:
        engine.play(lib.tracks[0].path)
        deadline = time.monotonic() + 15
        while engine.state.position < 1.0 and time.monotonic() < deadline:
            time.sleep(0.1)
        assert engine.state.position >= 1.0
