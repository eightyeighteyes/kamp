"""KAMP-895 harness: a busy MusicBrainz is asked again sooner, and not forever.

MusicBrainz is the tag-compare stand-in behind a scratch ``CacheServer``,
which refuses requests with a 503 and a Retry-After as each scenario says
and logs when every request arrived. The 1 request/s limit stays on and the
waits are real. Nothing reaches musicbrainz.org.

    python -m scripts.harness.examples.kamp895_busy_retries --tree branch
    python -m scripts.harness.examples.kamp895_busy_retries --controls
    python -m scripts.harness.examples.kamp895_busy_retries --compare

``--compare`` runs the tree before KAMP-895 and the branch and prints the
before/after table.

Lookups (``kamp895_lookup_child.py``: the tree's tagger and real broker
process, production's settings; one process per scenario, side by side):

- L1 retry-after: refused twice with Retry-After 5, each retry comes 5 s
  later plus at most a quarter.
- L2 floor: refused three times with Retry-After 0, no retry in under 1 s.
- L3 spacing: 20 lookups, three requests in four refused (seeded), and any
  two requests, of one lookup or two, arrive at least 0.9 s apart.
- L4 survival: at most one of those lookups fails.
- L5 budget: always refused, a lookup gives up after about 90 s and at most
  20 requests.
- L6 give up: Retry-After 30 is one request.
- L7 click: a pick refused with Retry-After 1, 3 and 10 ends inside 20 s,
  after at most 8 requests, and sends nothing in the 15 s after that.
- L8 queued click: a pick stuck behind a busy import sends nothing once its
  caller has stopped waiting (20 s). The import is through before the
  broker's own queue allowance (60 s) would drop the pick anyway.
- L9 mixed: 24 answers of 502, then only 503s: 32 requests at most.

Daemon (``IsolatedDaemon``, scratch state, needs port 47483):

- D1 import: an album imported while three requests in four are refused is
  written, not held.
- D2 pick: a review pick of a release that is always refused answers 503
  inside 20 s, after at most 8 requests, and sends nothing afterwards.
- D3 spacing: no two requests of that import under 0.9 s apart.

A check that can't run, or a scenario that refused nothing, is a FAIL.
Each tree's ``kamp_daemon`` path, and its broker process's, must be inside
that tree (KAMP-806).
"""

from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from ..controls import Outcome, check_controls, worktree
from ..isolation import REPO_ROOT, ScratchLayout, harness_env, port_in_use
from ..tagcompare.evidence import _mbid
from ..tagcompare.mbcache import Answer, CacheRequest, CacheServer, MusicBrainzCache
from ..tagcompare.standin import StandInMusicBrainz
from . import kamp845_review_api as k845
from . import kamp862_pipeline_decides as k862
from .kamp861_mb_broker import STANDIN_UA

CHILD = Path(__file__).with_name("kamp895_lookup_child.py")

#: origin/main just before KAMP-895, by commit so the control outlives it.
BEFORE_TREE = "5aff1cb4"

L1, L2, L3, L4, L5, L6, L7, L8, L9 = (f"L{n}" for n in range(1, 10))
D1, D2, D3 = "D1", "D2", "D3"
CHECKS = [L1, L2, L3, L4, L5, L6, L7, L8, L9, D1, D2, D3]

FOUND = _mbid(k862.H1.release)
OTHER = _mbid(k862.H5.release)
SEED = 895
SHARE = 0.75
LOOKUPS = 20
#: The Review API's wait for a pick (``review_api.FETCH_DEADLINE_S``).
CLICK_DEADLINE_S = 20.0
#: ``BrokerConfig.queue_allowance_s``: a call queued longer is never sent,
#: whatever its limits, which would hide a missing click limit (L8).
QUEUE_ALLOWANCE_S = 60.0
#: How long an ended click is watched: longer than any wait it could be in
#: (10 s and a quarter; 14 s before KAMP-895).
WATCH_S = 15.0
#: The limiter's 1 s, less what a loaded machine adds to one request.
MIN_GAP_S = 0.9

