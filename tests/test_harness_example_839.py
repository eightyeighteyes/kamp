"""KAMP-839: the evidence harness's mutant controls stay able to fail.

The full ``--controls`` run builds twelve trees (about a minute), so it is
a manual step (scripts/harness/README.md); this pins what keeps it
meaningful: each mutant's edit still matches exactly once in the file it
names, and every mutant is expected to fail a real control.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts.harness.controls import HarnessCannotFail
from scripts.harness.examples import kamp839_evidence as k839
from scripts.harness.isolation import REPO_ROOT
from scripts.harness.tagcompare import evidence as ev


def test_each_mutant_edit_matches_exactly_once() -> None:
    for label, (path, old, new) in {**k839.MUTANTS, **k839.COMPARE_MUTANTS}.items():
        text = (REPO_ROOT / path).read_text(encoding="utf-8")
        assert text.count(old) == 1 and old != new, label


def test_every_mutant_fails_a_named_control_and_the_branch_fails_none() -> None:
    assert k839.EXPECTED_FAILURES["branch"] == set()
    assert set(k839.EXPECTED_FAILURES) == {
        "branch",
        *k839.MUTANTS,
        k839.CLASSIFIER_MUTANT,
        k839.MAIN_TREE,
    }
    for tree, names in k839.EXPECTED_FAILURES.items():
        assert names <= set(k839.SCENARIOS), tree
        if tree != "branch":
            # One rule broken: its own control(s), and the run's exit code.
            assert "run-checks" in names and len(names) >= 2, tree


def test_every_control_is_some_mutant_s_target_or_a_not_measured_case() -> None:
    targeted = {n for names in k839.EXPECTED_FAILURES.values() for n in names}
    untargeted = set(ev.CONTROL_NAMES) - targeted
    # E1 (clean) and E7 (no match) are covered by the always-auto-fix /
    # always-hold checks in test_harness_tagcompare_evidence.py instead.
    # KAMP-862 looks E15 up, so mutant-rank-by-search targets it now.
    assert untargeted == {"E1-clean", "E7-not-in-catalogue"}


def test_main_fails_exactly_what_kamp_862_changed() -> None:
    # Positive control (a): the branch's table against the old code
    # (KAMP-874 merged): every control whose decision the pipeline now
    # makes, and nothing else. M2 passes there since KAMP-874.
    assert k839.EXPECTED_FAILURES[k839.MAIN_TREE] == {
        "E13-album-search-only",
        "E15-already-tagged",
        "E16-first-lookup-gone",
        "E17b-compilation-real-artists",
        "E19-lookup-unavailable",
        "E20-tagged-ep",
        "E21-lookup-refused",
        "run-checks",
    }


def test_trees_with_other_includes_fill_their_own_control_cache() -> None:
    # KAMP-866: their lookup keys differ from the branch's, so the branch's
    # cache would answer every lookup as a miss ("not measured"). Main asks
    # for the branch's includes since KAMP-866, so it runs offline.
    assert k839.ONLINE_TREES == {"mutant-no-artist-credits"}
    assert k839.ONLINE_TREES <= {*k839.MUTANTS, k839.MAIN_TREE}


# ------------------------------------------------- the KAMP-874 comparison

_E7 = next(s for s in ev.EVIDENCE_CONTROLS if s.name.startswith("E7-"))
_E14 = next(s for s in ev.EVIDENCE_CONTROLS if s.name.startswith("E14-"))
_E17 = next(s for s in ev.EVIDENCE_CONTROLS if s.name.startswith("E17-"))


def _tree(typed: bool) -> ev.TreeRecords:
    """Records shaped like the evidence child's; *typed* uses the branch's
    error names."""
    outcomes: dict[str, dict[str, Any]] = {}
    for spec in ev.EVIDENCE_CONTROLS:
        outcomes[spec.key] = {
            "item": spec.key,
            "outcome": "tagged",
            "error": "",
            "local_repair": {"changes": 0},
            "evidence": {
                "lookup_called": True,
                "lookup_error": "",
                "decision": {"outcome": "auto_fix", "reasons": []},
                "on_disk": [{"recording_mbid": "", "title": "t"}],
            },
        }
    e7 = "NoReleaseFoundError" if typed else "TaggingError"
    e14 = "LookupRefusedError" if typed else "TaggingError"
    outcomes[_E7.key]["evidence"][
        "lookup_error"
    ] = f"{e7}: No parseable MusicBrainz release for artist='A' album='B'"
    outcomes[_E14.key]["evidence"][
        "lookup_error"
    ] = f"{e14}: MusicBrainz refused the request (HTTP 400): caused by: x"
    for spec in ev.EVIDENCE_CONTROLS:
        if spec.name.startswith(("E17-", "E18-", "E18b-", "E1-")):
            outcomes[spec.key]["evidence"]["on_disk"] = [
                {"recording_mbid": "rec-1", "title": "t"}
            ]
    direct = {
        "M1-rank-by-mbid": {"source": "mbid", "mb_calls": ["get_release_by_id"]},
        "M2-rank-by-mbid-gone": {
            "error_type": "NoReleaseFoundError" if typed else "TaggingError",
            "error": "none of the files' release MBIDs resolved",
        },
    }
    return ev.TreeRecords(outcomes, direct)


def _failed(outcomes: list[Any]) -> set[str]:
    return {o.name for o in outcomes if not o.passed}


def test_the_branch_records_equal_main_s_by_type_name_only() -> None:
    outcomes = ev.compare_records(_tree(typed=False), _tree(typed=True))
    assert [o.name for o in outcomes] == list(ev.compare_names())
    assert _failed(outcomes) == set()


def test_a_tree_compared_with_itself_rewrites_nothing_and_fails_step_3() -> None:
    # The exact-set rule: comparing main with main normalises no field, so
    # the expected three rewrites are missing. A broken tree that no longer
    # raises the typed errors can't pass.
    outcomes = ev.compare_records(_tree(typed=False), _tree(typed=False))
    assert _failed(outcomes) == {ev.COMPARE_NORMALISATION}


def test_timings_are_stripped_and_tracebacks_fail() -> None:
    main, branch = _tree(typed=False), _tree(typed=True)
    branch.outcomes[_E17.key]["seconds"] = 9.5
    branch.outcomes[_E17.key]["evidence"]["stages"] = [["Tagging", 0.1]]
    assert _failed(ev.compare_records(main, branch)) == set()
    branch.outcomes[_E17.key]["error"] = "Traceback (most recent call last): ..."
    # Named on its own (a crash is a finding), as well as differing.
    assert _failed(ev.compare_records(main, branch)) == {
        ev.COMPARE_TRACEBACKS,
        ev.COMPARE_PREFIX + _E17.name,
    }
    main.outcomes[_E7.key]["evidence"]["build_error"] = "Traceback: x"
    assert ev.COMPARE_TRACEBACKS in _failed(ev.compare_records(main, branch))


def test_a_message_change_behind_a_typed_name_fails_its_comparison() -> None:
    # mutant-refused-retried's shape: the type name is normalised, the
    # message after it is not.
    branch = _tree(typed=True)
    branch.outcomes[_E14.key]["evidence"][
        "lookup_error"
    ] = "LookupUnavailableError: MusicBrainz request failed after 3 retries: x"
    assert _failed(ev.compare_records(_tree(typed=False), branch)) == {
        ev.COMPARE_PREFIX + _E14.name
    }


def test_a_missing_record_fails_its_comparison() -> None:
    branch = _tree(typed=True)
    del branch.outcomes[_E17.key]
    assert _failed(ev.compare_records(_tree(typed=False), branch)) == {
        ev.COMPARE_PREFIX + _E17.name
    }


@pytest.mark.parametrize("label", [k839.NORMALISE_BLANKS, k839.NORMALISE_WIDE])
def test_each_normaliser_mutant_fails_only_step_3(label: str) -> None:
    # Walked through on records of the real shape: blanking the whitelisted
    # fields, or rewriting a field outside it, leaves step 4 identical and
    # breaks only "the type name only, on exactly these fields".
    outcomes = k839.compare_in_process(label, _tree(typed=False), _tree(typed=True))
    assert _failed(outcomes) == {ev.COMPARE_NORMALISATION}
    assert k839.compare_expected(_tree(typed=False))[label] == {
        ev.COMPARE_NORMALISATION
    }
    # The patch is undone.
    assert ev.NORMALISER is ev.normalise_type_name
    assert ev.NORMALISED_FIELDS == {
        "outcomes": ("evidence.lookup_error",),
        "direct": ("error_type",),
    }


def test_the_resolve_mutant_s_set_comes_from_main_s_records() -> None:
    main = _tree(typed=False)
    want = {
        ev.COMPARE_PREFIX + s.name
        for s in ev.EVIDENCE_CONTROLS
        if s.name.startswith(("E17-", "E18-", "E18b-", "E1-"))
    }
    assert k839.resolve_drop_failures(main) == want
    expected = k839.compare_expected(main)["mutant-resolve-drops-matches"]
    assert want <= expected and k839.RESOLVE_DROP_REQUIRED <= expected
    # Main records with no recording id on an artist control: the mutant
    # could not fail it, so the run refuses rather than shrink the set.
    main.outcomes[_E17.key]["evidence"]["on_disk"] = [{"recording_mbid": ""}]
    with pytest.raises(HarnessCannotFail):
        k839.resolve_drop_failures(main)


def test_every_compare_tree_fails_a_named_scenario_and_the_branch_none() -> None:
    expected = k839.compare_expected(_tree(typed=False))
    assert expected["branch"] == set()
    assert set(expected) == {
        "branch",
        *k839.COMPARE_MUTANTS,
        k839.NORMALISE_BLANKS,
        k839.NORMALISE_WIDE,
    }
    for tree, names in expected.items():
        assert names <= set(k839.COMPARE_SCENARIOS), tree
        if tree != "branch":
            assert any(n.startswith("compare") for n in names), tree


def test_records_load_from_a_run_scratch(tmp_path: Path) -> None:
    out = tmp_path / "controls" / "kamp-out"
    out.mkdir(parents=True)
    (out / "outcomes.jsonl").write_text(
        json.dumps({"item": "a", "error": ""}) + "\n\n", encoding="utf-8"
    )
    (out / "direct.json").write_text(json.dumps({"M1": {"x": 1}}), encoding="utf-8")
    tree = ev.TreeRecords.load(tmp_path)
    assert tree.outcomes == {"a": {"item": "a", "error": ""}}
    assert tree.direct == {"M1": {"x": 1}}
    assert ev.TreeRecords.load(tmp_path / "none") == ev.TreeRecords({}, {})
