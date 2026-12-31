"""KAMP-873: the concurrent-opens harness stays able to fail.

The harness starts real processes and daemons (minutes per tree), so it is
a manual step (scripts/harness/README.md). This pins what keeps it
meaningful: each mutant matches exactly once at HEAD, every control is
expected to fail something it can't pass optionally, and the pure checks
fail on the shapes the controls produce. A check that cannot run is a
FAIL, never a skip.
"""

from __future__ import annotations

from typing import Any

from scripts.harness.controls import Outcome
from scripts.harness.examples import kamp873_concurrent_opens as k873
from scripts.harness.isolation import REPO_ROOT


def test_each_mutant_edit_matches_exactly_once() -> None:
    for label, (path, old, new) in k873.MUTANTS.items():
        text = (REPO_ROOT / path).read_text(encoding="utf-8")
        assert text.count(old) == 1 and old != new, label


def test_every_control_has_a_required_failure_it_cannot_skip() -> None:
    assert k873.EXPECTED_FAILURES["branch"] == set()
    assert "branch" not in k873.OPTIONAL
    assert set(k873.EXPECTED_FAILURES) == {"branch", k873.MAIN_TREE, *k873.MUTANTS}
    for tree, names in k873.EXPECTED_FAILURES.items():
        assert names <= set(k873.CHECKS), tree
        # A required failure can't also be optional: it would never be judged.
        assert not names & k873.OPTIONAL.get(tree, set()), tree
    assert k873.EXPECTED_FAILURES[k873.MAIN_TREE] >= {k873.P1}
    assert k873.EXPECTED_FAILURES["mutant-pipeline-no-index"] == {k873.D1, k873.D2}


def test_judged_reports_an_optional_failure_as_a_pass_only_where_optional() -> None:
    fail = [Outcome(k873.D1, "FAIL", "lost")]
    assert judged_result(k873.MAIN_TREE, fail) == "PASS"
    assert judged_result("branch", fail) == "FAIL"
    assert judged_result("mutant-pipeline-no-index", fail) == "FAIL"


def judged_result(tree: str, outcomes: list[Outcome]) -> str:
    return k873.judged(tree, outcomes)[0].result


def test_the_catalogue_holds_every_round_with_unique_titles() -> None:
    rounds = k873.specs()
    assert [len(r) for r in rounds] == [k873.ALBUMS_PER_ROUND] * k873.ROUNDS_D
    albums = [s.album for r in rounds for s in r]
    releases = {s.release for r in rounds for s in r}
    assert len(set(albums)) == len(albums) == len(releases)
    titles = [s.title(i) for r in rounds for s in r for i in range(1, s.tracks + 1)]
    assert len(set(titles)) == len(titles)
    assert len(k873.catalogue().releases) == len(albums)


def _opens(*workers: list[tuple[float, float, str]]) -> dict[str, Any]:
    return {
        "opens": [
            [
                {"round": i, "start": s, "end": e, "error": err}
                for i, (s, e, err) in enumerate(w)
            ]
            for w in workers
        ],
        "reader": {"ok": 10, "errors": 0, "samples": []},
    }


def test_p1_fails_an_open_error_and_needs_overlap_to_pass() -> None:
    ok = _opens([(0.0, 1.0, "")], [(0.5, 1.5, "")])
    assert k873.check_p1(ok, 2).passed
    raced = _opens(
        [(0.0, 1.0, "")],
        [(0.5, 1.5, "OperationalError: view tracks_with_stats already exists")],
    )
    assert k873.check_p1(raced, 2).result == "FAIL"
    serial = _opens([(0.0, 1.0, "")], [(1.0, 2.0, "")])
    assert "not measured" in k873.check_p1(serial, 2).detail
    assert k873.check_p1(ok, 3).result == "FAIL"  # an open went missing
    assert k873.check_p1(None, 2).result == "FAIL"


def test_overlap_counts_pairs_across_workers_only() -> None:
    same_worker = _opens([(0.0, 1.0, ""), (0.5, 1.5, "")])
    assert k873._overlapping_opens(same_worker["opens"]) == 0
    three = _opens([(0.0, 3.0, "")], [(1.0, 2.0, "")], [(1.5, 4.0, "")])
    assert k873._overlapping_opens(three["opens"]) == 3


def test_p2_fails_any_reader_error_and_no_reads() -> None:
    ok = _opens([(0.0, 1.0, "")])
    assert k873.check_p2(ok).passed
    ok["reader"] = {"ok": 5, "errors": 1, "samples": ["no such table"]}
    assert k873.check_p2(ok).result == "FAIL"
    ok["reader"] = {"ok": 0, "errors": 0, "samples": []}
    assert "not measured" in k873.check_p2(ok).detail
    assert k873.check_p2(None).result == "FAIL"


def test_d1_fails_a_lost_import_and_a_missing_track() -> None:
    mb = {"mb_release_id": "mb", "mb_recording_id": "mb"}
    rows = [(i, "A", dict(mb)) for i in range(4)]
    assert k873.check_d1(rows, ["A"]).passed
    lost = rows[:3] + [(3, "A", {})]  # no row means import
    assert k873.check_d1(lost, ["A"]).result == "FAIL"
    assert k873.check_d1(rows[:3], ["A"]).result == "FAIL"
    assert k873.check_d1(rows, ["A", "B"]).result == "FAIL"


def test_d2_fails_each_bad_line_and_an_empty_log() -> None:
    quiet = ["INFO Pipeline complete"]
    assert k873.check_d2(quiet).passed
    for bad in k873.BAD_LOG:
        assert k873.check_d2(quiet + [f"WARNING x: {bad}"]).result == "FAIL", bad
    assert k873.check_d2([]).result == "FAIL"