#: label -> [(file, old, new)]; each ``old`` must occur exactly once at HEAD.
MUTANTS: dict[str, list[tuple[str, str, str]]] = {
    "mutant-no-floor": [
        (
            "kamp_daemon/mb_retry.py",
            "    asked = max(retry_after or 0.0, floor)\n",
            "    asked = retry_after or 0.0\n",
        )
    ],
    "mutant-no-limiter-stamp": [
        (
            "kamp_daemon/mb_retry.py",
            "    if mbz.do_rate_limit:\n",
            "    if False:\n",
        )
    ],
    "mutant-no-budget": [
        (
            "kamp_daemon/mb_retry.py",
            "IMPORT_BUDGET_S = 90.0\n",
            "IMPORT_BUDGET_S = 900.0\n",
        )
    ],
    "mutant-no-click-limit": [
        (
            "kamp_daemon/tagger.py",
            "        with mb_retry.limited(mb_retry.click_limits()):\n",
            "        with mb_retry.limited(mb_retry.import_limits()):\n",
        )
    ],
    "mutant-uncounted-attempts": [
        (
            "kamp_daemon/tagger.py",
            "mb_retry.import_limits(mb_http_log.total())",
            "mb_retry.import_limits()",
        )
    ],
    "mutant-busy-call-repeated": [
        (
            "kamp_daemon/tagger.py",
            "            if code == 503:\n",
            "            if 0:\n",
        )
    ],
}

#: Written before the first run, each tree walked through the checks:
#: - before: waits 2, 4 ... 14 s whatever was asked (L1); the limiter is
#:   stale after a retried call (L3, D3); 32 requests over about 231 s (L5)
#:   and for a Retry-After of 30 (L6); a pick's 8 tries take 56 s (L7, D2)
#:   and a queued one is sent when its turn comes (L8). Its waits are never
#:   under 2 s (L2), 32 tries nearly always get through (L4, D1), and 32 is
#:   its ceiling for any mix (L9).
#: - no floor: L2 only; every other scenario's Retry-After is at least 1.
#: - no limiter stamp: L3 and D3.
#: - no budget: L5 (20 requests, about 125 s).
#: - no click limit: L7, L8 and D2.
#: - uncounted attempts: L9 (24, then 16 or more).
#: - busy call repeated: L5 (stacked until 32) and L6 (four requests).
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    BEFORE_TREE: {L1, L3, L5, L6, L7, L8, D2, D3},
    "mutant-no-floor": {L2},
    "mutant-no-limiter-stamp": {L3, D3},
    "mutant-no-budget": {L5},
    "mutant-no-click-limit": {L7, L8, D2},
    "mutant-uncounted-attempts": {L9},
    "mutant-busy-call-repeated": {L5, L6},
}


# ---------------------------------------------------------------- the server


def busy(retry_after: int) -> Answer:
    return 503, {"Retry-After": str(retry_after)}


def always(answer: Answer) -> Callable[[str], Answer | None]:
    return lambda _path: answer


def first(n: int, answer: Answer, then: Answer | None = None) -> Any:
    """*answer* to the first *n* requests, *then* (None: the real one) after."""
    left = [n]

    def choose(_path: str) -> Answer | None:
        left[0] -= 1
        return answer if left[0] >= 0 else then

    return choose


def busy_ahead() -> Any:
    """The pick is always refused; the import ahead of it five times, which
    takes it 40 to 50 s (30 s before KAMP-895)."""
    ahead = first(5, busy(8))
    return lambda path: ahead(path) if OTHER in path else busy(1)


def shedding(seed: int = SEED, share: float = SHARE) -> Any:
    """Refuse *share* of the requests. The n-th request gets the same answer
    on every tree, so a before/after differs only in the waiting."""
    rng = random.Random(seed)
    return lambda _path: busy(1) if rng.random() < share else None


# ------------------------------------------------------------------ lookups


@dataclass(frozen=True)
class Scenario:
    name: str
    answer: Callable[[], Any]  # a fresh policy per run
    mode: str = "lookups"
    count: int = 1
    watch: float = 0.0


