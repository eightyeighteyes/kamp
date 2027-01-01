"""Synthetic test audio and a slow HTTP audio server (KAMP-815).

Audio comes from mpv's lavfi input (the same binary the daemon plays with),
with ffmpeg as a fallback, so no fixture files need to live in the repo.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import TracebackType
from typing import Callable, Mapping
from urllib.parse import parse_qs, urlsplit

import mutagen.flac
import mutagen.id3 as id3
import mutagen.mp3

from kamp_core.mp3_recording_mbid import set_recording_mbid

from .isolation import REPO_ROOT

#: Below this a track is never gapless: the daemon's lookahead guard window
#: (_GAPLESS_GUARD_SECS) swallows the whole track. 40 s leaves room for a
#: scenario to seek into and out of the window.
MIN_GAPLESS_SECONDS = 15.0
DEFAULT_SECONDS = 40.0

#: (path, seconds, fmt) -> writes an audio file at path.
Encoder = Callable[[Path, float, str], None]

_LAVFI = {
    "silence": "anullsrc=r=44100:cl=stereo",
    "tone": "sine=frequency={freq}:sample_rate=44100",
}
_MPV_CODEC = {"mp3": ["--oac=libmp3lame", "--oacopts=b=128000"], "flac": ["--oac=flac"]}
_FFMPEG_CODEC = {
    "mp3": ["-c:a", "libmp3lame", "-b:a", "128k"],
    "flac": ["-c:a", "flac"],
}


class MediaError(RuntimeError):
    """Test audio could not be produced or failed verification."""


def find_mpv(env: Mapping[str, str] | None = None) -> Path:
    """The mpv the harness plays and encodes with.

    Order: ``KAMP_MPV_BIN`` (what the daemon itself honours), the repo's
    bundled build, the installed app's copy, then ``PATH``.
    """
    env = os.environ if env is None else env
    exe = "mpv.exe" if sys.platform == "win32" else "mpv"
    candidates: list[Path] = []
    if env.get("KAMP_MPV_BIN"):
        candidates.append(Path(env["KAMP_MPV_BIN"]))
    resources = REPO_ROOT / "kamp_ui" / "resources"
    # macOS stages the binary as resources/mpv; Windows as resources/mpv/mpv.exe.
    candidates += [resources / "mpv" / exe, resources / exe]
    if sys.platform == "darwin":
        candidates.append(Path("/Applications/Kamp.app/Contents/Resources/mpv"))
    elif sys.platform == "win32" and env.get("LOCALAPPDATA"):
        candidates.append(
            Path(env["LOCALAPPDATA"]) / "Programs" / "Kamp" / "resources" / "mpv" / exe
        )
    on_path = shutil.which("mpv")
    if on_path:
        candidates.append(Path(on_path))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise MediaError(
        "no mpv found; set KAMP_MPV_BIN. Tried: "
        + ", ".join(str(c) for c in candidates)
    )


def _audio_length(path: Path, fmt: str) -> float:
    if fmt == "mp3":
        return float(mutagen.mp3.MP3(str(path)).info.length)
    return float(mutagen.flac.FLAC(str(path)).info.length)


def encode_audio(
    path: Path,
    seconds: float,
    *,
    kind: str = "silence",
    freq: int = 440,
    fmt: str = "mp3",
    mpv: Path | None = None,
) -> Path:
    """Write *seconds* of silence or a sine tone to *path*, then verify it.

    Verification reads the length back with mutagen (+-0.5 s) and checks a
    size floor, so a codec that silently wrote nothing fails here rather than
    as a confusing scenario failure later.
    """
    if kind not in _LAVFI or fmt not in _MPV_CODEC:
        raise ValueError(f"unsupported kind={kind!r} fmt={fmt!r}")
    graph = _LAVFI[kind].format(freq=freq)
    path.parent.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    try:
        binary = mpv or find_mpv()
        result = subprocess.run(
            [
                str(binary),
                "--no-config",
                "--really-quiet",
                f"av://lavfi:{graph}",
                f"--length={seconds}",
                f"--o={path}",
                *_MPV_CODEC[fmt],
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            errors.append(f"mpv exited {result.returncode}: {result.stderr[-300:]}")
    except (MediaError, OSError) as exc:
        errors.append(f"mpv: {exc}")
    if not path.exists() or path.stat().st_size == 0:
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            raise MediaError("could not encode audio: " + "; ".join(errors))
        subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi", "-i", graph]
            + ["-t", str(seconds), *_FFMPEG_CODEC[fmt], str(path)],
            check=True,
            capture_output=True,
            timeout=120,
        )
    length = _audio_length(path, fmt)
    if abs(length - seconds) > 0.5:
        raise MediaError(f"{path} is {length:.2f}s, wanted {seconds}s")
    floor = seconds * 2000  # far below 128 kbps MP3 or any FLAC of silence
    if path.stat().st_size < floor:
        raise MediaError(f"{path} is only {path.stat().st_size} bytes")
    return path


def _default_encoder(path: Path, seconds: float, fmt: str) -> None:
    encode_audio(path, seconds, fmt=fmt)


@dataclass(frozen=True)
class SyntheticTrack:
    path: Path
    album: str
    index: int  # 0-based position in the album, as /player/play takes it
    title: str


@dataclass
class SyntheticLibrary:
    root: Path
    artist: str
    albums: dict[str, int]
    fmt: str
    seconds: float
    tracks: list[SyntheticTrack] = field(default_factory=list)

    @staticmethod
    def title_for(album: str, index: int) -> str:
        return f"{album} {index + 1}"

    def title(self, album: str, index: int) -> str:
        return self.title_for(album, index)


def _tag_mp3(path: Path, artist: str, album: str, number: int, total: int) -> None:
    # mutagen.id3 directly, never mutagen.File (root CLAUDE.md: Mutagen).
    tags = id3.ID3()
    tags.add(id3.TIT2(encoding=3, text=SyntheticLibrary.title_for(album, number - 1)))
    tags.add(id3.TPE1(encoding=3, text=artist))
    tags.add(id3.TPE2(encoding=3, text=artist))
    tags.add(id3.TALB(encoding=3, text=album))
    tags.add(id3.TRCK(encoding=3, text=f"{number}/{total}"))
    tags.add(id3.TPOS(encoding=3, text="1/1"))
    tags.add(id3.TDRC(encoding=3, text="2024"))
    tags.save(str(path))


def _set_mp3_text(path: Path, **frames: str | None) -> None:
    """Replace text frames by ID; None removes one. Every other tag is kept."""
    tags = id3.ID3(str(path))
    for frame, text in frames.items():
        tags.delall(frame)
        if text is not None:
            tags.add(getattr(id3, frame)(encoding=3, text=text))
    tags.save(str(path))


def set_mp3_date(path: Path, date: str) -> None:
    """Replace one synthetic MP3's date (TDRC), e.g. a split-album case (KAMP-844)."""
    _set_mp3_text(path, TDRC=date)


