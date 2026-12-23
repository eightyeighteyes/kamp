"""KAMP-793 harness: Previous restarts the track or steps back (worked example).

The throwaway harness that verified PR #897, ported onto ``scripts.harness``
(KAMP-815). It drives a real daemon and mpv over the HTTP API only, records
WebSocket events, and reads gapless from daemon.log.

    python -m scripts.harness.examples.kamp793_previous --tree branch
    python -m scripts.harness.examples.kamp793_previous --tree ref:1a26797c^
    python -m scripts.harness.examples.kamp793_previous --tree mutant
    python -m scripts.harness.examples.kamp793_previous --controls

``--controls`` runs all three and checks each failed exactly what it must:
the branch nothing; ``1a26797c^`` (before the fix) the 9 changed behaviours
and none of the 3 unchanged ones; the mutant (lookahead re-arm removed) only
the gapless scenario, with ``had_lookahead=False``. A control that passes is
an error (``HarnessCannotFail``), not a green run.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any

# Relative, so mypy sees one package however it is invoked; run this file
# with `python -m scripts.harness.examples.kamp793_previous` from the repo
# root. A ticket script in the scratchpad imports `from scripts.harness ...`.
from .. import (
    REPO_ROOT,
    ApiClient,
    ControlMismatch,
    IsolatedDaemon,
    Outcome,
    Scenario,
    SyntheticLibrary,
    build_library,
    check_controls,
    mutant,
    run_scenarios,
    summarize,
    worktree,
)

TRACK_SECS = 40  # well past the 10 s gapless guard window
ARTIST = "Harness"
ALBUMS = {"AlbumA": 4, "AlbumB": 2}

#: The commit before the fix: the positive control.
BEFORE_FIX = "1a26797c^"

#: The mutation: drop the lookahead re-arm from Previous's restart branch.
MUTANT_FILE = "kamp_core/server.py"
MUTANT_LINE = "            engine.preload_next(queue.peek_next(), retry=True)\n"

State = dict[str, Any]


# ---------------------------------------------------------------- helpers


def _title(s: State) -> str | None:
    track = s.get("current_track") or {}
    return track.get("title")


def check(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def play(api: ApiClient, album: str, index: int, repeat: str = "off") -> None:
    api.post("/api/v1/player/repeat", {"mode": repeat})
    api.post(
        "/api/v1/player/play",
        {"album_artist": ARTIST, "album": album, "track_index": index},
    )
    want = SyntheticLibrary.title_for(album, index)
    api.wait_for(
        lambda s: s["playing"] and _title(s) == want and s["duration"] > 0,
        20,
        f"{want} playing",
    )


def at_least(api: ApiClient, secs: float) -> None:
    api.wait_for(lambda s: s["position"] >= secs, secs + 10, f"position >= {secs}")


def early(api: ApiClient) -> float:
    """Wait until inside (0.3, 1.5) s, the 'just started' window."""
    s = api.wait_for(lambda s: 0.3 < s["position"] < 1.5, 10, "early window")
    return float(s["position"])


def restarted(api: ApiClient, title: str, before: float, playing: bool = True) -> str:
    time.sleep(0.5)
    s = api.state()
    check(_title(s) == title, f"expected {title!r} restarted, now on {_title(s)!r}")
    check(
        s["position"] < 1.2,
        f"expected restart near 0, position {s['position']:.2f} (was {before:.2f})",
    )
    check(s["playing"] == playing, f"expected playing={playing}, got {s['playing']}")
    return f"{title} @ {before:.2f}s -> {s['position']:.2f}s"


def stepped(api: ApiClient, title: str) -> str:
    api.wait_for(lambda s: _title(s) == title, 5, f"step to {title}")
    s = api.wait_for(lambda s: s["playing"] and s["duration"] > 0, 10, f"{title} on")
    check(s["position"] < 2.0, f"{title} should start near 0: {s['position']:.2f}")
    return f"-> {title} @ {s['position']:.2f}s"


# ---------------------------------------------------------------- scenarios


def s_restart_first_track(d: IsolatedDaemon) -> str:
    """The reported bug: track 1, a few seconds in, Previous did nothing."""
    with d.recorder() as ws:
        play(d.api, "AlbumA", 0)
        at_least(d.api, 3.0)
        before = d.api.state()["position"]
        t0 = time.time()
        d.api.post("/api/v1/player/prev")
        out = restarted(d.api, "AlbumA 1", before)
        n = ws.count("track.changed", t0, time.time() + 0.01)
    check(n == 0, f"restart broadcast track.changed x{n}")
    return out + ", no track.changed"


def s_restart_mid_album(d: IsolatedDaemon) -> str:
    play(d.api, "AlbumA", 2)
    at_least(d.api, 3.0)
    before = d.api.state()["position"]
    d.api.post("/api/v1/player/prev")
    return restarted(d.api, "AlbumA 3", before)


def s_step_back_early(d: IsolatedDaemon) -> str:
    with d.recorder() as ws:
        play(d.api, "AlbumA", 2)
        early(d.api)
        t0 = time.time()
        d.api.post("/api/v1/player/prev")
        out = stepped(d.api, "AlbumA 2")
        n = ws.count("track.changed", t0, time.time() + 0.01)
    # Positive control for the recorder: a real step DOES broadcast, so the
    # restart scenario's "no track.changed" can't pass on a deaf socket.
    check(n >= 1, "recorder saw no track.changed for a real step")
    return out + f", track.changed x{n}"


def s_first_track_early_restarts(d: IsolatedDaemon) -> str:
    play(d.api, "AlbumA", 0)
    d.api.wait_for(lambda s: 1.2 < s["position"] < 1.8, 10, "position in (1.2, 1.8)")
    before = d.api.state()["position"]
    d.api.post("/api/v1/player/prev")
    return restarted(d.api, "AlbumA 1", before)


def s_single_always_restarts(d: IsolatedDaemon) -> str:
    play(d.api, "AlbumA", 2, repeat="single")
    d.api.wait_for(lambda s: 1.2 < s["position"] < 1.8, 10, "position in (1.2, 1.8)")
    before = d.api.state()["position"]
    d.api.post("/api/v1/player/prev")
    first = restarted(d.api, "AlbumA 3", before)
    at_least(d.api, 3.0)
    before = d.api.state()["position"]
    d.api.post("/api/v1/player/prev")
    return first + "; " + restarted(d.api, "AlbumA 3", before)


def _two_album_queue(api: ApiClient, repeat: str) -> None:
    play(api, "AlbumA", 0, repeat=repeat)
    api.post(
        "/api/v1/player/queue/add-album", {"album_artist": ARTIST, "album": "AlbumB"}
    )


def s_album_wrap(d: IsolatedDaemon) -> str:
    _two_album_queue(d.api, "album")
    early(d.api)
    d.api.post("/api/v1/player/prev")
    return stepped(d.api, "AlbumA 4")


def s_queue_wrap(d: IsolatedDaemon) -> str:
    _two_album_queue(d.api, "queue")
    early(d.api)
    d.api.post("/api/v1/player/prev")
    return stepped(d.api, "AlbumB 2")


def s_paused_restart(d: IsolatedDaemon) -> str:
    play(d.api, "AlbumA", 2)
    at_least(d.api, 3.0)
    d.api.post("/api/v1/player/pause")
    d.api.wait_for(lambda s: not s["playing"], 5, "paused")
    before = d.api.state()["position"]
    d.api.post("/api/v1/player/prev")
    out = restarted(d.api, "AlbumA 3", before, playing=False)
    time.sleep(1.0)
    s = d.api.state()
    check(
        s["position"] < 0.5 and not s["playing"],
        f"paused restart drifted: {s['position']:.2f}",
    )
    return out + ", still paused"


def s_media_key(d: IsolatedDaemon) -> str:
    play(d.api, "AlbumA", 2)
    at_least(d.api, 3.0)
    before = d.api.state()["position"]
    d.api.post("/api/v1/player/transport", {"action": "prev"})
    return restarted(d.api, "AlbumA 3", before)


def s_double_tap(d: IsolatedDaemon) -> str:
    play(d.api, "AlbumA", 2)
    at_least(d.api, 3.0)
    d.api.post("/api/v1/player/prev")
    d.api.post("/api/v1/player/prev")
    return stepped(d.api, "AlbumA 2")


def s_near_end_keeps_gapless(d: IsolatedDaemon) -> str:
    """Restart from inside the guard window, then let the track end naturally:
    the transition must still be gapless (slot 1 re-armed)."""
    play(d.api, "AlbumA", 1)
    at_least(d.api, 1.0)
    d.api.post("/api/v1/player/seek", {"position": TRACK_SECS - 6})  # in window
    d.api.wait_for(lambda s: s["position"] >= TRACK_SECS - 6, 5, "seek landed")
    time.sleep(0.5)
    d.api.post("/api/v1/player/prev")
    restarted(d.api, "AlbumA 2", TRACK_SECS - 5.5)
    # Outside the guard window, so this seek removes nothing; only the
    # restart's re-arm can have put AlbumA 3 in slot 1.
    d.api.post("/api/v1/player/seek", {"position": TRACK_SECS - 13})
    mark = d.log.mark()
    d.api.wait_for(lambda s: _title(s) == "AlbumA 3", 25, "natural EOF into AlbumA 3")
    time.sleep(0.5)
    lines = [
        line
        for line in d.log.lines_since(mark, contains="eof: had_lookahead=")
        if "firing" in line
    ]
    check(bool(lines), "no eof line in daemon.log")
    check(
        "had_lookahead=True" in lines[0],
        f"transition was not gapless: {lines[0].strip()}",
    )
    return "restart in guard window -> EOF had_lookahead=True"


def s_restore_then_previous(d: IsolatedDaemon) -> str:
    """Restart the daemon on a track left at 0:15: Previous before pressing
    play restarts that track, and the restore offset doesn't land afterwards."""
    play(d.api, "AlbumA", 2)
    d.api.post("/api/v1/player/seek", {"position": 15.0})
    d.api.post("/api/v1/player/pause")
    time.sleep(7)  # position is persisted every 5 s
    d.restart(hard=True)
    s = d.api.wait_for(lambda s: _title(s) == "AlbumA 3", 20, "restored track")
    restored = max(float(s["position"]), 0.0)
    d.api.post("/api/v1/player/prev")
    time.sleep(1.5)
    s = d.api.state()
    check(
        _title(s) == "AlbumA 3",
        f"after restore, Previous moved to {_title(s)!r} (restored @ {restored:.2f}s)",
    )
    check(s["position"] < 0.5, f"restore offset landed after restart: {s['position']}")
    check(not s["playing"], "restart after restore started playback")
    return f"restored AlbumA 3 (pos read {restored:.2f}s) -> stays, paused"


