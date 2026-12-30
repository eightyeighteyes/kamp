"""KAMP-839 harness: the evidence model's controls, and mutants that fail them.

Runs the tag-compare evidence mode (``scripts.harness.tagcompare.evidence``)
with no fixture, so only its twenty-three control albums and two direct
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
- ``origin/main`` (KAMP-874 merged, before KAMP-862): the controls whose
  decision the pipeline now makes (E13, E15, E16, E17b, E19, E20, E21).

A tree that asks for other release-lookup includes than the branch
(:data:`ONLINE_TREES`: the dropped-include mutant) can't be answered from
the branch's cache, so it fills its own from the stand-in.

``--compare-tree <ref>`` (KAMP-874) is the zero-behaviour-change proof. It
runs *ref* offline on the branch's control cache and compares the evidence
child's own records (``outcomes.jsonl``, ``direct.json``) with the
branch's, through ``evidence.compare_records``: no tracebacks, the new
error type names read as TaggingError on exactly three fields, and every
other byte identical. :data:`COMPARE_MUTANTS` and the two in-process
normaliser mutants each must fail exactly their own comparison.

    python -m scripts.harness.examples.kamp839_evidence --controls \\
        --compare-tree origin/main
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

from ..controls import HarnessCannotFail, Outcome, check_controls, mutant, worktree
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
    # KAMP-862 removed the conflict gate, and its mutant with it
    # (mutant-gate-on-track-artist). Its own mutants, walked through:
    # E13 and E16 lose their flag and come out auto_fix.
    "mutant-no-album-search-flag": (
        "kamp_core/album_evidence.py",
        '        if match.source == "album_search":\n'
        "            flags.add(Reason.ALBUM_SEARCH_ONLY)\n",
        '        if match.source == "album_search":\n            pass\n',
    ),
    # E19's 503 raises LookupUnavailableError (_hydrate doesn't swallow
    # it); read as "none", decide records no_match_found. E21 is unaffected.
    "mutant-lookup-failed-as-no-match": (
        "kamp_daemon/pipeline_impl.py",
        '        logger.warning("MusicBrainz could not be reached: %s", exc)\n'
        '        return "failed"\n',
        '        logger.warning("MusicBrainz could not be reached: %s", exc)\n'
        '        return "none"\n',
    ),
    # E21's 400 reads lookup_failed. E14 (an offline miss) stays not measured.
    "mutant-refused-as-failed": (
        "kamp_daemon/pipeline_impl.py",
        '        logger.warning("MusicBrainz refused the lookup: %s", exc)\n'
        '        return "refused"\n',
        '        logger.warning("MusicBrainz refused the lookup: %s", exc)\n'
        '        return "failed"\n',
    ),
    # resolve ignores the claim: every claimed control searches first.
    "mutant-rank-by-search": (
        "kamp_daemon/ext/builtin/musicbrainz.py",
        "        if claimed_mbids is not None:\n",
        "        if False:\n",
    ),
    "mutant-evidence-album-artist": (
        "kamp_core/album_evidence.py",
        "                    artist=credit_phrase(credit),\n",
        "                    artist=album_artist,\n",
    ),
}

#: The tree before KAMP-874 (KAMP-866 and KAMP-868 have merged).
MAIN_TREE = "origin/main"

#: Trees whose release lookups ask for other includes than the branch's, so
#: every lookup key differs and the branch's control cache cannot answer
#: them offline (a cache change, the KAMP-76 lesson). Each runs online
#: against the loopback stand-in with its own control cache; its stand-in
#: requests are counted apart from the offline runs, which must make none.
#: Main left it with KAMP-866: its includes are the branch's.
ONLINE_TREES = frozenset({"mutant-no-artist-credits"})

#: KAMP-874's proof mutants, run only with ``--compare-tree``, offline on the
#: branch's cache. Each was walked through against the code before the run.
COMPARE_MUTANTS: dict[str, tuple[str, str, str]] = {
    # Every written file loses its pairing (no title, number or recording
    # id from the release), while match_release_tracks still runs, so the
    # evidence child's pairing and every decision are unchanged.
    "mutant-resolve-drops-matches": (
        "kamp_daemon/ext/builtin/musicbrainz.py",
        "        enriched = [_apply_release(t, release, m) for t, m in zip(tracks, matches)]\n",
        "        enriched = [_apply_release(t, release, None) for t, m in zip(tracks, matches)]\n",
    ),
    # A 400 retried like a 5xx: E14 makes 4 attempts, not 1, and raises
    # "failed after 3 retries". Its control still reads "cache miss".
    "mutant-refused-retried": (
        "kamp_daemon/tagger.py",
        "            if code in _NOT_RETRIED:\n",
        "            if False:\n",
    ),
    # decide() reading the source the child now passes: tier 2's E13 and
    # E16 become fix_and_flag with album_search_only.
    "mutant-decide-reads-source": (
        "kamp_core/album_evidence.py",
        "        if match.close_runner_up:\n"
        "            flags.add(Reason.SEVERAL_CLOSE_MATCHES)\n",
        "        if match.close_runner_up:\n"
        "            flags.add(Reason.SEVERAL_CLOSE_MATCHES)\n"
        '        if match.source == "album_search":\n'
        "            flags.add(Reason.ALBUM_SEARCH_ONLY)\n",
    ),
}

#: The parent-side normaliser mutants (``compare_records`` is parent code,
#: so a worktree edit would never run): applied in this process.
NORMALISE_BLANKS = "mutant-normalise-blanks"
NORMALISE_WIDE = "mutant-normalise-wide"

#: The artist controls every resolve-drops-matches comparison must include.
RESOLVE_DROP_REQUIRED = frozenset(
    {"E17-compilation-va", "E18-feat-track-two", "E18b-feat-track-one"}
)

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
    # KAMP-862: E20's three claimed tracks are unknown durations too.
    "mutant-unknown-durations-confident": {
        "E9-three-tracks",
        "E20-tagged-ep",
        "run-checks",
    },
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
    # KAMP-862: E17b is written now (no gate), so every artist mutant
    # fails it too.
    "mutant-release-artist": {
        "E17-compilation-va",
        "E17b-compilation-real-artists",
        "E18-feat-track-two",
        "E18b-feat-track-one",
        "run-checks",
    },
    "mutant-no-artist-credits": {
        "E17-compilation-va",
        "E17b-compilation-real-artists",
        "E18-feat-track-two",
        "E18b-feat-track-one",
        "run-checks",
    },
    "mutant-evidence-album-artist": {
        "E17-compilation-va",
        "E17b-compilation-real-artists",
        "E18-feat-track-two",
        "E18b-feat-track-one",
        "run-checks",
    },
    # KAMP-862 (written before the first run, each walked through).
    "mutant-no-album-search-flag": {
        "E13-album-search-only",
        "E16-first-lookup-gone",
        "run-checks",
    },
    "mutant-lookup-failed-as-no-match": {"E19-lookup-unavailable", "run-checks"},
    "mutant-refused-as-failed": {"E21-lookup-refused", "run-checks"},
    # The plan named E15 only. Walked through, every claimed control
    # searches: E20 records searches, and E19's and E21's searches run
    # before their forced lookup, so all four fail "release lookups only".
    "mutant-rank-by-search": {
        "E15-already-tagged",
        "E19-lookup-unavailable",
        "E20-tagged-ep",
        "E21-lookup-refused",
        "run-checks",
    },
    # main (KAMP-874 merged, before KAMP-862): the evidence is the child's
    # rebuild, which decides tier 2 unflagged (E13, E16); the all-tagged
    # skip never looks E15, E19, E20 or E21 up; the gate keeps E17b.
    MAIN_TREE: {
        "E13-album-search-only",
        "E15-already-tagged",
        "E16-first-lookup-gone",
        "E17b-compilation-real-artists",
        "E19-lookup-unavailable",
        "E20-tagged-ep",
        "E21-lookup-refused",
        "run-checks",
    },
}

#: Every name a ``--compare-tree`` tree reports: its own controls plus the
#: comparison against the compare tree.
COMPARE_SCENARIOS = [*SCENARIOS, *ev.compare_names()]


def resolve_drop_failures(main: ev.TreeRecords) -> set[str]:
    """The comparisons mutant-resolve-drops-matches must fail, from the
    compare tree's own records: every control whose files main wrote with
    a recording id (the mutant writes none). Must include the artist
    controls, which is checked against the records, not assumed."""
    names = {
        ev.COMPARE_PREFIX + spec.name
        for spec in ev.EVIDENCE_CONTROLS
        if any(
            t.get("recording_mbid")
            for t in ((main.outcomes.get(spec.key) or {}).get("evidence") or {}).get(
                "on_disk", []
            )
        )
    }
    missing = {ev.COMPARE_PREFIX + n for n in RESOLVE_DROP_REQUIRED} - names
    if missing:
        raise HarnessCannotFail(
            f"main wrote no recording id for {sorted(missing)}: the resolve"
            " mutant could not fail them"
        )
    return names


def compare_expected(main: ev.TreeRecords) -> dict[str, set[str]]:
    """Each ``--compare-tree`` tree's expected failures, written before the
    first run (the resolve mutant's set is computed from main's records)."""
    return {
        "branch": set(),
        "mutant-resolve-drops-matches": {
            "E17-compilation-va",
            "E18-feat-track-two",
            "E18b-feat-track-one",
            "run-checks",
            *resolve_drop_failures(main),
        },
        "mutant-refused-retried": {ev.COMPARE_PREFIX + "E14-withheld"},
        "mutant-decide-reads-source": {
            "E13-album-search-only",
            "E16-first-lookup-gone",
            "run-checks",
            ev.COMPARE_PREFIX + "E13-album-search-only",
            ev.COMPARE_PREFIX + "E16-first-lookup-gone",
        },
        NORMALISE_BLANKS: {ev.COMPARE_NORMALISATION},
        NORMALISE_WIDE: {ev.COMPARE_NORMALISATION},
    }


def normalise_blanks(_value: object) -> object:
    """Mutant: every whitelisted field becomes ""."""
    return ""


def normalise_wide(value: object) -> object:
    """Mutant: also rewrites a field outside the whitelist (the decision)."""
    if isinstance(value, dict):
        return {}
    return ev.normalise_type_name(value)


def compare_in_process(
    label: str, main: ev.TreeRecords, branch: ev.TreeRecords
) -> list[Outcome]:
    """The branch comparison with the normaliser mutated in this process."""
    saved = (ev.NORMALISER, dict(ev.NORMALISED_FIELDS))
    try:
        if label == NORMALISE_BLANKS:
            ev.NORMALISER = normalise_blanks
        elif label == NORMALISE_WIDE:
            ev.NORMALISER = normalise_wide
            ev.NORMALISED_FIELDS["outcomes"] = (
                *ev.NORMALISED_FIELDS["outcomes"],
                "evidence.decision",
            )
        else:
            raise ValueError(label)
        return ev.compare_records(main, branch)
    finally:
        ev.NORMALISER = saved[0]
        ev.NORMALISED_FIELDS.clear()
        ev.NORMALISED_FIELDS.update(saved[1])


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
    ap.add_argument(
        "--compare-tree",
        default=None,
        metavar="REF",
        help="KAMP-874: compare the branch's records with REF's (and the proof"
        " mutants'); REF must ask for the branch's includes",
    )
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

        def run_offline(label: str, tree: Path) -> list[Outcome]:
            """A run on the branch's control cache, which must answer all."""
            _, outcomes = run_tree(
                label,
                tree,
                scratch / label,
                production,
                control_cache=control_cache,
                upstream=upstream.url,
                offline=True,
            )
            return outcomes

        if args.controls:
            for label, (path, old, new) in MUTANTS.items():
                with mutant(path, old, new, scratch / "trees") as tree:
                    if label in ONLINE_TREES:
                        results[label] = run_online(label, tree)
                        continue
                    results[label] = run_offline(label, tree)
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
                if MAIN_TREE in ONLINE_TREES:
                    results[MAIN_TREE] = run_online("main", main_tree)
                else:
                    results[MAIN_TREE] = run_offline("main", main_tree)
        compare: dict[str, list[Outcome]] = {}
        if args.compare_tree:
            with worktree(args.compare_tree, scratch / "trees") as ref_tree:
                run_offline("compare-tree", ref_tree)
            ref = ev.TreeRecords.load(scratch / "compare-tree")
            branch_records = ev.TreeRecords.load(scratch / "branch")
            compare["branch"] = results["branch"] + ev.compare_records(
                ref, branch_records
            )
            for label, (path, old, new) in COMPARE_MUTANTS.items():
                with mutant(path, old, new, scratch / "trees") as tree:
                    own = run_offline(label, tree)
                compare[label] = own + ev.compare_records(
                    ref, ev.TreeRecords.load(scratch / label)
                )
            for label in (NORMALISE_BLANKS, NORMALISE_WIDE):
                compare[label] = results["branch"] + compare_in_process(
                    label, ref, branch_records
                )
            for label, outcomes in compare.items():
                for o in outcomes:
                    if o.name.startswith(ev.COMPARE_PREFIX) or o.name.startswith(
                        "compare-"
                    ):
                        print(f"  [{label}] {o.result:4}  {o.name}: {o.detail}")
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
    if compare:
        ref = ev.TreeRecords.load(scratch / "compare-tree")
        check_controls(compare, compare_expected(ref), expected_names=COMPARE_SCENARIOS)
        print(
            f"KAMP-874 proof: the branch's records equal {args.compare_tree}'s,"
            " and every proof mutant failed exactly what it must",
            flush=True,
        )
    if not args.controls:
        failed = [o.name for o in results["branch"] if not o.passed]
        print("branch:", "ok" if not failed else f"FAILED {failed}")
        return 1 if failed else 0
    check_controls(results, EXPECTED_FAILURES, expected_names=SCENARIOS)
    print("KAMP-839 harness: every tree failed exactly what it must", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
