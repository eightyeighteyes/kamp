"""Real playback for kamp_harness_server.py's --real-engine mode (KAMP-809).

Imported by the harness server, never by the app. It provides:

* generated tone MP3s, served by a local HTTP server that behaves like the
  Bandcamp stream CDN in the one way the checks need: a link whose ``ts`` is
  more than a day old answers 410, so "an expired link reached mpv" is
  observable, not inferred;
* a real ``MpvPlaybackEngine`` with ``--ao=null`` (no sound device);
* the daemon's own end-of-track and lookahead wiring
  (:mod:`kamp_daemon.track_end`, :mod:`kamp_daemon.lookahead`), not a copy;
* a second mpv IPC client, so a check reads what mpv actually has loaded.

macOS / Linux only: the IPC client speaks to a unix socket.
"""

from __future__ import annotations

import json
import socket
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from kamp_core.playback import MpvPlaybackEngine

#: Seconds of tone per generated track. The engine never arms slot 1 inside
#: the last _GAPLESS_GUARD_SECS (10 s) of a track, so a shorter tone is never
#: gapless at all: the first run used 3 s and saw every transition open the
#: next file at the boundary. 15 s leaves a 5 s window to arm in.
TRACK_SECONDS = 15

#: The CDN's link lifetime (kamp_daemon.bandcamp._STREAM_URL_TTL).
_LINK_TTL = 86400


def make_tones(out_dir: Path, names: list[str]) -> None:
    """One stereo MP3 per name, each a different pitch."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for i, name in enumerate(names):
        path = out_dir / f"{name}.mp3"
        if path.exists():
            continue
        subprocess.run(
            [
                "ffmpeg",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={220 + 40 * i}:duration={TRACK_SECONDS}",
                "-ac",
                "2",
                "-b:a",
                "128k",
                str(path),
            ],
            check=True,
        )


class AudioServer:
    """Serves the tones at /a/<name>.mp3 and logs every request mpv makes.

    ``ts`` older than a day answers 410, like an expired CDN link. Any path
    under /missing/ answers 404, a link that never worked.
    """

    def __init__(self, port: int, audio_dir: Path) -> None:
        self.port = port
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self, body: bool) -> None:
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                status, data = 200, b""
                ts = float((qs.get("ts") or ["0"])[0])
                name = parsed.path.rsplit("/", 1)[-1]
                if parsed.path.startswith("/missing/"):
                    status = 404
                elif ts + _LINK_TTL < time.time():
                    status = 410
                else:
                    f = audio_dir / name
                    if f.exists():
                        data = f.read_bytes()
                    else:
                        status = 404
                with server._lock:
                    server.requests.append(
                        {"path": self.path, "status": status, "at": time.time()}
                    )
                self.send_response(status)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if body and data:
                    self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802 - http.server's naming
                self._answer(True)

            def do_HEAD(self) -> None:  # noqa: N802
                self._answer(False)

            def log_message(self, *_a: Any) -> None:
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def url(self, name: str, ts: float, nonce: str) -> str:
        return f"http://127.0.0.1:{self.port}/a/{name}.mp3?ts={int(ts)}&n={nonce}"

    def missing_url(self, name: str, ts: float) -> str:
        return f"http://127.0.0.1:{self.port}/missing/{name}.mp3?ts={int(ts)}"

    def log(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.requests)


class HeadlessEngine(MpvPlaybackEngine):
    """The real engine with no sound device (KAMP-799 recipe)."""

    def _spawn_mpv(
        self, metering_args: list[str], creationflags: int
    ) -> subprocess.Popen[bytes]:
        return super()._spawn_mpv([*metering_args, "--ao=null"], creationflags)


def mpv_get(engine: MpvPlaybackEngine, prop: str) -> Any:
    """Read one mpv property over a second IPC client.

    The engine's own connection is for its commands and events; mpv accepts
    several clients on one socket, so this never disturbs it.
    """
    path = str(getattr(engine, "_ipc").server_arg)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(2.0)
        s.connect(path)
        s.sendall(
            json.dumps({"command": ["get_property", prop], "request_id": 1}).encode()
            + b"\n"
        )
        buf = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                return None
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                msg = json.loads(line)
                if msg.get("request_id") == 1:
                    return msg.get("data")


def wire_engine(
    *,
    engine: MpvPlaybackEngine,
    queue: Any,
    index: Any,
    resolve: Callable[[Any], str],
    resolve_next: Callable[[Any, int | None], str | None],
) -> None:
    """The daemon's playback wiring, from the modules the daemon itself uses.

    Same order as ``_cmd_daemon``: queue advance, then the lookahead pair,
    then the scrobble wrapper (no scrobbler here, so it only forwards).
    """
    from kamp_daemon.lookahead import make_preload_on_file_loaded, make_remote_lookahead
    from kamp_daemon.track_end import make_queue_advance, make_scrobble_on_end

    engine.on_track_end = make_queue_advance(
        engine=engine, queue=queue, index=index, uri_for=resolve
    )
    engine.on_remote_lookahead = make_remote_lookahead(
        engine=engine, queue=queue, resolve=resolve_next
    )
    engine.on_file_loaded = make_preload_on_file_loaded(engine=engine, queue=queue)
    engine.on_track_end = make_scrobble_on_end(
        engine=engine, queue=queue, scrobbler_ref=[None], inner=engine.on_track_end
    )