def set_mp3_artist(path: Path, artist: str) -> None:
    """Replace one synthetic MP3's track artist, not its album artist (KAMP-849)."""
    _set_mp3_text(path, TPE1=artist)


def set_mp3_numbers(path: Path, *, track: str | None, disc: str | None) -> None:
    """Replace one synthetic MP3's ``n/total`` tags; None leaves it without (KAMP-849)."""
    _set_mp3_text(path, TRCK=track, TPOS=disc)


def set_mp3_mbids(path: Path, *, release: str, recording: str) -> None:
    """Give one synthetic MP3 its MusicBrainz IDs, as Kamp writes them (KAMP-846)."""
    tags = id3.ID3(str(path))
    desc = "MusicBrainz Album Id"
    tags.setall(f"TXXX:{desc}", [id3.TXXX(encoding=3, desc=desc, text=release)])
    set_recording_mbid(tags, recording)
    tags.save(str(path))


def _tag_flac(path: Path, artist: str, album: str, number: int, total: int) -> None:
    audio = mutagen.flac.FLAC(str(path))
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    tags["title"] = SyntheticLibrary.title_for(album, number - 1)
    tags["artist"] = artist
    tags["albumartist"] = artist
    tags["album"] = album
    tags["tracknumber"] = str(number)
    tags["tracktotal"] = str(total)
    tags["discnumber"] = "1"
    tags["date"] = "2024"
    audio.save()


