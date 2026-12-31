"""KAMP-873 harness: concurrent library opens, and imports that overlap.

Every ``LibraryIndex`` open rebuilds the ``tracks_with_stats`` view. When
the DROP and the CREATE autocommitted separately, two opens at once could
fail one of them ("view tracks_with_stats already exists"), and a pipeline
whose open failed ran with no index: no pending provenance, so an import
recorded ``import`` for every field MusicBrainz wrote. Reusable for the
next DB-open or schema ticket (part P needs no daemon).

    python -m scripts.harness.examples.kamp873_concurrent_opens --tree branch
    python -m scripts.harness.examples.kamp873_concurrent_opens --controls

Part P, process stress (``kamp873_stress_child.py``, real spawn processes,
the tree's own ``kamp_core``, a scratch DB): K workers x R rounds of
barrier-released ``LibraryIndex(db).close()``, plus one reader looping
``SELECT COUNT(*) FROM tracks_with_stats``.

- P1 opens: no open fails.
- P2 readers: the reader never loses the view.

Part D, the real daemon (``IsolatedDaemon``, the tag-compare stand-in
behind a scratch ``CacheServer``): three rounds, each dropping four new
albums at once that the stand-in matches, then two concurrent
``POST /library/scan`` as soon as they leave the watch folder.

- D1 provenance: every imported track records ``mb`` for
  ``mb_release_id`` and ``mb_recording_id``. Those two are what the
  MusicBrainz write certainly changes (the files carry no MBIDs); the
  titles and names already equal the release's, and a no-op write records
  nothing (KAMP-862), so the plan's title/album fields can't tell.
- D2 log: daemon.log has no ``Provenance lookup failed``, ``already
  exists`` or ``no such table: tracks_with_stats``.
- D3 no live traffic: every process that reached the cache carries the
  guard marker, and the cache's only upstream is the stand-in.

A check that can't run is a FAIL. Every check is reported for every tree.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from ..controls import Outcome, check_controls, mutant, worktree
from ..daemon import IsolatedDaemon
from ..isolation import REPO_ROOT, ScratchLayout, harness_env
from ..tagcompare.evidence import EvidenceControl, _release_obj
from ..tagcompare.mbcache import CacheServer, MusicBrainzCache
from ..tagcompare.standin import Catalogue, StandInMusicBrainz
from .kamp861_mb_broker import STANDIN_UA, _Daemon, _wait, read_connects, write_album

P1 = "P1 opens"
P2 = "P2 readers"
D1 = "D1 provenance"
D2 = "D2 log"
D3 = "D3 no live traffic"
CHECKS = [P1, P2, D1, D2, D3]

MAIN_TREE = "origin/main"
STRESS_CHILD = Path(__file__).with_name("kamp873_stress_child.py")
WORKERS = 6
ROUNDS = 40
ROUNDS_D = 3
ALBUMS_PER_ROUND = 4
#: The fields D1 reads, and the log lines D2 refuses.
MB_FIELDS = ("mb_release_id", "mb_recording_id")
BAD_LOG = (
    "Provenance lookup failed",
    "already exists",
    "no such table: tracks_with_stats",
)

#: label -> (file, old, new); each ``old`` must occur exactly once at HEAD.
MUTANTS: dict[str, tuple[str, str, str]] = {
    # M1: the rebuild's DROP and CREATE autocommit again (main's shape).
    "mutant-autocommit": (
        "kamp_core/library.py",
        '        self._conn.execute("BEGIN IMMEDIATE")\n        try:\n'
        "            self._create_tracks_with_stats_view_locked()\n",
        "        try:\n            self._create_tracks_with_stats_view_locked()\n",
    ),
    # The open fails once per run, for whichever album's pipeline gets there
    # first. Spawn workers share nothing in memory, so "once" is an O_EXCL
    # marker file in the scratch dir (KAMP_HARNESS_SCRATCH, harness_env).
    "mutant-pipeline-no-index": (
        "kamp_daemon/pipeline_impl.py",
        "            index = LibraryIndex(index_path)\n",
        "            import os as _o\n"
        "            try:\n"
        "                _o.close(_o.open(_o.path.join("
        '_o.environ["KAMP_HARNESS_SCRATCH"], "no-index-once"),'
        " _o.O_CREAT | _o.O_EXCL | _o.O_WRONLY))\n"
        '                raise RuntimeError("harness mutant: the index open failed")\n'
        "            except FileExistsError:\n"
        "                pass\n"
        "            index = LibraryIndex(index_path)\n",
    ),
    # M4: the ticket's imagined window, a commit before the pending take.
    "mutant-commit-before-take": (
        "kamp_core/library.py",
        "        changed = self._record_scanned_tag_sources("
        "new_ids, tags_before, uris_of)\n",
        "        self._conn.commit()\n"
        "        changed = self._record_scanned_tag_sources("
        "new_ids, tags_before, uris_of)\n",
    ),
}

#: Written before the first run (the plan's table, adjusted by the review).
#: - origin/main and the autocommit mutant race on the view: P1 is the
#:   required positive control. P2 is expected too; the decision rule,
#:   written down now: if main shows P2 = 0 with opens overlapping, P2 is
#:   dropped as not controllable and test T2 is its only proof.
#: - The no-index mutant loses one album's pending rows (D1) and logs the
#:   warning (D2): D1/D2's positive control.
#: - Commit-before-take: its overlap window is a scheduling accident in a
#:   daemon, so nothing is required (its control is unit test T5). Listed
#:   so the run shows the harness doesn't over-claim.
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    MAIN_TREE: {P1, P2},
    "mutant-autocommit": {P1, P2},
    "mutant-pipeline-no-index": {D1, D2},
    "mutant-commit-before-take": set(),
}

#: Checks reported but not judged on a tree: the daemon race is
#: probabilistic (5 of 33 KAMP-868 runs), so a tree that has it may or may
#: not show it in one run.
OPTIONAL: dict[str, set[str]] = {
    MAIN_TREE: {D1, D2},
    "mutant-autocommit": {D1, D2},
    "mutant-commit-before-take": {D1},
}


def judged(tree: str, outcomes: Sequence[Outcome]) -> list[Outcome]:
    """*outcomes* as ``check_controls`` judges them: an optional check's
    result is reported, never judged, so it reads as PASS with its detail."""
    optional = OPTIONAL.get(tree, set())
    return [
        (
            Outcome(o.name, "PASS", f"optional, was {o.result}: {o.detail}")
            if o.name in optional
            else o
        )
        for o in outcomes
    ]


# ---------------------------------------------------------------- part P


def _overlapping_opens(opens: Sequence[Sequence[Mapping[str, Any]]]) -> int:
    """How many pairs of opens from different workers ran at the same time."""
    spans = [
        (w, float(o["start"]), float(o["end"]))
        for w, worker in enumerate(opens)
        for o in worker
        if "start" in o
    ]
    spans.sort(key=lambda s: s[1])
    pairs = 0
    for i, (w, _, end) in enumerate(spans):
        for w2, start2, _ in spans[i + 1 :]:
            if start2 >= end:
                break
            pairs += w2 != w
    return pairs


def check_p1(result: Mapping[str, Any] | None, expected_opens: int) -> Outcome:
    if not result:
        return Outcome(P1, "FAIL", "not measured: the stress child wrote nothing")
    opens = result["opens"]
    done = [o for worker in opens for o in worker if "start" in o]
    errors = [o["error"] for worker in opens for o in worker if o.get("error")]
    overlap = _overlapping_opens(opens)
    detail = (
        f"{len(errors)} of {len(done)} opens failed, {overlap} overlapping pairs"
        + (f"; e.g. {sorted(set(errors))[:2]}" if errors else "")
    )
    if errors:
        return Outcome(P1, "FAIL", detail)
    if len(done) != expected_opens:
        return Outcome(P1, "FAIL", f"not measured: {len(done)} of {expected_opens}")
    if overlap == 0:
        return Outcome(P1, "FAIL", f"not measured: no opens overlapped ({detail})")
    return Outcome(P1, "PASS", detail)


def check_p2(result: Mapping[str, Any] | None) -> Outcome:
    if not result:
        return Outcome(P2, "FAIL", "not measured: the stress child wrote nothing")
    reader = result["reader"]
    detail = f"{reader['errors']} errors in {reader['ok'] + reader['errors']} reads"
    if reader["errors"]:
        return Outcome(P2, "FAIL", f"{detail}; e.g. {reader['samples'][:2]}")
    if not reader["ok"]:
        return Outcome(P2, "FAIL", "not measured: no reads")
    return Outcome(P2, "PASS", detail)


def run_stress(code_dir: Path, scratch: Path) -> dict[str, Any] | None:
    layout = ScratchLayout(scratch / "stress").create()
    out = layout.root / "stress.json"
    env = harness_env(layout, code_dir)
    proc = subprocess.run(
        [
            sys.executable,
            str(STRESS_CHILD),
            str(layout.state / "library.db"),
            str(WORKERS),
            str(ROUNDS),
            str(out),
        ],
        cwd=code_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=900,
    )
    (layout.logs / "stress.log").write_text(proc.stdout + proc.stderr, "utf-8")
    if proc.returncode != 0 or not out.exists():
        print(f"  stress child exit {proc.returncode}: {proc.stderr[-400:]}")
        return None
    result: dict[str, Any] = json.loads(out.read_text("utf-8"))
    # The tree under test, not the editable install (KAMP-806).
    if not Path(result["library"]).resolve().is_relative_to(code_dir.resolve()):
        print(f"  stress child imported {result['library']}, not {code_dir}")
        return None
    return result


# ---------------------------------------------------------------- part D


def specs() -> list[list[EvidenceControl]]:
    """Each round's albums: new names every round, so each is a first import."""
    names = ("Alpha", "Bravo", "Charlie", "Delta")
    return [
        [
            EvidenceControl(
                f"K873-{r}{n}",
                130 + r * ALBUMS_PER_ROUND + i,
                f"Race Check {name} {r + 1}",
                "auto_fix",
                tracks=4,
            )
            for i, (n, name) in enumerate(zip("ABCD", names))
        ]
        for r in range(ROUNDS_D)
    ]