GAPLESS = "restart near end keeps gapless"
RESTORE = "restore, then Previous before play"

SCENARIOS = [
    Scenario("first track >=2s restarts (reported bug)", s_restart_first_track),
    Scenario("mid-album >=2s restarts", s_restart_mid_album),
    Scenario("<2s steps back", s_step_back_early),
    Scenario("first track <2s, repeat off, restarts", s_first_track_early_restarts),
    Scenario("repeat single always restarts", s_single_always_restarts),
    Scenario("repeat album wraps to last of album", s_album_wrap),
    Scenario("repeat queue wraps to last of queue", s_queue_wrap),
    Scenario("paused restart stays paused", s_paused_restart),
    Scenario("media key prev restarts", s_media_key),
    Scenario("double-tap: restart then step", s_double_tap),
    Scenario(GAPLESS, s_near_end_keeps_gapless),
    # Last: it restarts the daemon.
    Scenario(RESTORE, s_restore_then_previous),
]

#: Written down before any control run, from the diff of 1a26797c: before
#: the fix, Previous always stepped back (and did nothing on the first track
#: with Repeat off). Only the three stepping behaviours were unchanged.
UNCHANGED = {
    "<2s steps back",
    "repeat album wraps to last of album",
    "repeat queue wraps to last of queue",
}
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    f"ref:{BEFORE_FIX}": {s.name for s in SCENARIOS} - UNCHANGED,
    "mutant": {GAPLESS},
}


