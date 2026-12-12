"""Verify wishlist playback against a real mpv, end to end (KAMP-809).

Usage:
    .venv/bin/python scripts/verify_wishlist_playback.py [--only 2,6] [--keep]

Starts scripts/kamp_harness_server.py --real-engine on a scratch HOME and a
non-default port, so a running Kamp is never touched, and drives the real API.
mpv plays generated tones from a local server; nothing reaches Bandcamp.

Checks:
  1  materialize gives ids; doing it again gives the same ids, the same
     source rows, and keeps the play counts
  2  play: mpv loads the first track's link, and arms and fetches the next
     one in slot 1 before the first ends (gapless)
  3  a clean end counts a play; a link that fails to load does not, and the
     queue moves past it
  4  play next with explicit ids keeps their order
  5  an expired cached link is refreshed through one album-page fetch, and
     mpv never asks for the expired one
  6  a restart with an expired cached link cues a fresh one (the positive
     control: on code that restores the stored link, mpv gets a 410)
  7  the library art route serves a wishlist track's release cover
  8  played wishlist tracks stay out of search (after an FTS rebuild) and
     Top Tracks (KAMP-810)
  9  a pre-order track handed to play-files never reaches the queue
  10 a streaming limit of 1: the player state carries it on the first play,
     one clean end caps the track, the album page says capped, and play-files
     refuses it (KAMP-814); so do a queue double-click (skip-to) and
     Previous, while the next track keeps playing (KAMP-821)
  11 repeat single on a limit of 2: the first replay is gapless, the second
     play's replay is never armed, and playback stops on the capped track,
     which stays current with a capped streaming limit (KAMP-820). The
     positive control: before the fix, mpv played it a third time.

Mutation controls: break the code under test, run the named check, and it
must FAIL. Then `git checkout` the file.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "scripts" / "kamp_harness_server.py"
PORT = 47583
BASE = f"http://127.0.0.1:{PORT}"

P_ONE, P_FAIL, P_REFRESH, P_RESTART = "1950001", "1950002", "1950003", "1950004"
P_PREORDER = "1950005"
P_CAPPED = "1950006"
P_REPEAT_CAPPED = "1950007"


def album_url(tid: str) -> str:
    return f"https://harness-play-{tid}.bandcamp.com/album/p{tid}"


class Harness:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.proc: subprocess.Popen[bytes] | None = None
        self.token = ""

    def start(self) -> None:
        self.proc = subprocess.Popen(
            [
                sys.executable,
                str(SERVER),
                "--home",
                str(self.home),
                "--port",
                str(PORT),
                "--real-engine",
            ],
            cwd=str(ROOT),
        )
        token_file = self.home / ".local" / "share" / "kamp" / ".token"
        deadline = time.time() + 60
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise SystemExit("harness server exited during start")
            if token_file.exists():
                self.token = token_file.read_text().strip()
                try:
                    if self.post("/__harness/ping").get("harness"):
                        return
                except OSError:
                    pass
            time.sleep(0.3)
        raise SystemExit("harness server did not come up")

    def stop(self) -> None:
        if self.proc is None:
            return
        self.proc.send_signal(signal.SIGTERM)
        try:
            self.proc.wait(15)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(5)
        self.proc = None

    def _req(self, method: str, path: str, body: Any = None) -> bytes:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(BASE + path, data=data, method=method)
        req.add_header("X-Kamp-Token", self.token)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=30) as resp:
            out: bytes = resp.read()
            return out

    def _req_status(self, path: str, body: Any) -> int:
        """POST and return the HTTP status, error or not."""
        try:
            self._req("POST", path, body)
            return 200
        except urllib.error.HTTPError as exc:
            return int(exc.code)

    def post(self, path: str, body: Any = None) -> Any:
        return json.loads(self._req("POST", path, body if body is not None else {}))

    def get(self, path: str) -> Any:
        return json.loads(self._req("GET", path))

    def get_bytes(self, path: str) -> bytes:
        return self._req("GET", path)

    # -- conveniences ------------------------------------------------------

    def materialize(self, tid: str) -> list[int]:
        res = self.post(
            "/api/v1/wishlist/materialize", {"tralbum_id": tid, "tralbum_type": "a"}
        )
        assert res["status"] == "ok", res
        return [t["id"] for t in res["tracks"]]

    def engine(self) -> dict[str, Any]:
        out: dict[str, Any] = self.post("/__harness/engine")
        return out

    def audio(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = self.post("/__harness/audio/requests")["requests"]
        return out

    def page_fetches(self, tid: str) -> int:
        return int(
            self.post("/__harness/bandcamp/requests", {"url": album_url(tid)})["count"]
        )

    def stats(self, ids: list[int]) -> dict[str, Any]:
        out: dict[str, Any] = self.post("/__harness/track-stats", {"ids": ids})
        # JSON object keys are strings; the checks index by track id.
        out["play_counts"] = {int(k): v for k, v in out["play_counts"].items()}
        return out

    def queue(self) -> dict[str, Any]:
        out: dict[str, Any] = self.get("/api/v1/player/queue")
        return out

    def stop_playback(self) -> None:
        self.post("/api/v1/player/stop")
        wait_until(lambda: not self.engine()["playing"], 10, "playback to stop")


def wait_until(pred: Callable[[], Any], timeout: float, what: str) -> Any:
    deadline = time.time() + timeout
    last: Any = None
    while time.time() < deadline:
        last = pred()
        if last:
            return last
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


def _tone(tid: str, pos: int) -> str:
    return f"/a/{tid}-{pos}.mp3"


def _path_is(h: Harness, tid: str, pos: int) -> bool:
    return _tone(tid, pos) in str(h.engine()["path"] or "")


# ---------------------------------------------------------------------------
# Checks. Each raises AssertionError on failure.
# ---------------------------------------------------------------------------


def check_2_gapless(h: Harness) -> str:
    ids = h.materialize(P_ONE)
    h.post("/api/v1/player/play-files", {"ids": ids, "start_index": 0})
    wait_until(lambda: _path_is(h, P_ONE, 1), 10, "mpv to load track 1")
    # Slot 1 armed with track 2's link, and mpv fetched it while track 1 was
    # still the one playing (--prefetch-playlist).
    eng = wait_until(
        lambda: (e := h.engine())
        and len(e["playlist"]) == 2
        and _tone(P_ONE, 2) in str(e["playlist"][1])
        and e,
        10,
        "slot 1 to hold track 2",
    )
    assert _tone(P_ONE, 2) in str(eng["lookahead_url"]), eng

    def prefetched_while_one_plays() -> bool:
        got = any(_tone(P_ONE, 2) in r["path"] for r in h.audio())
        return got and _path_is(h, P_ONE, 1)

    wait_until(prefetched_while_one_plays, 8, "track 2 fetched before track 1 ends")
    h.stop_playback()
    return "slot 1 held track 2 and mpv fetched it while track 1 played"


def check_3_counts(h: Harness) -> str:
    one = h.materialize(P_ONE)
    h.post("/api/v1/player/play-files", {"ids": one[:2], "start_index": 0})
    wait_until(lambda: h.queue()["position"] >= 1, 15, "track 1 to end")
    counts = h.stats(one)["play_counts"]
    assert counts[one[0]] >= 1, counts
    h.stop_playback()

    fail = h.materialize(P_FAIL)
    before = h.stats(fail)["play_counts"]
    h.post("/api/v1/player/play-files", {"ids": fail, "start_index": 0})
    wait_until(lambda: _path_is(h, P_FAIL, 3), 25, "the queue to move past the 404")
    after = h.stats(fail)["play_counts"]
    assert after[fail[0]] == before[fail[0]] + 1, (before, after)
    assert after[fail[1]] == before[fail[1]], (before, after)  # never loaded
    assert any(
        "/missing/" in r["path"] and r["status"] == 404 for r in h.audio()
    ), "mpv never tried the broken link"
    h.stop_playback()
    return "clean end counted; the 404 track was not, and the queue moved on"


def check_4_play_next_order(h: Harness) -> str:
    ids = h.materialize(P_ONE)
    h.post("/api/v1/player/play-files", {"ids": [ids[0]], "start_index": 0})
    wanted = [ids[2], ids[0], ids[1]]
    h.post("/api/v1/player/queue/play-album-next", {"ids": wanted})
    q = h.queue()
    after = [t["id"] for t in q["tracks"][q["position"] + 1 :]]
    assert after[:3] == wanted, (after, wanted)
    h.stop_playback()
    return "play next kept the given order"


def check_5_refresh(h: Harness) -> str:
    ids = h.materialize(P_REFRESH)
    fetches = h.page_fetches(P_REFRESH)
    stale = h.post("/__harness/backdate", {"track_id": ids[0]})["stale_url"]
    h.post("/api/v1/player/play-files", {"ids": [ids[0]], "start_index": 0})
    wait_until(lambda: _path_is(h, P_REFRESH, 1), 10, "mpv to load the track")
    path = str(h.engine()["path"])
    assert "n=stale" not in path, f"mpv got the expired link: {path}"
    assert h.page_fetches(P_REFRESH) == fetches + 1, "expected exactly one page fetch"
    assert not any("n=stale" in r["path"] for r in h.audio()), stale
    h.stop_playback()
    return "one page fetch, and mpv only ever saw the fresh link"


def check_6_restart(h: Harness) -> str:
    ids = h.materialize(P_RESTART)
    h.post("/api/v1/player/play-files", {"ids": ids, "start_index": 0})
    wait_until(lambda: _path_is(h, P_RESTART, 1), 10, "mpv to load the track")
    h.post("/api/v1/player/pause")
    wait_until(lambda: not h.engine()["playing"], 10, "pause")
    h.post("/__harness/save-state")
    h.post("/__harness/backdate", {"track_id": ids[0]})
    h.stop()
    h.start()  # a new process: counters start at zero
    eng = wait_until(
        lambda: (e := h.engine()) and e["path"] and e, 15, "the restore to cue a track"
    )
    path = str(eng["path"])
    assert _tone(P_RESTART, 1) in path, path
    statuses = [r["status"] for r in h.audio() if _tone(P_RESTART, 1) in r["path"]]
    assert "n=stale" not in path, f"restore cued the expired link (got {statuses})"
    assert 200 in statuses, statuses
    assert h.page_fetches(P_RESTART) == 1, h.page_fetches(P_RESTART)
    assert h.queue()["tracks"][h.queue()["position"]]["id"] == ids[0]
    return "restore cued a fresh link through one page fetch"


def check_7_art(h: Harness) -> str:
    ids = h.materialize(P_ONE)
    by_track = h.get_bytes(
        "/api/v1/album-art?"
        + urllib.parse.urlencode({"album_artist": "", "album": "", "track_id": ids[0]})
    )
    cover = h.get_bytes(f"/api/v1/wishlist/art?tralbum_id={P_ONE}&tralbum_type=a")
    assert by_track and by_track == cover, "album-art did not serve the release cover"
    return "album-art by track id served the wishlist cover"


def check_8_library_surfaces(h: Harness) -> str:
    """KAMP-810: played wishlist tracks stay out of search and Top Tracks,
    including after the FTS rebuild every scan does. Runs after check 3, so
    wishlist tracks have plays by now."""
    h.post("/__harness/rebuild-fts")
    res = h.get("/api/v1/search?" + urllib.parse.urlencode({"q": "Play Track"}))
    found = {k: len(v) for k, v in res.items() if isinstance(v, list)}
    assert not any(found.values()), f"search found wishlist items: {found}"
    top = h.get("/api/v1/tracks/top?limit=50")
    leaked = [
        t["id"]
        for t in top
        if any("wishlist/" in s["uri"] for s in t.get("sources") or [])
    ]
    assert not leaked, f"Top Tracks lists wishlist tracks {leaked}"
    played = h.stats(h.materialize(P_ONE))["play_counts"]
    assert any(played.values()), "positive control: no wishlist track was played"
    return f"search and Top Tracks show no played wishlist track ({found})"


def check_9_unavailable_never_queues(h: Harness) -> str:
    res = h.post(
        "/api/v1/wishlist/materialize", {"tralbum_id": P_PREORDER, "tralbum_type": "a"}
    )
    ids = [t["id"] for t in res["tracks"]]
    assert [t["status"] for t in res["tracks"]] == ["playable", "unreleased"], res
    # Every id, unplayable one included, as a caller that didn't filter would.
    h.post("/api/v1/player/play-files", {"ids": ids, "start_index": 0})
    queued = [t["id"] for t in h.queue()["tracks"]]
    assert queued == [ids[0]], f"queued {queued}, expected only {ids[0]}"
    h.stop_playback()
    return "the pre-order track never reached the queue"


def check_10_streaming_limit(h: Harness) -> str:
    """KAMP-814: the page's limit of 1 nudges on the first play, caps after
    a clean end, and the capped track never plays again."""
    ids = h.materialize(P_CAPPED)  # the page fetch stores the limit
    h.post("/api/v1/player/play-files", {"ids": ids, "start_index": 0})
    wait_until(lambda: _path_is(h, P_CAPPED, 1), 10, "mpv to load track 1")
    limit = h.get("/api/v1/player/state").get("streaming_limit") or {}
    assert limit.get("limit") == 1 and limit.get("plays") == 0, limit
    # Track 1 plays to its end: one complete play, the limit.
    wait_until(lambda: h.queue()["position"] >= 1, 25, "track 1 to end")
    assert h.stats(ids)["play_counts"][ids[0]] == 1
    wait_until(lambda: _path_is(h, P_CAPPED, 2), 10, "mpv to play track 2")
    # KAMP-821: a double-click on the capped track in the queue is refused,
    # and so is Previous; track 2 keeps playing either way.
    skip = h._req_status("/api/v1/player/queue/skip-to", {"position": 0})
    assert skip == 409, f"skip-to answered {skip}"
    h.post("/api/v1/player/prev")
    time.sleep(1)
    assert _path_is(h, P_CAPPED, 2), f"mpv moved to {h.engine()['path']}"
    assert h.queue()["position"] == 1, h.queue()["position"]
    assert h.stats(ids)["play_counts"][ids[0]] == 1
    h.stop_playback()
    page = h.get(f"/api/v1/wishlist/tracks?tralbum_id={P_CAPPED}&tralbum_type=a")
    statuses = [t["status"] for t in page["tracks"]]
    assert statuses == ["capped", "playable"], statuses
    # Asked to play it anyway, the daemon refuses and queues nothing.
    # (queue/clear keeps the current track, so check only that the capped
    # one never appears.)
    h.post("/api/v1/player/queue/clear")
    refused = h._req_status("/api/v1/player/play-files", {"ids": [ids[0]]})
    assert refused == 409, f"play-files answered {refused}"
    queued = [t["id"] for t in h.queue()["tracks"]]
    assert ids[0] not in queued, queued
    single = h._req_status("/api/v1/player/queue/add", {"id": ids[0]})
    assert single == 409, f"queue/add answered {single}"
    return "nudge on the first play, capped after one clean end, then refused"


def check_11_repeat_single_stops_at_the_limit(h: Harness) -> str:
    """KAMP-820: repeat single must not replay a track past its limit."""
    ids = h.materialize(P_REPEAT_CAPPED)  # one track, limit 2
    tid = ids[0]
    h.post("/api/v1/player/repeat", {"mode": "single"})
    try:
        h.post("/api/v1/player/play-files", {"ids": [tid], "start_index": 0})
        wait_until(lambda: _path_is(h, P_REPEAT_CAPPED, 1), 10, "mpv to load it")
        # Play 1 of 2 is not the last: its replay is armed, so it loops gaplessly.
        wait_until(
            lambda: len(h.engine()["playlist"]) == 2, 10, "slot 1 to hold the replay"
        )
        wait_until(
            lambda: h.stats([tid])["play_counts"][tid] == 1, 30, "the first play to end"
        )
        assert h.engine()["playing"], "repeat single stopped under the limit"
        # Play 2 of 2 is the last free one: nothing armed behind it.
        time.sleep(2)  # file-loaded re-primes the lookahead after the loop
        eng = h.engine()
        assert len(eng["playlist"]) == 1, f"the replay was armed: {eng['playlist']}"
        wait_until(
            lambda: h.stats([tid])["play_counts"][tid] == 2,
            30,
            "the second play to end",
        )
        wait_until(lambda: not h.engine()["playing"], 5, "playback to stop")
        time.sleep(3)  # it stays stopped: no third play starting late
        assert not h.engine()["playing"], "playback resumed past the limit"
        assert h.stats([tid])["play_counts"][tid] == 2
        q = h.queue()
        assert q["tracks"][q["position"]]["id"] == tid, q
        limit = h.get("/api/v1/player/state").get("streaming_limit") or {}
        assert limit.get("capped") is True, limit
    finally:
        h.post("/api/v1/player/repeat", {"mode": "off"})
    return "looped once under the limit, then stopped on the capped track"


def check_1_materialize(h: Harness) -> str:
    first = h.materialize(P_ONE)
    before = h.stats(first)
    again = h.materialize(P_ONE)
    after = h.stats(again)
    assert again == first, (first, again)
    assert after["sources"] == before["sources"] == len(first), (before, after)
    assert after["play_counts"] == before["play_counts"], (before, after)
    return f"same {len(first)} ids, {after['sources']} source rows, stats kept"


CHECKS: list[tuple[int, Callable[[Harness], str]]] = [
    (2, check_2_gapless),
    (3, check_3_counts),
    (4, check_4_play_next_order),
    (5, check_5_refresh),
    (7, check_7_art),
    (8, check_8_library_surfaces),
    (9, check_9_unavailable_never_queues),
    (10, check_10_streaming_limit),
    (11, check_11_repeat_single_stops_at_the_limit),
    (1, check_1_materialize),  # after 3, so there are play counts to keep
    (6, check_6_restart),  # last: it restarts the server
]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--only", default="", help="comma-separated check numbers")
    ap.add_argument("--keep", action="store_true", help="keep the scratch HOME")
    args = ap.parse_args()
    only = {int(x) for x in args.only.split(",") if x.strip()}
    if not shutil.which("mpv") or not shutil.which("ffmpeg"):
        raise SystemExit("needs mpv and ffmpeg on PATH")

    home = Path(tempfile.mkdtemp(prefix="kamp-809-playback-"))
    h = Harness(home)

    def _bail(*_a: Any) -> None:
        h.stop()
        raise SystemExit(130)

    signal.signal(signal.SIGINT, _bail)
    signal.signal(signal.SIGTERM, _bail)
    failed = 0
    try:
        h.start()
        for num, fn in CHECKS:
            if only and num not in only:
                continue
            try:
                print(f"PASS {num}: {fn(h)}", flush=True)
            except (AssertionError, urllib.error.HTTPError) as exc:
                failed += 1
                print(f"FAIL {num}: {exc}", flush=True)
    finally:
        h.stop()
        if args.keep:
            print(f"scratch HOME kept at {home}")
        else:
            shutil.rmtree(home, ignore_errors=True)
    print("FAILED" if failed else "ALL PASSED", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    os.environ.pop("KAMP_DEV", None)
    sys.exit(main())