def catalogue() -> Catalogue:
    return Catalogue.of(_release_obj(s, s.release) for rnd in specs() for s in rnd)


def check_d1(
    rows: Sequence[tuple[int, str, Mapping[str, str]]], albums: Sequence[str]
) -> Outcome:
    """*rows* is (track id, album, {field: source}) for every library track."""
    problems: list[str] = []
    for album in albums:
        tracks = [r for r in rows if r[1] == album]
        if len(tracks) != 4:
            problems.append(f"{album}: {len(tracks)} tracks")
        for tid, _, sources in tracks:
            bad = {f: sources.get(f, "import") for f in MB_FIELDS}
            if any(v != "mb" for v in bad.values()):
                problems.append(f"{album} #{tid}: {bad}")
    detail = f"{len(albums)} albums; " + ("; ".join(problems[:4]) or "all mb")
    return Outcome(D1, "FAIL" if problems else "PASS", detail)


def check_d2(lines: Sequence[str]) -> Outcome:
    if not lines:
        return Outcome(D2, "FAIL", "not measured: no daemon.log lines")
    bad = [x for x in lines if any(b in x for b in BAD_LOG)]
    return Outcome(
        D2,
        "FAIL" if bad else "PASS",
        f"{len(bad)} bad line(s) in {len(lines)}"
        + (f": {bad[0][-160:]}" if bad else ""),
    )