SCENARIOS = (
    Scenario("ra5", lambda: first(2, busy(5))),
    Scenario("ra0", lambda: first(3, busy(0))),
    Scenario("shedding", shedding, count=LOOKUPS),
    Scenario("refused", lambda: always(busy(1))),
    Scenario("ra30", lambda: always(busy(30))),
    Scenario("click1", lambda: always(busy(1)), "click", watch=WATCH_S),
    Scenario("click3", lambda: always(busy(3)), "click", watch=WATCH_S),
    Scenario("click10", lambda: always(busy(10)), "click", watch=WATCH_S),
    Scenario("queued", busy_ahead, "queued-click", watch=110.0),
    Scenario("mixed", lambda: first(24, (502, {}), busy(1))),
)


@dataclass(frozen=True)
class Run:
    """What one scenario's child did and what the server saw."""

    requests: list[CacheRequest]
    calls: list[dict[str, Any]]

    def gaps(self) -> list[float]:
        ats = [r.at for r in self.requests]
        return [b - a for a, b in zip(ats, ats[1:])]

    def refused(self) -> int:
        return sum(1 for r in self.requests if r.status == 503)

    def seconds(self) -> float:
        return float(self.calls[-1]["end"] - self.calls[0]["start"])

    def failed(self) -> int:
        return sum(1 for c in self.calls if c["error"])


def run_scenario(s: Scenario, code_dir: Path, scratch: Path) -> Run:
    layout = ScratchLayout(scratch / s.name).create()
    with ExitStack() as stack:
        standin = stack.enter_context(StandInMusicBrainz(k862.catalogue()))
        cache = stack.enter_context(
            MusicBrainzCache(
                layout.root / "cache",
                upstream=standin.url,
                user_agent=STANDIN_UA,
                min_interval=0.0,
            )
        )
        server = stack.enter_context(CacheServer(cache, answer=s.answer()))
        env = dict(
            harness_env(layout, code_dir=code_dir),
            KAMP_HARNESS_MB_HOST=f"127.0.0.1:{server.port}",
        )
        out = layout.root / "result.json"
        args = [s.mode, FOUND, OTHER, str(s.count), str(s.watch), str(out)]
        proc = subprocess.run(
            [sys.executable, str(CHILD), *args],
            cwd=code_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=1500,
        )
        if proc.returncode != 0 or not out.exists():
            raise RuntimeError(f"child exit {proc.returncode}: {proc.stderr[-300:]}")
        result = json.loads(out.read_text("utf-8"))
        root = code_dir.resolve()
        for path in [result["kamp_daemon"], *(result["broker"] or ["<no broker>"])]:
            if not Path(path).resolve().is_relative_to(root):
                raise RuntimeError(f"ran {path}, not {code_dir}")
        if s.name == "shedding":
            print(f"  kamp_daemon {result['kamp_daemon']}", flush=True)
            print(f"  broker      {result['broker'][0]}", flush=True)
        return Run(list(server.requests), result["calls"])


def _outcome(name: str, problems: Sequence[str], ok: str) -> Outcome:
    return Outcome(name, "FAIL" if problems else "PASS", "; ".join(problems) or ok)


def _short(gaps: Sequence[float]) -> str:
    return ", ".join(f"{g:.2f}" for g in gaps)


def check_waits(name: str, run: Run, n: int, low: float, high: float) -> Outcome:
    """*n* refusals, each followed by a request *low* to *high* s later."""
    gaps = run.gaps()
    problems = []
    if run.refused() != n or len(gaps) != n:
        problems.append(f"{run.refused()} refusals, {len(gaps)} retries, expected {n}")
    if any(not low <= g <= high for g in gaps):
        problems.append(f"waits {_short(gaps)} s, expected {low:g} to {high:g}")
    return _outcome(name, problems, f"waits {_short(gaps)} s")


def check_spacing(
    name: str, requests: Sequence[CacheRequest], *, at_least: int
) -> Outcome:
    ats = [r.at for r in requests]
    gaps = [b - a for a, b in zip(ats, ats[1:])]
    refused = sum(1 for r in requests if r.status == 503)
    problems = []
    if len(requests) < at_least or not refused:
        problems.append(f"{len(requests)} requests, {refused} refused: too few")
    elif min(gaps) < MIN_GAP_S:
        close = sum(1 for g in gaps if g < MIN_GAP_S)
        problems.append(f"{close} of {len(gaps)} gaps too short, least {min(gaps):.2f}")
    return _outcome(
        name,
        problems,
        f"{len(requests)} requests, {refused} refused, least gap"
        f" {min(gaps, default=0):.2f} s",
    )


