"""KAMP-861 harness: one MusicBrainz broker for the whole daemon.

A real daemon (``IsolatedDaemon``, scratch state) imports synthetic albums
while the album-edit picker asks MusicBrainz too. MusicBrainz is the
tag-compare stand-in behind a scratch ``CacheServer``, whose ingress log
has the time, User-Agent and status of every request, hits included. The
harness guard points musicbrainzngs at that cache in every process
(``KAMP_HARNESS_MB_HOST``) and records which pid connects to it
(``markers/mb-connects.<pid>``). Nothing reaches musicbrainz.org.

    python -m scripts.harness.examples.kamp861_mb_broker --tree branch
    python -m scripts.harness.examples.kamp861_mb_broker --controls

Phases:

0. one album is imported, so the picker has an album to look up;
1. a steady burst: four albums dropped at once, and three picker lookups
   while they import (B1, B2, B3);
2. a restart, separate from phase 1: two more albums, and the broker is
   SIGKILLed after its first served request (B4).

Checks (every one is reported; a check that can't run is a FAIL):

- B1 one client: in phase 1 every connect to the cache came from the
  broker's pid; enqueued and served counts equal the cache ingress count;
  every ingress request carries the product User-Agent.
- B2 rate: consecutive phase-1 ingress start times are >= 0.9 s apart,
  and daemon.log shows at least two pipelines overlapping.
- B3 priority: no batch request enqueued before a picker request is
  served between its enqueue and its serve, except the one in flight; the
  picker waits <= 2.5 s.
- B4 restart: the supervisor restarts the broker on the same endpoint,
  later requests are served by the new pid, fallback connects (from other
  pids) fall inside the restart window, and nothing is quarantined.
- B5 no live traffic: every process that reached the cache carries the
  guard marker, and the cache's only upstream is the stand-in.
- B6 tags unchanged: every library file's tags equal origin/main's run.

``--controls`` runs origin/main (must fail B1-B4: no broker), a FIFO
priority mutant (must fail B3) and a no-restart supervisor mutant (must
fail B4), each checked to fail exactly that.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import signal
import sys
import tempfile
import time
import urllib.parse
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from ..controls import Outcome, check_controls, mutant, worktree
from ..daemon import IsolatedDaemon
from ..isolation import REPO_ROOT, ScratchLayout
from ..tagcompare.evidence import _BAND as EVIDENCE_BAND
from ..tagcompare.evidence import _LENGTHS_MS, EvidenceControl, _release_obj
from ..tagcompare.mbcache import CacheRequest, CacheServer, MusicBrainzCache
from ..tagcompare.reader import audio_files, read_tags, write_mp3_tags, write_silent_mp3
from ..tagcompare.standin import Catalogue, StandInMusicBrainz
from kamp_core.album_tags import TrackTags

B1 = "B1 one client"
B2 = "B2 rate"
B3 = "B3 priority"
B4 = "B4 restart"
B5 = "B5 no live traffic"
B6 = "B6 tags unchanged"
CHECKS = [B1, B2, B3, B4, B5, B6]

MAIN_TREE = "origin/main"

#: label -> (file, old, new); each ``old`` must occur exactly once at HEAD.
MUTANTS: dict[str, tuple[str, str, str]] = {
    "mutant-fifo-priority": (
        "kamp_daemon/mb_broker.py",
        "        state.queue.put((req.priority, req.seq, req))\n",
        "        state.queue.put((0, req.seq, req))\n",
    ),
    "mutant-no-restart": (
        "kamp_daemon/mb_broker.py",
        "            if self._stop.is_set() or reason is None:\n",
        "            if True:\n",
    ),
}

#: Written before the first run. origin/main has no broker: every worker
#: is its own client at its own 1 req/s, nothing is enqueued, and there is
#: nothing to restart. B5 and B6 hold there (B6 is its own reference).
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    MAIN_TREE: {B1, B2, B3, B4},
    "mutant-fifo-priority": {B3},
    "mutant-no-restart": {B4},
}

#: The stand-in release's own artist, so the files agree with it. KAMP-862
#: removed the conflict gate: files saying "Broker Check Band" against a
#: release by the evidence band used to be gated (left alone), and are now
#: written, so the harness lost track of its albums under the old name.
_BAND = EVIDENCE_BAND
_ALBUMS = ("Zero", "One", "Two", "Three", "Four", "Five", "Six")
#: Phase 2's albums are long, so their imports outlast a broker restart
#: (the first run's 4-track albums finished in fallback before it). The
#: release lengths come from the evidence module, which has eight.
_RESTART_TRACKS = len(_LENGTHS_MS)
STANDIN_UA = "kamp-harness-broker/0 ( loopback stand-in only )"

#: The picker's patience behind one in-flight import request (rate limit
#: wait plus the request itself), from the plan.
PICKER_WAIT_S = 2.5


def _spec(i: int) -> EvidenceControl:
    tracks = _RESTART_TRACKS if i >= 5 else 4
    return EvidenceControl(
        f"BK{i}", 60 + i, f"Broker Check {_ALBUMS[i]}", "auto_fix", tracks=tracks
    )


SPECS = [_spec(i) for i in range(len(_ALBUMS))]


def catalogue() -> Catalogue:
    return Catalogue.of(_release_obj(s, s.release) for s in SPECS)


def write_album(spec: EvidenceControl, dest: Path) -> None:
    """Untagged by MBID, titled as the release: tier 1 finds it.

    Track 1 is 4 s long: the release is still a full match, but not one the
    album search alone settles (KAMP-894). Every check here needs imports
    that take a request per track; settled ones are over in two.
    """
    for i in range(1, spec.tracks + 1):
        path = dest / f"{i:02d} - {spec.title(i)}.mp3"
        write_silent_mp3(path, _LENGTHS_MS[i - 1] + (4000 if i == 1 else 0))
        write_mp3_tags(
            path,
            TrackTags(
                rel_path="",
                album=spec.album,
                album_artist=_BAND,
                artist=_BAND,
                title=spec.title(i),
                track_number=i,
                track_total=spec.tracks,
                date="2010-06-01",
            ),
        )


# ---------------------------------------------------------------- log reading

_TS = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)  ")
_STARTED = re.compile(r"MusicBrainz broker started pid=(\d+)")
_ENQ = re.compile(r"mb-broker: enqueued seq=(\d+) priority=(\d+)")
_SERVED = re.compile(r"mb-broker: served seq=(\d+) waited=([\d.]+)s")
_PIPE_START = re.compile(r"Pipeline started for (.+)$")
_MOVED = re.compile(r"Moved (.+) → ")


def log_time(line: str) -> float | None:
    m = _TS.match(line)
    return time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")) if m else None


def broker_pids(lines: Iterable[str]) -> list[int]:
    return [int(m.group(1)) for line in lines for m in [_STARTED.search(line)] if m]


def pipelines_overlap(lines: Sequence[str], albums: Sequence[str]) -> int:
    """How many of *albums* were importing at once at the busiest moment
    (from "Pipeline started" to the album's last "Moved", whole seconds)."""
    spans: dict[str, list[float]] = {}
    for line in lines:
        t = log_time(line)
        if t is None:
            continue
        for album in albums:
            if album not in line:
                continue
            if _PIPE_START.search(line) or _MOVED.search(line):
                spans.setdefault(album, [t, t])[1] = t
    best = 0
    for a, (start, _) in spans.items():
        best = max(best, sum(1 for s, e in spans.values() if s <= start <= e))
    return best


def check_rate(ats: Sequence[float], overlap: int) -> Outcome:
    gaps = [b - a for a, b in zip(ats, ats[1:])]
    if overlap < 2:
        return Outcome(B2, "FAIL", f"only {overlap} pipeline(s) at once; not a burst")
    if len(gaps) < 3:
        return Outcome(B2, "FAIL", f"{len(ats)} requests: too few to judge")
    worst = min(gaps)
    return Outcome(
        B2,
        "PASS" if worst >= 0.9 else "FAIL",
        f"{len(ats)} requests, {overlap} pipelines at once, min gap {worst:.2f}s",
    )


def check_priority(lines: Sequence[str]) -> Outcome:
    """B3, from the broker's enqueue and serve lines in log order."""
    events: list[tuple[str, int, int, float]] = []  # kind, seq, priority, waited
    priority: dict[int, int] = {}
    for line in lines:
        m = _ENQ.search(line)
        if m:
            seq, prio = int(m.group(1)), int(m.group(2))
            priority[seq] = prio
            events.append(("enq", seq, prio, 0.0))
            continue
        m = _SERVED.search(line)
        if m:
            seq = int(m.group(1))
            events.append(("served", seq, priority.get(seq, -1), float(m.group(2))))
    picks = [seq for kind, seq, prio, _ in events if kind == "enq" and prio == 0]
    if not picks:
        return Outcome(B3, "FAIL", "no picker request reached the broker")
    problems = []
    worst_wait = 0.0
    for pick in picks:
        enq_at = next(i for i, e in enumerate(events) if e[0] == "enq" and e[1] == pick)
        served_at = next(
            (i for i, e in enumerate(events) if e[0] == "served" and e[1] == pick),
            None,
        )
        if served_at is None:
            problems.append(f"picker seq={pick} never served")
            continue
        worst_wait = max(worst_wait, events[served_at][3])
        jumped = [
            e[1]
            for e in events[enq_at + 1 : served_at]
            if e[0] == "served" and e[2] == 1 and e[1] < pick
        ]
        if len(jumped) > 1:  # one may have been in flight already
            problems.append(f"picker seq={pick} waited behind batch {jumped}")
    if worst_wait > PICKER_WAIT_S:
        problems.append(f"the picker waited {worst_wait:.2f}s")
    return Outcome(
        B3,
        "FAIL" if problems else "PASS",
        "; ".join(problems)
        or f"{len(picks)} picker requests, max wait {worst_wait:.2f}s",
    )


def read_connects(markers: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for path in sorted(markers.glob("mb-connects.*")):
        out += [json.loads(x) for x in path.read_text("utf-8").splitlines() if x]
    return sorted(out, key=lambda c: float(c["t"]))


def library_tags(root: Path) -> dict[str, dict[str, Any]]:
    tags = {}
    for p in audio_files(root):
        rel = p.relative_to(root).as_posix()
        tags[rel] = dataclasses.asdict(read_tags(p, rel))
    return tags


# ---------------------------------------------------------------- the run


class _Daemon(IsolatedDaemon):
    """An IsolatedDaemon whose every process talks to the loopback cache."""

    def __init__(self, *args: Any, mb_host: str, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.mb_host = mb_host

    def _child_env(self, env: dict[str, str]) -> dict[str, str]:
        return dict(env, KAMP_HARNESS_MB_HOST=self.mb_host)


def _wait(predicate: Callable[[], bool], timeout: float, what: str) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.2)
    print(f"  timed out waiting for {what}", flush=True)
    return False


class TreeRun:
    def __init__(self, label: str, code_dir: Path, scratch: Path) -> None:
        self.label = label
        self.code_dir = code_dir
        self.scratch = scratch
        self.layout = ScratchLayout(scratch / "run")

    def log_lines(self) -> list[str]:
        logs = self.layout.daemon_log.parent
        lines: list[str] = []
        for p in sorted(logs.glob("daemon.log*"), reverse=True):  # .1 is older
            lines += p.read_text("utf-8", errors="replace").splitlines()
        return lines

    def drop(self, daemon: IsolatedDaemon, specs: Sequence[EvidenceControl]) -> None:
        staged = self.scratch / "staged"
        for s in specs:
            write_album(s, staged / s.album)
        for s in specs:  # rename: the watcher never sees a half-written album
            (staged / s.album).rename(self.layout.watch / s.album)

    def imported(self, daemon: IsolatedDaemon, spec: EvidenceControl) -> bool:
        query = urllib.parse.urlencode({"album_artist": _BAND, "album": spec.album})
        try:
            return len(daemon.api.get(f"/api/v1/tracks?{query}")) == spec.tracks
        except Exception:  # noqa: BLE001 - not yet, or the daemon is busy
            return False

    def run(self) -> tuple[list[Outcome], dict[str, dict[str, Any]]]:
        results: dict[str, Outcome] = {}
        with ExitStack() as stack:
            standin = stack.enter_context(StandInMusicBrainz(catalogue()))
            cache = stack.enter_context(
                MusicBrainzCache(
                    self.scratch / "cache",
                    offline=False,
                    upstream=standin.url,
                    user_agent=STANDIN_UA,
                    min_interval=0.0,
                )
            )
            server = stack.enter_context(CacheServer(cache))
            daemon = stack.enter_context(
                _Daemon(
                    self.layout,
                    code_dir=self.code_dir,
                    mb_host=f"127.0.0.1:{server.port}",
                )
            )
            log = daemon.log
            banner = next(x for x in self.log_lines() if "(Python " in x)
            version = banner.split("  kamp ", 1)[1].split(" ", 1)[0]
            expected_ua = f"kamp/{version} python-musicbrainzngs/"

            # Phase 0: an album the picker can look up.
            self.drop(daemon, SPECS[:1])
            _wait(lambda: self.imported(daemon, SPECS[0]), 120, "album 0")
            time.sleep(1.5)

            # Phase 1: a burst of four imports, and the picker meanwhile.
            p1_mark, p1_ingress = log.mark(), len(server.requests)
            p1_t0 = time.time()
            burst = SPECS[1:5]
            self.drop(daemon, burst)
            _wait(
                lambda: len(log.lines_since(p1_mark, "Pipeline started")) >= 2,
                60,
                "two pipelines",
            )
            time.sleep(2.0)  # let the imports queue up behind each other
            query = urllib.parse.urlencode(
                {"album_artist": _BAND, "album": SPECS[0].album}
            )
            for _ in range(3):
                try:
                    daemon.api.get(f"/api/v1/albums/musicbrainz?{query}")
                except Exception as exc:  # noqa: BLE001 - reported by B3
                    print(f"  picker lookup failed: {exc}", flush=True)
                time.sleep(0.5)
            _wait(lambda: all(self.imported(daemon, s) for s in burst), 240, "burst")
            time.sleep(2.0)  # the broker's log records drain asynchronously
            p1_t1 = time.time()
            p1_lines = log.lines_since(p1_mark)
            p1_req = server.requests_since(p1_ingress)

            # Phase 2: a restart mid-import.
            p2_mark, p2_ingress = log.mark(), len(server.requests)
            pids_before = broker_pids(self.log_lines())
            rest = SPECS[5:7]
            self.drop(daemon, rest)
            killed_at = 0.0
            if pids_before and _wait(
                lambda: bool(log.lines_since(p2_mark, "mb-broker: served")),
                60,
                "a served request in phase 2",
            ):
                os.kill(pids_before[-1], signal.SIGKILL)
                killed_at = time.time()
            _wait(lambda: all(self.imported(daemon, s) for s in rest), 240, "rest")
            time.sleep(2.0)
            p2_lines = log.lines_since(p2_mark)
            p2_req = server.requests_since(p2_ingress)
            all_lines = self.log_lines()
            connects = read_connects(self.layout.markers)
            quarantined = sorted(
                p.name for p in (self.layout.watch / "errors").glob("*")
            )
            guarded = {
                int(p.name.rsplit(".", 1)[1])
                for p in self.layout.markers.glob("harness-loaded.*")
            }
            tags = library_tags(daemon.library_root)

        pids = broker_pids(all_lines)
        results[B1] = self._b1(
            p1_lines, p1_req, connects, p1_t0, p1_t1, pids, expected_ua
        )
        overlap = pipelines_overlap(p1_lines, [s.album for s in burst])
        results[B2] = check_rate([r.at for r in p1_req], overlap)
        results[B3] = check_priority(p1_lines)
        results[B4] = self._b4(
            p2_lines, p2_req, connects, killed_at, pids_before, pids, quarantined
        )
        reached = {int(c["pid"]) for c in connects}
        unguarded = sorted(reached - guarded)
        upstream_ok = cache.upstream == standin.url and all(
            ua == STANDIN_UA for ua in standin.user_agents
        )
        results[B5] = Outcome(
            B5,
            "PASS" if reached and not unguarded and upstream_ok else "FAIL",
            f"{len(reached)} pids reached the cache, unguarded {unguarded},"
            f" stand-in upstream only: {upstream_ok}",
        )
        return [results[name] for name in CHECKS[:-1]], tags

    def _b1(
        self,
        lines: Sequence[str],
        reqs: Sequence[CacheRequest],
        connects: Sequence[dict[str, Any]],
        t0: float,
        t1: float,
        pids: Sequence[int],
        expected_ua: str,
    ) -> Outcome:
        window = [c for c in connects if t0 <= float(c["t"]) <= t1]
        by = sorted({(int(c["pid"]), str(c["name"])) for c in window})
        enq = sum(1 for x in lines if _ENQ.search(x))
        served = sum(1 for x in lines if _SERVED.search(x))
        bad_ua = sorted(
            {r.user_agent for r in reqs if not r.user_agent.startswith(expected_ua)}
        )
        problems = []
        if not pids:
            problems.append("no broker started")
        if not window or any(pid not in pids for pid, _ in by):
            problems.append(f"connects from {by}")
        if not (enq == served == len(reqs)):
            problems.append(f"enqueued {enq}, served {served}, ingress {len(reqs)}")
        if bad_ua:
            problems.append(f"user agents {bad_ua}, expected {expected_ua}*")
        detail = "; ".join(problems) or (
            f"{len(reqs)} requests, all from broker pid {by[0][0]} ({by[0][1]})"
        )
        return Outcome(B1, "FAIL" if problems else "PASS", detail)

    def _b4(
        self,
        lines: Sequence[str],
        reqs: Sequence[CacheRequest],
        connects: Sequence[dict[str, Any]],
        killed_at: float,
        before: Sequence[int],
        pids: Sequence[int],
        quarantined: Sequence[str],
    ) -> Outcome:
        problems = []
        new = [p for p in pids if p not in before]
        if not killed_at:
            problems.append("no broker to kill")
        if not any("MusicBrainz broker exited code=" in x for x in lines):
            problems.append("no restart logged")
        if not new:
            problems.append("no new broker pid")
        served_after = sum(1 for x in lines if _SERVED.search(x))
        ready = [log_time(x) for x in lines if _STARTED.search(x)]
        ready_at = max((t for t in ready if t is not None), default=0.0)
        late = [c for c in connects if float(c["t"]) > killed_at]
        fallback = [c for c in late if int(c["pid"]) not in pids]
        outside = [c for c in fallback if float(c["t"]) > ready_at + 2.0]
        if new and not any(int(c["pid"]) in new for c in late):
            problems.append("the new broker served nothing")
        if outside:
            problems.append(f"{len(outside)} fallback connect(s) after the restart")
        if quarantined:
            problems.append(f"quarantined {list(quarantined)}")
        detail = "; ".join(problems) or (
            f"restarted as pid {new[-1]}; {len(fallback)} fallback connect(s) in the"
            f" window; {served_after} served lines; {len(reqs)} requests"
        )
        return Outcome(B4, "FAIL" if problems else "PASS", detail)


def run_label(
    label: str, scratch: Path, reference: dict[str, dict[str, Any]] | None
) -> tuple[list[Outcome], dict[str, dict[str, Any]]]:
    print(f"[{label}] starting", flush=True)
    with ExitStack() as stack:
        if label == "branch":
            code = REPO_ROOT
        elif label == MAIN_TREE:
            code = stack.enter_context(worktree(MAIN_TREE, scratch / "trees"))
        else:
            path, old, new = MUTANTS[label]
            code = stack.enter_context(mutant(path, old, new, scratch / "trees"))
        outcomes, tags = TreeRun(label, code, scratch / label.replace("/", "-")).run()
    if reference is None:
        outcomes.append(Outcome(B6, "PASS", "the reference run (origin/main)"))
    else:
        differ = sorted(
            k for k in set(tags) | set(reference) if tags.get(k) != reference.get(k)
        )
        outcomes.append(
            Outcome(
                B6,
                "FAIL" if differ or not tags else "PASS",
                f"{len(tags)} files; differing {differ[:5]}",
            )
        )
    for o in outcomes:
        print(f"  [{label}] {o.result:4}  {o.name}: {o.detail}", flush=True)
    return outcomes, tags


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--tree", choices=sorted(EXPECTED_FAILURES))
    group.add_argument("--controls", action="store_true")
    ap.add_argument("--scratch", type=Path, default=None)
    args = ap.parse_args(argv)
    scratch = (
        args.scratch or Path(tempfile.mkdtemp(prefix="kamp-861-broker-"))
    ).resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    print(f"scratch: {scratch} (kept)", flush=True)
    # origin/main first: its library tags are B6's reference.
    labels = [MAIN_TREE, *(k for k in EXPECTED_FAILURES if k != MAIN_TREE)]
    if not args.controls:
        labels = [MAIN_TREE] if args.tree == MAIN_TREE else [MAIN_TREE, args.tree]
    results: dict[str, list[Outcome]] = {}
    reference: dict[str, dict[str, Any]] | None = None
    for label in labels:
        results[label], tags = run_label(label, scratch, reference)
        if label == MAIN_TREE:
            reference = tags
    (scratch / "results.json").write_text(
        json.dumps({k: [o.__dict__ for o in v] for k, v in results.items()}, indent=1),
        encoding="utf-8",
    )
    if not args.controls:
        failed = [o.name for o in results[args.tree] if not o.passed]
        expected = EXPECTED_FAILURES[args.tree]
        print(f"[{args.tree}] failed {failed}, expected {sorted(expected)}")
        return 0 if set(failed) == expected else 1
    check_controls(results, EXPECTED_FAILURES, expected_names=CHECKS)
    print("KAMP-861 broker harness: every tree failed exactly what it must")
    return 0


if __name__ == "__main__":
    sys.exit(main())
