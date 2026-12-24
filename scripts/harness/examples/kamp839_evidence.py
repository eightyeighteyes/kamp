"""KAMP-839 harness: the evidence model's controls, and mutants that fail them.

Runs the tag-compare evidence mode (``scripts.harness.tagcompare.evidence``)
with no fixture, so only its fifteen control albums run, against the
loopback stand-in and a scratch control cache. Nothing reaches the
network, the user's cache, the production state dir or port 47483.

    python -m scripts.harness.examples.kamp839_evidence --controls

``--controls`` runs every tree and checks each failed exactly what it must
(expected failures written down before the first run):

- the branch: nothing; an offline rerun on the same control cache gives a
  byte-identical report and makes no stand-in request;
- one mutant per rule (:data:`MUTANTS`), each in a worktree of HEAD, run
  offline on the branch's control cache: only its own control fails;
- the parent's cache-miss classifier mutated in this process: only E14;
- ``main`` (before KAMP-839) is refused with exit 2, "module missing",
  which is reported apart: it is neither a pass nor a failure.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

from ..controls import Outcome, check_controls, mutant, worktree
from ..isolation import REPO_ROOT
from ..tagcompare import evidence as ev
from ..tagcompare.guard import ProductionPaths
from ..tagcompare.run import RunOptions
from ..tagcompare.standin import StandInMusicBrainz

REPORT_FILES = ("evidence.json", "evidence.md", "evidence_albums.csv")

#: tree label -> (file, old text, new text); each must match exactly once.
MUTANTS: dict[str, tuple[str, str, str]] = {
    "mutant-runner-up-margin": (
        "kamp_core/release_scoring.py",
        "RUNNER_UP_MARGIN = 0.05\n",
        "RUNNER_UP_MARGIN = 0.0\n",
    ),
    "mutant-duration-min": (
        "kamp_core/album_evidence.py",
        "DURATION_AGREE_MIN = 0.8\n",
        "DURATION_AGREE_MIN = 0.0\n",
    ),
    "mutant-hold-keeps-mb": (
        "kamp_core/album_evidence.py",
        'mb_values={} if outcome == "hold" else mb,',
        "mb_values=mb,",
    ),
    "mutant-user-overwritten": (
        "kamp_core/tag_provenance.py",
        '    return parse_source(source) != "user"\n',
        "    return True\n",
    ),
    "mutant-no-year-reason": (
        "kamp_core/album_evidence.py",
        "    if len(evidence.consistency.distinct_years) > 1:\n",
        "    if False:\n",
    ),
    "mutant-unreadable-ignored": (
        "kamp_core/album_evidence.py",
        "    if evidence.completeness.unknown_tracks:\n",
        "    if False:\n",
    ),
    "mutant-no-filename-flag": (
        "kamp_core/album_evidence.py",
        "    elif _FILENAME_NUMBERS in rules:\n",
        "    elif False:\n",
    ),
    "mutant-no-missing-reason": (
        "kamp_core/album_evidence.py",
        "        flags.add(Reason.MISSING_ARTIST_OR_ALBUM)\n",
        "        pass\n",
    ),
    "mutant-unknown-durations-confident": (
        "kamp_core/album_evidence.py",
        "    if best.evidence < CONFIDENT_AT or match.durations_agree is None:\n",
        "    if best.evidence < CONFIDENT_AT:\n",
    ),
    "mutant-exemption-ignored": (
        "kamp_core/album_evidence.py",
        "    if evidence.exempt:\n",
        "    if False:\n",
    ),
}

#: The parent-side mutant: a classifier that no longer sees the 400.
CLASSIFIER_MUTANT = "mutant-miss-as-hold"

SCENARIOS = [*ev.CONTROL_NAMES, "run-checks"]

#: Written down before the first run (see the KAMP-839 build report). A
#: failing control also fails the run itself ("run-checks", exit 1).
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    "mutant-runner-up-margin": {"E2-twin-editions", "run-checks"},
    "mutant-duration-min": {"E6-lengths-off", "run-checks"},
    # AlbumDecision refuses a hold with MusicBrainz values: those albums are
    # recorded as errors. E7 and E13 have no release values to keep.
    "mutant-hold-keeps-mb": {
        "E5-six-of-eight",
        "E6-lengths-off",
        "E10-unreadable-file",
        "run-checks",
    },
    "mutant-user-overwritten": {"E12-user-title", "run-checks"},
    "mutant-no-year-reason": {"E4-one-year-off", "run-checks"},
    "mutant-unreadable-ignored": {"E10-unreadable-file", "run-checks"},
    "mutant-no-filename-flag": {"E3-numbers-from-names", "run-checks"},
    "mutant-no-missing-reason": {"E8-album-blank", "run-checks"},
    "mutant-unknown-durations-confident": {"E9-three-tracks", "run-checks"},
    "mutant-exemption-ignored": {"E11-bandcamp", "run-checks"},
    CLASSIFIER_MUTANT: {"E14-withheld", "run-checks"},
}


def run_tree(
    label: str,
    code_dir: Path,
    scratch: Path,
    production: ProductionPaths,
    *,
    control_cache: Path,
    upstream: str,
    offline: bool,
) -> tuple[int, list[Outcome]]:
    source = scratch.parent / f"{label}-source"
    source.mkdir(parents=True)
    opts = RunOptions(
        source=source,
        cache=scratch.parent / f"{label}-cache",
        offline=True,
        production=production,
        code_dir=code_dir,
        child_timeout=1800,
        control_cache=control_cache,
        controls_offline=offline,
        control_upstream=upstream,
    )
    code = ev.run_evidence(opts, scratch)
    outcomes: list[Outcome] = []
    report = scratch / "report" / "evidence.json"
    if report.exists():
        summary = json.loads(report.read_text(encoding="utf-8"))
        outcomes = [
            Outcome(c["name"], c["result"], c["detail"]) for c in summary["controls"]
        ]
    outcomes.append(
        Outcome("run-checks", "PASS" if code == 0 else "FAIL", f"run exit {code}")
    )
    for o in outcomes:
        print(f"  [{label}] {o.result:4}  {o.name}: {o.detail}", flush=True)
    return code, outcomes


def _identical(a: Path, b: Path) -> Outcome:
    differ = [
        name
        for name in REPORT_FILES
        if (a / "report" / name).read_bytes() != (b / "report" / name).read_bytes()
    ]
    return Outcome(
        "rerun-identical",
        "FAIL" if differ else "PASS",
        f"differing report files: {differ}" if differ else "byte-identical report",
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--controls", action="store_true", help="every tree")
    ap.add_argument("--scratch", type=Path, default=None)
    args = ap.parse_args(argv)
    scratch = (
        args.scratch
        or Path(tempfile.gettempdir()) / time.strftime("kamp839-harness-%Y%m%d-%H%M%S")
    ).resolve()
    scratch.mkdir(parents=True, exist_ok=False)
    print(f"KAMP-839 harness: scratch {scratch} (kept)", flush=True)
    prod = scratch / "prod"
    production = ProductionPaths(prod / "state", prod / "Music", prod / "Incoming")
    for d in (production.state_dir, production.library, production.watch_folder):
        assert d is not None
        d.mkdir(parents=True)
    control_cache = scratch / "control-cache"

    results: dict[str, list[Outcome]] = {}
    with StandInMusicBrainz(ev.stand_in_catalogue()) as upstream:
        _, results["branch"] = run_tree(
            "branch",
            REPO_ROOT,
            scratch / "branch",
            production,
            control_cache=control_cache,
            upstream=upstream.url,
            offline=False,
        )
        requests_after_branch = len(upstream.requests)
        _, rerun = run_tree(
            "branch-rerun",
            REPO_ROOT,
            scratch / "branch-rerun",
            production,
            control_cache=control_cache,
            upstream=upstream.url,
            offline=True,
        )
        results["branch"] += [
            _identical(scratch / "branch", scratch / "branch-rerun"),
            Outcome("rerun-run-checks", rerun[-1].result, rerun[-1].detail),
        ]
        refused = None
        if args.controls:
            for label, (path, old, new) in MUTANTS.items():
                with mutant(path, old, new, scratch / "trees") as tree:
                    _, results[label] = run_tree(
                        label,
                        tree,
                        scratch / label,
                        production,
                        control_cache=control_cache,
                        upstream=upstream.url,
                        offline=True,
                    )
            saved = ev.CACHE_MISS_STATUS
            ev.CACHE_MISS_STATUS = -1  # the classifier no longer sees the 400
            try:
                _, results[CLASSIFIER_MUTANT] = run_tree(
                    CLASSIFIER_MUTANT,
                    REPO_ROOT,
                    scratch / CLASSIFIER_MUTANT,
                    production,
                    control_cache=control_cache,
                    upstream=upstream.url,
                    offline=True,
                )
            finally:
                ev.CACHE_MISS_STATUS = saved
            with worktree("main", scratch / "trees") as main_tree:
                refused, _ = run_tree(
                    "main",
                    main_tree,
                    scratch / "main",
                    production,
                    control_cache=control_cache,
                    upstream=upstream.url,
                    offline=True,
                )
        offline_requests = len(upstream.requests) - requests_after_branch
    print(
        f"stand-in requests: {requests_after_branch} (branch), {offline_requests}"
        " after it (offline runs must make none)",
        flush=True,
    )
    if offline_requests:
        print("FAILED: an offline run reached the stand-in", flush=True)
        return 1
    if not args.controls:
        failed = [o.name for o in results["branch"] if not o.passed]
        print("branch:", "ok" if not failed else f"FAILED {failed}")
        return 1 if failed else 0
    print(f"main (before KAMP-839): exit {refused} (2 = refused, module missing)")
    if refused != 2:
        print("FAILED: main was not refused", flush=True)
        return 1
    check_controls(results, EXPECTED_FAILURES, expected_names=SCENARIOS)
    print("KAMP-839 harness: every tree failed exactly what it must", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