def check_survival(run: Run) -> Outcome:
    problems = []
    if not run.refused() or len(run.calls) != LOOKUPS:
        problems.append(f"{run.refused()} refusals, {len(run.calls)} lookups")
    if run.failed() > 1:
        problems.append(f"{run.failed()} of {LOOKUPS} lookups failed")
    return _outcome(
        L4,
        problems,
        f"{LOOKUPS - run.failed()} of {LOOKUPS} lookups answered in"
        f" {run.seconds():.0f} s",
    )


def check_budget(run: Run) -> Outcome:
    took, sent = run.seconds(), len(run.requests)
    problems = []
    if run.failed() != 1:
        problems.append("it was never refused for good")
    if not 70 <= took <= 95:
        problems.append(f"gave up after {took:.0f} s, expected about 90")
    if sent > 20:
        problems.append(f"{sent} requests, expected at most 20")
    return _outcome(L5, problems, f"gave up after {took:.0f} s and {sent} requests")


def click_problems(
    requests: Sequence[CacheRequest], start: float, end: float
) -> list[str]:
    """What is wrong with one refused click, answered at *end*."""
    problems = []
    before = [r for r in requests if r.at <= end]
    if not before or any(r.status != 503 for r in requests):
        problems.append("the click was not refused")
    if end - start >= CLICK_DEADLINE_S:
        problems.append(f"answered after {end - start:.0f} s")
    if len(before) > 8:
        problems.append(f"{len(before)} requests")
    if len(requests) > len(before):
        problems.append(f"{len(requests) - len(before)} requests after the answer")
    return problems


def check_clicks(runs: dict[str, Run]) -> Outcome:
    problems, seen = [], []
    for name in ("click1", "click3", "click10"):
        run = runs[name]
        call = run.calls[0]
        found = click_problems(run.requests, call["start"], call["end"])
        problems += [f"{name}: {p}" for p in found]
        seen.append(f"{name} {len(run.requests)} in {run.seconds():.0f} s")
    return _outcome(L7, problems, ", ".join(seen))


def check_queued(run: Run) -> Outcome:
    """The pick's own requests, apart from the import's ahead of it."""
    clicked = run.calls[0]["start"]
    picks = [r for r in run.requests if FOUND in r.path]
    imports = [r for r in run.requests if OTHER in r.path]
    late = [r.at - clicked for r in picks if r.at > clicked + CLICK_DEADLINE_S]
    problems = []
    waited = max((r.at for r in imports), default=clicked) - clicked
    if not CLICK_DEADLINE_S <= waited < QUEUE_ALLOWANCE_S:
        problems.append(f"the import kept the pick waiting {waited:.0f} s")
    if late:
        problems.append(f"{len(late)} requests, from {late[0]:.0f} s after the click")
    return _outcome(
        L8,
        problems,
        f"{len(picks)} requests for the pick, {waited:.0f} s behind the import",
    )


def check_mixed(run: Run) -> Outcome:
    sent = len(run.requests)
    problems = []
    if sent <= 24 or run.failed() != 1:
        problems.append(f"{sent} requests, {run.failed()} failures: never got busy")
    if sent > 32:
        problems.append(f"{sent} requests, expected at most 32")
    return _outcome(L9, problems, f"{sent} requests")


def lookup_checks(runs: dict[str, Run]) -> list[Outcome]:
    checks: list[tuple[str, Callable[[], Outcome]]] = [
        # A quarter of jitter, and a second for a busy machine.
        (L1, lambda: check_waits(L1, runs["ra5"], 2, 5.0, 7.25)),
        (L2, lambda: check_waits(L2, runs["ra0"], 3, 1.0, 15.0)),
        (L3, lambda: check_spacing(L3, runs["shedding"].requests, at_least=40)),
        (L4, lambda: check_survival(runs["shedding"])),
        (L5, lambda: check_budget(runs["refused"])),
        (
            L6,
            lambda: _outcome(
                L6,
                (
                    []
                    if len(runs["ra30"].requests) == 1
                    else [f"{len(runs['ra30'].requests)} requests"]
                ),
                "1 request",
            ),
        ),
        (L7, lambda: check_clicks(runs)),
        (L8, lambda: check_queued(runs["queued"])),
        (L9, lambda: check_mixed(runs["mixed"])),
    ]
    out = []
    for name, check in checks:
        try:
            out.append(check())
        except Exception as exc:  # noqa: BLE001 - a crash fails the row
            out.append(Outcome(name, "FAIL", f"{type(exc).__name__}: {exc}"))
    return out


