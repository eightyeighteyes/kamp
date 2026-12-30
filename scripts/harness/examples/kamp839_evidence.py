"""KAMP-839 harness: the evidence model's controls, and mutants that fail them.

Runs the tag-compare evidence mode (``scripts.harness.tagcompare.evidence``)
with no fixture, so only its twenty control albums and two direct
``rank_by_mbid`` calls run, against the loopback stand-in and a scratch
control cache. Nothing reaches the network, the user's cache, the
production state dir or port 47483.

    python -m scripts.harness.examples.kamp839_evidence --controls

``--controls`` runs every tree and checks each failed exactly what it must
(expected failures written down before the first run):

- the branch: nothing; an offline rerun on the same control cache gives a
  byte-identical report and makes no stand-in request;
- one mutant per rule (:data:`MUTANTS`), each in a worktree of HEAD, run
  offline on the branch's control cache: only its own control fails;
- the parent's cache-miss classifier mutated in this process: only E14;
- ``origin/main`` (before KAMP-866): exactly E17, E18 and E18b (the release
  artist on every written track), and E17b passes (gated on both trees).

A tree that asks for other release-lookup includes than the branch
(:data:`ONLINE_TREES`: main, and the dropped-include mutant) can't be
answered from the branch's cache, so it fills its own from the stand-in.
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
    # KAMP-861. The plan's "hydrates the next tier-2 candidate" mutant can
    # fail nothing here: E13's search lists one release, and E16's real
    # release is the last. Looking the chosen release up a second time is
    # the same cost mistake, and E13 and E16 both see it.
    "mutant-tier-two-extra-lookup": (
        "kamp_daemon/tagger.py",
        '            raw: dict[str, Any] = detail["release"]\n'
        "            return _parse_release(raw), raw\n",
        '            raw: dict[str, Any] = detail["release"]\n'
        "            _mb_call(\n"
        "                musicbrainzngs.get_release_by_id,\n"
        "                candidate_mbid,\n"
        "                includes=_RELEASE_INCLUDES,\n"
        "            )\n"
        "            return _parse_release(raw), raw\n",
    ),
    "mutant-no-tier-two-404-skip": (
        "kamp_daemon/tagger.py",
        "        except ReleaseNotFoundError:\n"
        '            logger.debug("Search result %s not found; skipped", candidate_mbid)\n'
        "            continue\n",
        "        except ZeroDivisionError:\n            continue\n",
    ),
    "mutant-hydrate-keeps-404": (
        "kamp_daemon/tagger.py",
        "        except ReleaseNotFoundError:\n"
        '            logger.debug("Candidate release %s not found; skipped", mbid)\n'
        "            continue\n",
        "        except ZeroDivisionError:\n            continue\n",
    ),
    # KAMP-866 (written before the first run).
    "mutant-release-artist": (
        "kamp_daemon/ext/builtin/musicbrainz.py",
        "        artist=credited or original.artist,\n",
        "        artist=release.artist,\n",
    ),
    "mutant-no-artist-credits": (
        "kamp_daemon/tagger.py",
        '    "labels",\n    "artist-credits",\n]\n',
        '    "labels",\n]\n',
    ),
    "mutant-gate-on-track-artist": (
        "kamp_daemon/pipeline_impl.py",
        "        and enr.album_artist\n"
        "        and _norm(orig.artist) != _norm(enr.album_artist)\n",
        "        and enr.artist\n        and _norm(orig.artist) != _norm(enr.artist)\n",
    ),
    "mutant-evidence-album-artist": (
        "kamp_core/album_evidence.py",
        "                    artist=credit_phrase(credit),\n",
        "                    artist=album_artist,\n",
    ),
}

#: The tree before KAMP-866 (KAMP-861 has merged).
MAIN_TREE = "origin/main"

#: Trees whose release lookups ask for other includes than the branch's, so
#: every lookup key differs and the branch's control cache cannot answer
#: them offline (a cache change, the KAMP-76 lesson). Each runs online
#: against the loopback stand-in with its own control cache; its stand-in
#: requests are counted apart from the offline runs, which must make none.
ONLINE_TREES = frozenset({MAIN_TREE, "mutant-no-artist-credits"})

#: The parent-side mutant: a classifier that no longer sees the 400.
CLASSIFIER_MUTANT = "mutant-miss-as-hold"

SCENARIOS = [*ev.CONTROL_NAMES, *(c.name for c in ev.DIRECT_CALLS), "run-checks"]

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
    # KAMP-861 (written before the first run).
    "mutant-tier-two-extra-lookup": {
        "E13-album-search-only",
        "E16-first-lookup-gone",
        "run-checks",
    },
    "mutant-no-tier-two-404-skip": {"E16-first-lookup-gone", "run-checks"},
    # M2 raises ReleaseNotFoundError, which only the exact type check sees.
    "mutant-hydrate-keeps-404": {"M2-rank-by-mbid-gone", "run-checks"},
    # KAMP-866 (written before the first run). The plan named only E18b for
    # the gate mutant; it also gates E17 (files "Various Artists" against a
    # credit) and lets E17b's credits through (track 1's file artist equals
    # its credit), so it fails all three. The plan's release_values mutant
    # ("fall back to the album artist") can fail nothing here: the stand-in
    # credits every track, so a fallback never runs (the unit test pins it).
    # Its reachable form proposes the album artist on every track.
    "mutant-release-artist": {
        "E17-compilation-va",
        "E18-feat-track-two",
        "E18b-feat-track-one",
        "run-checks",
    },
    "mutant-no-artist-credits": {
        "E17-compilation-va",
        "E18-feat-track-two",
        "E18b-feat-track-one",
        "run-checks",
    },
    "mutant-gate-on-track-artist": {
        "E17-compilation-va",
        "E17b-compilation-real-artists",
        "E18b-feat-track-one",
        "run-checks",
    },
    "mutant-evidence-album-artist": {
        "E17-compilation-va",
        "E18-feat-track-two",
        "E18b-feat-track-one",
        "run-checks",
    },
    # main writes the release artist on every track and gates E17b too.
    MAIN_TREE: {
        "E17-compilation-va",
        "E18-feat-track-two",
        "E18b-feat-track-one",
        "run-checks",
    },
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
        online_requests = 0

        def run_online(label: str, tree: Path) -> list[Outcome]:
            """An ONLINE_TREES run: its own control cache, filled from the
            stand-in, its requests counted apart."""
            nonlocal online_requests
            before = len(upstream.requests)
            _, outcomes = run_tree(
                label,
                tree,
                scratch / label,
                production,
                control_cache=scratch / f"{label}-control-cache",
                upstream=upstream.url,
                offline=False,
            )
            online_requests += len(upstream.requests) - before
            return outcomes

        if args.controls:
            for label, (path, old, new) in MUTANTS.items():
                with mutant(path, old, new, scratch / "trees") as tree:
                    if label in ONLINE_TREES:
                        results[label] = run_online(label, tree)
                        continue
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
            with worktree(MAIN_TREE, scratch / "trees") as main_tree:
                results[MAIN_TREE] = run_online("main", main_tree)
        offline_requests = (
            len(upstream.requests) - requests_after_branch - online_requests
        )
    print(
        f"stand-in requests: {requests_after_branch} (branch), {online_requests}"
        f" (online trees), {offline_requests} by offline runs (must be none)",
        flush=True,
    )
    if offline_requests:
        print("FAILED: an offline run reached the stand-in", flush=True)
        return 1
    if not args.controls:
        failed = [o.name for o in results["branch"] if not o.passed]
        print("branch:", "ok" if not failed else f"FAILED {failed}")
        return 1 if failed else 0
    check_controls(results, EXPECTED_FAILURES, expected_names=SCENARIOS)
    print("KAMP-839 harness: every tree failed exactly what it must", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