# ---------------------------------------------------------------- runner


def run_tree(
    label: str, code_dir: Path, scratch: Path, lib: SyntheticLibrary, only: str = ""
) -> list[Outcome]:
    def report(o: Outcome) -> None:
        print(f"[{label}] {o.result:<7} {o.name}: {o.detail}", flush=True)

    with IsolatedDaemon(
        scratch / label.replace(":", "_"), code_dir=code_dir, seed=lib
    ) as d:
        print(f"[{label}] daemon pid {d.pid} port {d.port} tree {code_dir}", flush=True)
        d.api.post("/api/v1/library/scan")
        d.api.post("/api/v1/player/volume", {"volume": 0})
        outcomes = run_scenarios(
            SCENARIOS, only=only, after_each=d.settle, report=report, d=d
        )
    print(f"[{label}] {summarize(outcomes)}", flush=True)
    return outcomes


def run_label(
    label: str, scratch: Path, lib: SyntheticLibrary, only: str
) -> list[Outcome]:
    """Run the scenarios on one tree: branch, ref:<rev>, or mutant."""
    with ExitStack() as stack:
        if label == "branch":
            code_dir = REPO_ROOT
        elif label.startswith("ref:"):
            code_dir = stack.enter_context(worktree(label[4:], scratch / "trees"))
        elif label == "mutant":
            code_dir = stack.enter_context(
                mutant(MUTANT_FILE, MUTANT_LINE, "", scratch / "trees")
            )
        else:
            raise SystemExit(f"unknown tree {label!r}")
        return run_tree(label, code_dir, scratch, lib, only)


