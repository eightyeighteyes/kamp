"""The Kamp side of a tag-compare run: one guarded child process (KAMP-834).

Started by ``kamp_side.run_child`` as ``python child.py <config.json>`` under
``harness_env``, so ``sitecustomize`` has already refused non-loopback
traffic, the keychain and production state. This script then narrows the
network further and proves it did before any Kamp code runs:

1. A socket-level port allowlist: only the MusicBrainz cache server's
   loopback port. musicbrainzngs uses urllib, not requests, so a requests
   patch alone would constrain nothing that talks to MusicBrainz; and the
   user's real Kamp listens on loopback 47483, so "loopback only" is not
   enough either.
2. ``requests`` refused outright except to the cache port (the pipeline's
   only requests use is the Cover Art Archive, which then fails the
   non-fatal way, as ``ArtworkError``). The refusal is a
   ``requests.ConnectionError`` subclass, the one type ``artwork.py``
   catches.
3. A self-test: urllib and requests must both be refused for
   ``https://bandcamp.com/`` and for a loopback *probe* port the parent
   listens on (never 47483). Anything else exits 70 before the pipeline.

Then: scan the copied watch tree into scratch DB #1 (how Kamp would index
the files as they are), run ``pipeline_impl.run`` on every item in order,
in process (no daemon, no spawn), and scan the scratch library into DB #2.
Results go to JSON lines in the output directory.

Run by path, not as a module, so it imports only the standard library,
requests, musicbrainzngs and the Kamp tree under test (which may predate
the harness).
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import sys
import traceback
import urllib.request
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

#: Same status the harness guard uses for "refused to start" (sitecustomize).
FATAL_EXIT = 70


class HarnessPortBlocked(ConnectionRefusedError):
    """A connection to a loopback port other than the MusicBrainz cache."""


def _fatal(message: str) -> None:
    sys.stderr.write(f"KAMP_HARNESS_FATAL: {message}\n")
    sys.stderr.flush()
    os._exit(FATAL_EXIT)


def install_port_guard(allowed: set[int]) -> None:
    inet = (socket.AF_INET, socket.AF_INET6)
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex

    def check(sock: socket.socket, address: Any) -> None:
        if sock.family in inet and isinstance(address, tuple):
            port = int(address[1])
            if port not in allowed:
                raise HarnessPortBlocked(
                    f"harness blocked a connection to port {port}"
                    " (only the MusicBrainz cache is allowed)"
                )

    def guarded_connect(self: socket.socket, address: Any) -> None:
        check(self, address)
        connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> int:
        check(self, address)
        return connect_ex(self, address)

    setattr(socket.socket, "connect", guarded_connect)
    setattr(socket.socket, "connect_ex", guarded_connect_ex)


def install_requests_guard(cache_port: int) -> None:
    import requests

    class HarnessRequestsBlocked(requests.ConnectionError):
        """requests outside the MusicBrainz cache; a ConnectionError so
        product code takes its offline path instead of crashing."""

    original = requests.Session.request

    def request(self: Any, method: str, url: str, *args: Any, **kwargs: Any) -> Any:
        parts = urlsplit(str(url))
        if parts.hostname == "127.0.0.1" and parts.port == cache_port:
            return original(self, method, url, *args, **kwargs)
        raise HarnessRequestsBlocked(f"harness blocked requests to {url}")

    setattr(requests.Session, "request", request)


def _refused(probe: Callable[[], object]) -> bool:
    """True when *probe* raised and the harness is what refused it."""
    try:
        probe()
    except Exception as exc:  # noqa: BLE001 - inspected below
        seen: list[BaseException] = []
        stack: list[BaseException | None] = [exc]
        while stack:
            e = stack.pop()
            if e is None or e in seen:
                continue
            seen.append(e)
            if "harness blocked" in str(e):
                return True
            stack.extend([e.__cause__, e.__context__])
            stack.extend(
                a for a in getattr(e, "args", ()) if isinstance(a, BaseException)
            )
            reason = getattr(e, "reason", None)
            if isinstance(reason, BaseException):
                stack.append(reason)
        return False
    return False


def self_test(probe_port: int) -> list[str]:
    """Names of the probes that were NOT refused; empty means guarded."""
    import requests

    probe_url = f"http://127.0.0.1:{probe_port}/"
    probes: dict[str, Callable[[], object]] = {
        "urllib bandcamp.com": lambda: urllib.request.urlopen(
            "https://bandcamp.com/", timeout=5
        ),
        "urllib loopback probe": lambda: urllib.request.urlopen(probe_url, timeout=5),
        "requests bandcamp.com": lambda: requests.get(
            "https://bandcamp.com/", timeout=5
        ),
        "requests loopback probe": lambda: requests.post(probe_url, timeout=5),
    }
    return [name for name, probe in probes.items() if not _refused(probe)]


def _marker_present() -> bool:
    directory = os.environ.get("KAMP_HARNESS_MARKER_DIR", "")
    return (
        bool(directory) and (Path(directory) / f"harness-loaded.{os.getpid()}").exists()
    )


def _dump_index(db: Path, root: Path, out: Path) -> None:
    from kamp_core.library import LibraryIndex, LibraryScanner

    index = LibraryIndex(db)
    try:
        LibraryScanner(index).scan(root)
        rows = [
            {
                "file_path": str(t.file_path),
                "album": t.album,
                "album_artist": t.album_artist,
                "artist": t.artist,
                "title": t.title,
                "track_number": t.track_number,
                "disc_number": t.disc_number,
                "release_date": t.release_date,
                "mb_release_id": t.mb_release_id,
                "mb_recording_id": t.mb_recording_id,
            }
            for t in index.all_tracks()
        ]
        albums = [
            {"album_artist": a.album_artist, "album": a.album} for a in index.albums()
        ]
    finally:
        index.close()
    out.write_text(
        json.dumps({"tracks": rows, "albums": albums}, sort_keys=True),
        encoding="utf-8",
    )


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.messages.append(record.getMessage())
        except Exception:  # noqa: BLE001 - a bad format string is not fatal
            self.messages.append(str(record.msg))


#: Log phrases from pipeline_impl.run, first match wins. Coupled to log
#: text on purpose (there is no outcome API); "unknown" is the fallback.
_OUTCOMES = (
    ("Tagging failed", "quarantined: lookup failed"),
    ("Extraction failed", "quarantined: extraction failed"),
    ("No audio files found", "quarantined: no audio files"),
    ("Move failed", "quarantined: move failed"),
    ("MusicBrainz tags conflict", "conflict-skip"),
    ("All files already tagged", "skipped-already-tagged"),
    ("Pipeline complete", "tagged"),
)


def _outcome(messages: list[str]) -> str:
    for phrase, outcome in _OUTCOMES:
        if any(phrase in m for m in messages):
            return outcome
    return "unknown"


#: KAMP-836's per-item summary line ("Local repair: N change(s) to M file(s)").
_LOCAL_REPAIR = re.compile(r"^Local repair: (\d+) change")


def _local_repair(messages: list[str]) -> str:
    """How many fields the local repair wrote, "exempt", or "" (no repair).

    "" is what a Kamp tree from before KAMP-836 gives (it never logs the
    line), so a before/after run can tell "repaired nothing" from "never
    tried". A repair that failed logs no count either.
    """
    for m in messages:
        if m.startswith("Local repair: skipped"):
            return "exempt"
        match = _LOCAL_REPAIR.match(m)
        if match:
            return match.group(1)
    return ""


def main(config_path: str) -> int:
    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    if os.environ.get("KAMP_HARNESS") != "1" or not _marker_present():
        _fatal("the harness guard (sitecustomize) is not active in this process")
    if cfg.get("port_guard", True):
        install_port_guard({int(cfg["cache_port"])})
        install_requests_guard(int(cfg["cache_port"]))
    leaks = self_test(int(cfg["probe_port"]))
    if leaks:
        _fatal(f"network self-test failed, not refused: {leaks}")

    import musicbrainzngs

    # The identity only reaches the loopback cache; the cache applies the
    # user-chosen upstream identity itself.
    musicbrainzngs.set_useragent("kamp-tagcompare-child", "0", "loopback-only")
    musicbrainzngs.set_hostname(f"127.0.0.1:{int(cfg['cache_port'])}", use_https=False)
    # The cache server rate-limits upstream; a client-side limit would only
    # slow cache hits.
    musicbrainzngs.set_rate_limit(False)

    from kamp_daemon import pipeline_impl
    from kamp_daemon.config import (
        _CONFIG_DEFAULTS,
        ArtworkConfig,
        Config,
        LibraryConfig,
        MusicBrainzConfig,
        PathsConfig,
    )

    watch, library, out = Path(cfg["watch"]), Path(cfg["library"]), Path(cfg["out"])
    out.mkdir(parents=True, exist_ok=True)
    # Built directly: Config.load reads a Last.fm session from the credential
    # store and writes defaults into the DB.
    config = Config(
        paths=PathsConfig(watch_folder=watch, library=library),
        musicbrainz=MusicBrainzConfig(),
        artwork=ArtworkConfig(
            min_dimension=int(_CONFIG_DEFAULTS["artwork.min_dimension"]),
            max_bytes=int(_CONFIG_DEFAULTS["artwork.max_bytes"]),
        ),
        library=LibraryConfig(path_template=_CONFIG_DEFAULTS["library.path_template"]),
    )

    _dump_index(Path(cfg["db_watch"]), watch, out / "index_watch.json")

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    with open(out / "outcomes.jsonl", "w", encoding="utf-8") as fh:
        for name in cfg["items"]:
            capture = _Capture()
            root.addHandler(capture)
            error = ""
            repair = ""
            try:
                pipeline_impl.run(watch / name, config, index_path=None)
                outcome = _outcome(capture.messages)
            except Exception as exc:  # noqa: BLE001 - a crash is a result
                outcome = f"crashed: {type(exc).__name__}"
                error = "".join(traceback.format_exception(exc))[-2000:]
            finally:
                root.removeHandler(capture)
                repair = _local_repair(capture.messages)
            if outcome == "unknown" and (watch / "errors" / name).exists():
                outcome = "quarantined: unknown"
            record = {
                "item": name,
                "outcome": outcome,
                "error": error,
                "local_repair": repair,
            }
            fh.write(json.dumps(record) + "\n")
            fh.flush()

    _dump_index(Path(cfg["db_library"]), library, out / "index_library.json")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
