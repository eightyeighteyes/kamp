"""KAMP-815: the harness's API client, WebSocket recorder and log tail.

Run against a tiny FastAPI app under real uvicorn, so the client speaks HTTP
and WebSocket to a real server without needing the daemon.
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any, Iterator

import pytest
import uvicorn
from fastapi import FastAPI, Header, HTTPException, WebSocket

from scripts.harness.api import ApiClient, ApiError, LogTail, WsRecorder
from scripts.harness.isolation import free_port

TOKEN = "scratch-token"


def _app() -> FastAPI:
    app = FastAPI()
    state: dict[str, Any] = {
        "position": 1.5,
        "playing": True,
        "duration": 40.0,
        "current_track": {"title": "AlbumA 1"},
    }
    clients: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[str]]] = []

    def auth(token: str | None) -> None:
        if token != TOKEN:
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.get("/api/v1/player/state")
    def get_state(x_kamp_token: str | None = Header(default=None)) -> dict[str, Any]:
        auth(x_kamp_token)
        return state

    @app.post("/api/v1/emit/{kind}")
    def emit(
        kind: str, x_kamp_token: str | None = Header(default=None)
    ) -> dict[str, Any]:
        auth(x_kamp_token)
        for loop, q in clients:
            loop.call_soon_threadsafe(q.put_nowait, kind)
        return {"ok": True}

    @app.websocket("/api/v1/ws")
    async def ws(sock: WebSocket, token: str = "") -> None:
        if token != TOKEN:
            await sock.close(code=1008)
            return
        await sock.accept()
        q: asyncio.Queue[str] = asyncio.Queue()
        clients.append((asyncio.get_running_loop(), q))
        await sock.send_json({"type": "player.state"})
        try:
            while True:
                kind = await q.get()
                await sock.send_json({"type": kind, "n": 1})
        except Exception:
            pass

    return app


@pytest.fixture(scope="module")
def server() -> Iterator[int]:
    port = free_port()
    srv = uvicorn.Server(
        uvicorn.Config(
            _app(),
            host="127.0.0.1",
            port=port,
            log_level="warning",
            # The WS handler parks on its queue after the client leaves.
            timeout_graceful_shutdown=1,
        )
    )
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not srv.started:
        if time.monotonic() > deadline:
            raise RuntimeError("test server did not start")
        time.sleep(0.05)
    yield port
    srv.should_exit = True
    thread.join(10)


def test_client_sends_the_token(server: int) -> None:
    api = ApiClient(f"http://127.0.0.1:{server}", TOKEN)
    assert api.state()["current_track"]["title"] == "AlbumA 1"
    assert api.title() == "AlbumA 1"


def test_wrong_token_is_an_api_error_with_status(server: int) -> None:
    api = ApiClient(f"http://127.0.0.1:{server}", "someone-elses-token")
    with pytest.raises(ApiError) as err:
        api.state()
    assert err.value.status == 401


def test_wait_for_returns_the_matching_state(server: int) -> None:
    api = ApiClient(f"http://127.0.0.1:{server}", TOKEN)
    s = api.wait_for(lambda s: s["playing"], 2, "playing")
    assert s["position"] == 1.5


def test_wait_for_timeout_message_carries_the_state(server: int) -> None:
    api = ApiClient(f"http://127.0.0.1:{server}", TOKEN)
    with pytest.raises(TimeoutError) as err:
        api.wait_for(lambda s: s["position"] > 30, 0.3, "position past 30")
    message = str(err.value)
    # The point of the message: diagnose a failed scenario without a rerun.
    assert "position past 30" in message
    assert "1.50" in message
    assert "playing=True" in message
    assert "AlbumA 1" in message


def test_recorder_counts_event_types_in_a_window(server: int) -> None:
    api = ApiClient(f"http://127.0.0.1:{server}", TOKEN)
    rec = WsRecorder(server, TOKEN)
    try:
        first = rec.wait_for("player.state", 5)
        # Windows' time.time() ticks at ~15.6 ms, so t0 can equal the event's
        # own stamp and the inclusive window would count it. Wait out a tick.
        while time.time() <= first.at:
            time.sleep(0.001)
        t0 = time.time()
        api.post("/api/v1/emit/track.changed")
        api.post("/api/v1/emit/track.changed")
        api.post("/api/v1/emit/queue.changed")
        rec.wait_for("queue.changed", 5, since=t0)
        t1 = time.time()
        assert rec.count("track.changed", t0, t1) == 2
        assert rec.count("queue.changed", t0, t1) == 1
        # Window bounds are honoured: nothing before t0 is counted.
        assert rec.count("player.state", t0, t1) == 0
        assert rec.count("player.state", 0, t1) == 1
    finally:
        rec.close()


def test_recorder_wait_for_times_out_with_what_it_saw(server: int) -> None:
    rec = WsRecorder(server, TOKEN)
    try:
        with pytest.raises(TimeoutError, match="player.state"):
            rec.wait_for("never.sent", 0.3)
    finally:
        rec.close()


def test_log_tail_returns_only_lines_after_the_mark(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    tail = LogTail(log)
    assert tail.mark() == 0  # a missing file is an empty log
    log.write_text("old eof: had_lookahead=False firing\n")
    mark = tail.mark()
    with log.open("a") as fh:
        fh.write("new eof: had_lookahead=True firing\n")
        fh.write("unrelated line\n")
    assert tail.lines_since(mark) == [
        "new eof: had_lookahead=True firing",
        "unrelated line",
    ]
    assert tail.lines_since(mark, contains="eof: had_lookahead=") == [
        "new eof: had_lookahead=True firing"
    ]
    assert len(tail.lines_since(0, contains="eof:")) == 2


def test_log_tail_wait_for_line(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    log.write_text("")
    tail = LogTail(log)
    mark = tail.mark()

    def later() -> None:
        time.sleep(0.2)
        with log.open("a") as fh:
            fh.write("kamp 1.0 (Python 3.11, /x)\n")

    threading.Thread(target=later).start()
    assert "kamp 1.0" in tail.wait_for_line("kamp ", mark, timeout=5)
    with pytest.raises(TimeoutError):
        tail.wait_for_line("never", mark, timeout=0.2)
