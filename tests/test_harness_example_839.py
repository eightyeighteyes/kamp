"""KAMP-839: the evidence harness's mutant controls stay able to fail.

The full ``--controls`` run builds twelve trees (about a minute), so it is
a manual step (scripts/harness/README.md); this pins what keeps it
meaningful: each mutant's edit still matches exactly once in the file it
names, and every mutant is expected to fail a real control.
"""

from __future__ import annotations

from scripts.harness.examples import kamp839_evidence as k839
from scripts.harness.isolation import REPO_ROOT
from scripts.harness.tagcompare import evidence as ev


def test_each_mutant_edit_matches_exactly_once() -> None:
    for label, (path, old, new) in k839.MUTANTS.items():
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
    # E1 (clean), E7 (no match) and E15 (no candidate path) are covered by
    # the always-auto-fix / always-hold checks in
    # test_harness_tagcompare_evidence.py instead.
    assert untargeted == {
        "E1-clean",
        "E7-not-in-catalogue",
        "E15-already-tagged",
    }


def test_main_fails_exactly_what_kamp_866_changed() -> None:
    # Positive control (a): the branch's table against the old code. KAMP-861
    # has merged, so main passes E13, E16, M1 and M2 now; it writes the
    # release artist on every written track, and gates E17b like the branch.
    assert k839.EXPECTED_FAILURES[k839.MAIN_TREE] == {
        "E17-compilation-va",
        "E18-feat-track-two",
        "E18b-feat-track-one",
        "run-checks",
    }


def test_trees_with_other_includes_fill_their_own_control_cache() -> None:
    # KAMP-866: their lookup keys differ from the branch's, so the branch's
    # cache would answer every lookup as a miss ("not measured").
    assert k839.ONLINE_TREES == {k839.MAIN_TREE, "mutant-no-artist-credits"}
    assert k839.ONLINE_TREES <= {*k839.MUTANTS, k839.MAIN_TREE}
