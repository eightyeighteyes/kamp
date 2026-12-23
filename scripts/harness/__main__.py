"""``python -m scripts.harness smoke``: the one-command check (KAMP-815).

Brings up an isolated daemon on a free port with a synthetic two-album
library, plays, checks the position advances, skips with Next and sees
``track.changed``, then tears down and checks nothing is left behind and no
production state file changed.

Run from the repo root (macOS: ``.venv/bin/python -m scripts.harness smoke``;
Windows: ``poetry run python -m scripts.harness smoke``).
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .controls import StateSnapshot
from .daemon import IsolatedDaemon
from .isolation import DEFAULT_PORT, REPO_ROOT, port_in_use
from .media import build_library

ARTIST = "Harness"
ALBUMS = {"AlbumA": 4, "AlbumB": 2}

#: Production files only the daemon itself writes. Any change to these while
#: the harness ran is a failure even if the user's real Kamp is running.
_IDENTITY_FILES = {".token", ".main-token", "daemon.pid"}


def _check(ok: bool, what: str, failures: list[str]) -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {what}", flush=True)
    if not ok:
        failures.append(what)


def _mpv_still_running(server_arg: str) -> bool:
    """POSIX: is any process still using this run's mpv IPC endpoint?"""
    if sys.platform == "win32":
        return False  # covered by ProcessTree's taskkill /T; no pgrep there
    found = subprocess.run(["pgrep", "-f", server_arg], capture_output=True)
    return found.returncode == 0


def smoke(code_dir: Path, scratch: Path, port: int | None = None) -> int:
    failures: list[str] = []
    real_daemon_running = port_in_use(DEFAULT_PORT)
    before = StateSnapshot.take()
    print(f"harness smoke: tree {code_dir}, scratch {scratch}", flush=True)
    if real_daemon_running:
        print(
            "  note: something listens on 47483 (your Kamp?); library.db changes"
            " are attributed to it, identity files must still be unchanged"
        )

    lib = build_library(scratch / "media" / "library", ALBUMS, artist=ARTIST)
    daemon = IsolatedDaemon(scratch / "run", code_dir=code_dir, seed=lib, port=port)
    scratch_files = [
        daemon.layout.state / n for n in ("library.db", ".token", "daemon.pid")
    ]
    scratch_before = StateSnapshot.take(scratch_files)
    with daemon as d:
        print(f"  daemon pid {d.pid} on port {d.port}", flush=True)
        _check(d.port != DEFAULT_PORT, "daemon is on a free port, not 47483", failures)
        d.api.post("/api/v1/library/scan")
        counts = {
            album: len(d.api.get(f"/api/v1/tracks?album_artist={ARTIST}&album={album}"))
            for album in ALBUMS
        }
        _check(counts == ALBUMS, f"library scanned: {counts}", failures)

        d.api.post("/api/v1/player/volume", {"volume": 0})
        rec = d.recorder()
        d.api.post(
            "/api/v1/player/play",
            {"album_artist": ARTIST, "album": "AlbumA", "track_index": 0},
        )
        s = d.api.wait_for(
            lambda s: s["playing"]
            and (s["current_track"] or {}).get("title") == "AlbumA 1",
            20,
            "AlbumA 1 playing",
        )
        p1 = s["position"]
        time.sleep(1.5)
        p2 = d.api.state()["position"]
        _check(p2 > p1 + 0.5, f"position advances ({p1:.2f}s -> {p2:.2f}s)", failures)

        t0 = time.time()
        d.api.post("/api/v1/player/next")
        try:
            rec.wait_for("track.changed", 10, since=t0)
            changed = True
        except TimeoutError:
            changed = False
        _check(changed, "Next broadcasts track.changed", failures)
        title = d.api.wait_for(
            lambda s: (s["current_track"] or {}).get("title") == "AlbumA 2",
            10,
            "AlbumA 2",
        )["current_track"]["title"]
        _check(title == "AlbumA 2", "Next moves to AlbumA 2", failures)
        server_arg = d.mpv_ipc()
        tree = d.tree
        used_port = d.port

    _check(
        used_port is not None and not port_in_use(used_port),
        "port free after teardown",
        failures,
    )
    _check(tree is not None and not tree.group_alive(), "process group gone", failures)
    _check(not _mpv_still_running(server_arg), "no leftover harness mpv", failures)

    after = StateSnapshot.take()
    changed_files = after.changed(before)
    identity = [p for p in changed_files if p.name in _IDENTITY_FILES]
    _check(not identity, f"production identity files unchanged {identity}", failures)
    if real_daemon_running:
        print(f"  info  production files changed while Kamp ran: {changed_files}")
    else:
        _check(
            not changed_files, f"production state unchanged {changed_files}", failures
        )
    # Positive control for the snapshot: the scratch state it can see did
    # change, so "unchanged" above is not a snapshot that can't notice.
    scratch_changed = StateSnapshot.take(scratch_files).changed(scratch_before)
    _check(bool(scratch_changed), "control: scratch state changed", failures)

    print(f"harness smoke: {'FAILED ' + str(failures) if failures else 'ok'}")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.harness")
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("smoke", help="bring up an isolated daemon and drive playback")
    s.add_argument("--code-dir", type=Path, default=REPO_ROOT)
    s.add_argument(
        "--scratch",
        type=Path,
        default=None,
        help="where to keep the run (default: a new temp dir, left in place)",
    )
    s.add_argument("--port", type=int, default=None)
    args = parser.parse_args(argv)

    # Never deleted by the harness: a scratch dir is evidence after a failure,
    # and a typo'd --scratch must not become an rm -r of the wrong folder.
    scratch = args.scratch or Path(tempfile.mkdtemp(prefix="kamp-harness-"))
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        return smoke(args.code_dir.resolve(), scratch.resolve(), args.port)
    finally:
        print(f"scratch kept at {scratch}")


if __name__ == "__main__":
    sys.exit(main())