def run_lookups(code_dir: Path, scratch: Path) -> dict[str, Run]:
    runs: dict[str, Run] = {}
    with ThreadPoolExecutor(len(SCENARIOS)) as pool:
        jobs = {
            s.name: pool.submit(run_scenario, s, code_dir, scratch) for s in SCENARIOS
        }
        for name, job in jobs.items():
            try:
                runs[name] = job.result()
            except Exception as exc:  # noqa: BLE001 - its checks then fail
                print(f"  scenario {name}: {type(exc).__name__}: {exc}", flush=True)
    return runs


# ------------------------------------------------------------------- daemon


class DaemonRun(k862.TreeRun):
    """One real daemon: a held album for the pick, then an import under load."""

    def __init__(self, label: str, code_dir: Path, scratch: Path) -> None:
        super().__init__(label, code_dir, scratch)
        self.policy: Callable[[str], Answer | None] = lambda _path: None
        self._policy_lock = threading.Lock()

    def _answer(self, path: str) -> Answer | None:
        if path.startswith(f"/ws/2/release/{k845.UNSTORED}"):
            return busy(1)
        with self._policy_lock:
            return self.policy(path)

    def run(self) -> list[Outcome]:
        r = self.results = {}
        with ExitStack() as stack:
            standin = stack.enter_context(StandInMusicBrainz(k862.catalogue()))
            cache = stack.enter_context(
                MusicBrainzCache(
                    self.scratch / "cache",
                    upstream=standin.url,
                    user_agent=STANDIN_UA,
                    min_interval=0.0,
                )
            )
            server = stack.enter_context(CacheServer(cache, answer=self._answer))
            daemon = stack.enter_context(
                k862._Daemon(
                    self.layout,
                    code_dir=self.code_dir,
                    mb_host=f"127.0.0.1:{server.port}",
                    retries=None,  # production's settings are what is measured
                )
            )
            held = self.scratch / "staged" / k845.RN.album
            k845.write_album(k845.RN, held)
            self._drop([held])
            self._await(daemon, [held])
            time.sleep(2.0)

            mark, log_mark = len(server.requests), daemon.log.mark()
            self.policy = shedding()
            staged = [self._stage(k862.H1)]
            start = time.monotonic()
            self._drop(staged)
            left = self._await(daemon, staged)
            took = time.monotonic() - start
            self.policy = lambda _path: None
            sent = server.requests_since(mark)
            lines = len(daemon.log.lines_since(log_mark, "MusicBrainz refused"))
            time.sleep(2.0)
            problems = [] if left else ["still in the watch folder"]
            problems += k862._no_review(self.db, k862.H1)
            problems += k862._written(daemon.library_root, k862.H1, k862.H1.tracks)
            r[D1] = _outcome(
                D1,
                problems,
                f"written in {took:.0f} s, {len(sent)} requests, {lines} refusal lines",
            )
            r[D3] = check_spacing(D3, sent, at_least=8)
            r[D2] = self._pick(daemon, server)
        return [r.get(n) or Outcome(n, "FAIL", "never checked") for n in (D1, D2, D3)]

    def _pick(self, daemon: Any, server: CacheServer) -> Outcome:
        reviews = self.db.reviews(k845.RN.album)
        if len(reviews) != 1:
            return Outcome(D2, "FAIL", f"{len(reviews)} reviews to pick for")
        mark, start = len(server.requests), time.time()
        status, body = k845._call(
            daemon,
            "POST",
            f"/api/v1/reviews/{reviews[0]['id']}/pick",
            {"release_mbid": k845.UNSTORED},
        )
        end = time.time()
        time.sleep(WATCH_S)
        sent = server.requests_since(mark)
        problems = click_problems(sent, start, end)
        if status != 503 or body.get("code") != "musicbrainz_unavailable":
            problems.append(f"answered {status} {body.get('code')}")
        return _outcome(D2, problems, f"503 in {end - start:.1f} s, {len(sent)} sent")