def check_mutant_reason(outcomes: list[Outcome]) -> None:
    """The mutant must fail gapless for the right reason, not a timeout."""
    gapless = next(o for o in outcomes if o.name == GAPLESS)
    if "had_lookahead=False" not in gapless.detail:
        raise ControlMismatch(
            f"mutant failed gapless for another reason: {gapless.detail}"
        )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--tree", help="branch | ref:<rev> | mutant")
    group.add_argument("--controls", action="store_true")
    ap.add_argument("--scratch", type=Path, default=None)
    ap.add_argument("--only", default="", help="run scenarios whose name contains this")
    args = ap.parse_args(argv)

    scratch = (args.scratch or Path(tempfile.mkdtemp(prefix="kamp-793-"))).resolve()
    print(f"scratch: {scratch} (kept)")
    lib = build_library(
        scratch / "media" / "library", ALBUMS, artist=ARTIST, seconds=TRACK_SECS
    )

    labels = list(EXPECTED_FAILURES) if args.controls else [args.tree]
    results = {label: run_label(label, scratch, lib, args.only) for label in labels}
    (scratch / "results.json").write_text(
        json.dumps({k: [o.__dict__ for o in v] for k, v in results.items()}, indent=2),
        encoding="utf-8",
    )
    if not args.controls:
        return 0 if all(o.passed for o in results[args.tree]) else 1
    check_controls(results, EXPECTED_FAILURES)
    check_mutant_reason(results["mutant"])
    print("controls: every tree failed exactly what it must")
    return 0


if __name__ == "__main__":
    sys.exit(main())