def _rows(db: Path) -> list[tuple[int, str, dict[str, str]]]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        sources: dict[int, dict[str, str]] = {}
        for tid, field, source in con.execute(
            "SELECT track_id, field, source FROM track_tag_sources"
        ):
            sources.setdefault(int(tid), {})[str(field)] = str(source)
        return [
            (int(tid), str(album), sources.get(int(tid), {}))
            for tid, album in con.execute("SELECT id, album FROM tracks")
        ]
    finally:
        con.close()


def _log_lines(layout: ScratchLayout) -> list[str]:
    lines: list[str] = []
    for p in sorted(layout.daemon_log.parent.glob("daemon.log*"), reverse=True):
        lines += p.read_text("utf-8", errors="replace").splitlines()
    return lines


def run_daemon(code_dir: Path, scratch: Path) -> dict[str, Outcome]:
    layout = ScratchLayout(scratch / "run")
    r: dict[str, Outcome] = {}
    albums: list[str] = []
    with ExitStack() as stack:
        standin = stack.enter_context(StandInMusicBrainz(catalogue()))
        cache = stack.enter_context(
            MusicBrainzCache(
                scratch / "cache",
                offline=False,
                upstream=standin.url,
                user_agent=STANDIN_UA,
                min_interval=0.0,
            )
        )
        server = stack.enter_context(CacheServer(cache))
        daemon = stack.enter_context(
            _Daemon(layout, code_dir=code_dir, mb_host=f"127.0.0.1:{server.port}")
        )
        for n, rnd in enumerate(specs()):
            staged = scratch / "staged" / str(n)
            for s in rnd:
                write_album(s, staged / s.album)
            for s in rnd:  # rename: the watcher never sees a half-written album
                (staged / s.album).rename(layout.watch / s.album)
            albums += [s.album for s in rnd]
            _wait(
                lambda: not any((layout.watch / s.album).exists() for s in rnd),
                300,
                f"round {n + 1} to import",
            )
            # The ticket's overlapping scans, on top of the daemon's own
            # post-pipeline scans, with no settling wait on purpose.
            scans = [
                threading.Thread(target=daemon.api.post, args=("/api/v1/library/scan",))
                for _ in range(2)
            ]
            for t in scans:
                t.start()
            for t in scans:
                t.join(120)
            time.sleep(3.0)
        _wait(
            lambda: check_d1(_rows(layout.state / "library.db"), albums).passed,
            30,
            "every album's tracks",
        )
        r[D1] = check_d1(_rows(layout.state / "library.db"), albums)
        r[D2] = check_d2(_log_lines(layout))
        connects = read_connects(layout.markers)
        guarded = {
            int(p.name.rsplit(".", 1)[1])
            for p in layout.markers.glob("harness-loaded.*")
        }
    reached = {int(c["pid"]) for c in connects}
    unguarded = sorted(reached - guarded)
    upstream_ok = cache.upstream == standin.url and all(
        ua == STANDIN_UA for ua in standin.user_agents
    )
    r[D3] = Outcome(
        D3,
        "PASS" if reached and not unguarded and upstream_ok else "FAIL",
        f"{len(reached)} pids reached the cache, unguarded {unguarded},"
        f" stand-in upstream only: {upstream_ok}",
    )
    return r