def run_daemon(label: str, code_dir: Path, scratch: Path) -> list[Outcome]:
    run = DaemonRun(label, code_dir, scratch / "daemon")
    try:
        return run.run()
    except Exception as exc:  # noqa: BLE001 - a crash fails what's left
        crashed = f"run crashed: {type(exc).__name__}: {exc}"
        return [run.results.get(n) or Outcome(n, "FAIL", crashed) for n in (D1, D2, D3)]


# -------------------------------------------------------------------- trees


@contextmanager
def _tree(label: str, scratch: Path) -> Iterator[Path]:
    if label == "branch":
        yield REPO_ROOT
        return
    ref = BEFORE_TREE if label == BEFORE_TREE else "HEAD"
    with worktree(ref, scratch / "trees") as wt:
        for path, old, new in MUTANTS.get(label, []):
            target = wt / path
            text = target.read_text(encoding="utf-8")
            if text.count(old) != 1:  # a mutant that matched nothing proves nothing
                raise ValueError(f"{label}: {old!r} x{text.count(old)} in {path}")
            target.write_text(text.replace(old, new), encoding="utf-8")
        yield wt


def run_label(label: str, scratch: Path) -> tuple[list[Outcome], dict[str, Run]]:
    print(f"[{label}] starting", flush=True)
    dest = scratch / label
    with _tree(label, scratch) as code:
        runs = run_lookups(code, dest)
        outcomes = lookup_checks(runs)
        if port_in_use(47483):
            outcomes += [
                Outcome(n, "FAIL", "not run: port 47483 is taken (quit Kamp)")
                for n in (D1, D2, D3)
            ]
        else:
            outcomes += run_daemon(label, code, dest)
    for o in outcomes:
        print(f"  [{label}] {o.result:4}  {o.name}: {o.detail}", flush=True)
    return outcomes, runs


def table(before: dict[str, Run], after: dict[str, Run]) -> str:
    """The before/after table, in Markdown, from the lookup scenarios."""
    rows = [
        "| scenario | before: time | requests | failed | after: time | requests | failed |",
        "|---|---|---|---|---|---|---|",
    ]

    def cells(run: Run | None) -> str:
        if run is None or run.calls[-1]["end"] is None:
            return "- | - | -"
        return f"{run.seconds():.0f} s | {len(run.requests)} | {run.failed()}"

    for s in SCENARIOS:
        b, a = before.get(s.name), after.get(s.name)
        rows.append(f"| {s.name} x{s.count} | {cells(b)} | {cells(a)} |")
    return "\n".join(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--tree", choices=sorted(EXPECTED_FAILURES))
    group.add_argument("--controls", action="store_true")
    group.add_argument("--compare", action="store_true")
    ap.add_argument("--scratch", type=Path, default=None)
    args = ap.parse_args(argv)
    scratch = (
        args.scratch or Path(tempfile.mkdtemp(prefix="kamp-895-busy-"))
    ).resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    print(f"scratch: {scratch} (kept)", flush=True)
    labels = list(EXPECTED_FAILURES)
    if args.tree:
        labels = [args.tree]
    elif args.compare:
        labels = [BEFORE_TREE, "branch"]
    results: dict[str, list[Outcome]] = {}
    runs: dict[str, dict[str, Run]] = {}
    for label in labels:
        results[label], runs[label] = run_label(label, scratch)
        (scratch / "results.json").write_text(
            json.dumps(
                {k: [o.__dict__ for o in v] for k, v in results.items()}, indent=1
            ),
            encoding="utf-8",
        )
    if BEFORE_TREE in runs and "branch" in runs:
        print(table(runs[BEFORE_TREE], runs["branch"]), flush=True)
    if args.controls:
        check_controls(results, EXPECTED_FAILURES, expected_names=CHECKS)
        print("KAMP-895 harness: every tree failed exactly what it must")
        return 0
    bad = 0
    for label in labels:
        failed = {o.name for o in results[label] if not o.passed}
        expected = EXPECTED_FAILURES[label]
        bad += failed != expected
        print(f"[{label}] failed {sorted(failed)}, expected {sorted(expected)}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