def build_library(
    root: Path,
    albums: Mapping[str, int],
    *,
    artist: str = "Harness",
    seconds: float = DEFAULT_SECONDS,
    fmt: str = "mp3",
    encoder: Encoder | None = None,
) -> SyntheticLibrary:
    """Write tagged albums under ``root/<artist>/<album>/NN.<fmt>``.

    One file is encoded and copied for every track, so a 6-track library costs
    one encode. Titles are ``"<album> <n>"`` (1-based), matching what a
    scenario reads back from ``current_track.title``.
    """
    if seconds < MIN_GAPLESS_SECONDS:
        raise ValueError(
            f"tracks shorter than {MIN_GAPLESS_SECONDS:.0f}s are never gapless;"
            f" got {seconds}"
        )
    encode = encoder or _default_encoder
    # Outside root, so a library scan never indexes the source file.
    source = root.parent / f".harness-source-{seconds:g}s.{fmt}"
    if not source.exists():
        root.parent.mkdir(parents=True, exist_ok=True)
        encode(source, seconds, fmt)
    tag = _tag_mp3 if fmt == "mp3" else _tag_flac
    lib = SyntheticLibrary(root, artist, dict(albums), fmt, seconds)
    for album, count in albums.items():
        folder = root / artist / album
        folder.mkdir(parents=True, exist_ok=True)
        for number in range(1, count + 1):
            path = folder / f"{number:02d}.{fmt}"
            shutil.copyfile(source, path)
            tag(path, artist, album, number, count)
            lib.tracks.append(
                SyntheticTrack(
                    path,
                    album,
                    number - 1,
                    SyntheticLibrary.title_for(album, number - 1),
                )
            )
    return lib


# ---------------------------------------------------------------- slow server


@dataclass(frozen=True)
class RequestRecord:
    at: float
    path: str
    status: int
    range: str | None


class SlowAudioServer:
    """Serves files from *directory* with injected latency (KAMP-799 recipe).

    Models the stream path's failure modes: every response waits
    *latency_s* first (a slow CDN); a URL whose ``ts`` query is older than
    *ttl_s* answers 410 (an expired signed URL); anything under ``/missing/``
    answers 404. Single byte ranges are honoured, because mpv seeks streams
    with them. Every request is logged in :attr:`requests`.
    """

    def __init__(
        self, directory: Path, latency_s: float, ttl_s: float | None = None
    ) -> None:
        self.directory = directory
        self.latency_s = latency_s
        self.ttl_s = ttl_s
        self.requests: list[RequestRecord] = []
        self._lock = threading.Lock()
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._httpd.daemon_threads = True
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def url(self, name: str, ts: float | None = None) -> str:
        return f"{self.base_url}/{name}?ts={time.time() if ts is None else ts:.3f}"

    def _record(self, path: str, status: int, rng: str | None) -> None:
        with self._lock:
            self.requests.append(RequestRecord(time.time(), path, status, rng))

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass  # recorded in server.requests instead

            def do_GET(self) -> None:
                parts = urlsplit(self.path)
                rng = self.headers.get("Range")
                if parts.path.startswith("/missing/"):
                    return self._fail(parts.path, 404, rng)
                ts = parse_qs(parts.query).get("ts", [None])[0]
                if server.ttl_s is not None and ts is not None:
                    if time.time() - float(ts) > server.ttl_s:
                        return self._fail(parts.path, 410, rng)
                file = (server.directory / parts.path.lstrip("/")).resolve()
                if not file.is_relative_to(server.directory.resolve()) or not (
                    file.is_file()
                ):
                    return self._fail(parts.path, 404, rng)
                time.sleep(server.latency_s)
                data = file.read_bytes()
                status, start, end = 200, 0, len(data) - 1
                if rng and rng.startswith("bytes="):
                    first, _, last = rng[len("bytes=") :].partition("-")
                    start = int(first) if first else 0
                    end = min(int(last), len(data) - 1) if last else len(data) - 1
                    status = 206
                body = data[start : end + 1]
                self.send_response(status)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(body)))
                if status == 206:
                    self.send_header(
                        "Content-Range", f"bytes {start}-{end}/{len(data)}"
                    )
                self.end_headers()
                server._record(parts.path, status, rng)
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # mpv dropped the connection to seek elsewhere

            def _fail(self, path: str, status: int, rng: str | None) -> None:
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()
                server._record(path, status, rng)

        return Handler

    def start(self) -> "SlowAudioServer":
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def __enter__(self) -> "SlowAudioServer":
        return self.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()