# ---------------------------------------------------------------- the run


@contextmanager
def _tree(label: str, scratch: Path) -> Iterator[Path]:
    if label == "branch":
        yield REPO_ROOT
    elif label == MAIN_TREE:
        with worktree(MAIN_TREE, scratch / "trees") as wt:
            yield wt
    else:
        path, old, new = MUTANTS[label]
        with mutant(path, old, new, scratch / "trees") as wt:
            yield wt


def run_label(label: str, scratch: Path) -> list[Outcome]:
    print(f"[{label}] starting", flush=True)
    results: dict[str, Outcome] = {}
    work = scratch / label.replace("/", "-")
    try:
        with _tree(label, scratch) as code:
            stress = run_stress(code, work)
            results[P1] = check_p1(stress, WORKERS * ROUNDS)
            results[P2] = check_p2(stress)
            results.update(run_daemon(code, work))
    except Exception as exc:  # noqa: BLE001 - a crash fails what's left
        crashed = f"run crashed: {type(exc).__name__}: {exc}"
        results = {n: results.get(n) or Outcome(n, "FAIL", crashed) for n in CHECKS}
    outcomes = [results[n] for n in CHECKS]
    for o in outcomes:
        tag = " (optional)" if o.name in OPTIONAL.get(label, set()) else ""
        print(f"  [{label}] {o.result:4}  {o.name}{tag}: {o.detail}", flush=True)
    return outcomes


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--tree", choices=sorted(EXPECTED_FAILURES))
    group.add_argument("--controls", action="store_true")
    ap.add_argument("--scratch", type=Path, default=None)
    args = ap.parse_args(argv)
    scratch = (
        args.scratch or Path(tempfile.mkdtemp(prefix="kamp-873-opens-"))
    ).resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    print(f"scratch: {scratch} (kept)", flush=True)
    labels = list(EXPECTED_FAILURES) if args.controls else [args.tree]
    results = {label: run_label(label, scratch) for label in labels}
    (scratch / "results.json").write_text(
        json.dumps({k: [o.__dict__ for o in v] for k, v in results.items()}, indent=1),
        encoding="utf-8",
    )
    if not args.controls:
        failed = {o.name for o in judged(args.tree, results[args.tree]) if not o.passed}
        expected = EXPECTED_FAILURES[args.tree]
        print(f"[{args.tree}] failed {sorted(failed)}, expected {sorted(expected)}")
        return 0 if failed == expected else 1
    check_controls(
        {k: judged(k, v) for k, v in results.items()},
        EXPECTED_FAILURES,
        expected_names=CHECKS,
    )
    print("KAMP-873 harness: every tree failed exactly what it must")
    return 0


if __name__ == "__main__":
    sys.exit(main())
