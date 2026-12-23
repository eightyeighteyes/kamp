"""KAMP-815: the KAMP-793 worked example's control expectations.

The expectations are the point of the example: they were written from the
1a26797c diff before any control ran, and --controls fails if a tree
disagrees. These tests pin them so an edit can't quietly weaken a control.
"""

from __future__ import annotations

import pytest

from scripts.harness.controls import ControlMismatch, Outcome
from scripts.harness.examples import kamp793_previous as ex


def test_scenario_names_are_unique() -> None:
    names = [s.name for s in ex.SCENARIOS]
    assert len(names) == len(set(names)) == 12


def test_before_fix_must_fail_the_nine_changed_behaviours() -> None:
    expected = ex.EXPECTED_FAILURES[f"ref:{ex.BEFORE_FIX}"]
    assert len(expected) == 9
    assert ex.GAPLESS in expected and ex.RESTORE in expected
    assert not expected & ex.UNCHANGED
    assert len(ex.UNCHANGED) == 3


def test_mutant_must_fail_only_gapless_and_branch_nothing() -> None:
    assert ex.EXPECTED_FAILURES["mutant"] == {ex.GAPLESS}
    assert ex.EXPECTED_FAILURES["branch"] == set()


def test_mutant_failing_gapless_for_another_reason_is_a_mismatch() -> None:
    timeout = [Outcome(ex.GAPLESS, "FAIL", "TimeoutError: natural EOF")]
    with pytest.raises(ControlMismatch):
        ex.check_mutant_reason(timeout)
    right = [
        Outcome(ex.GAPLESS, "FAIL", "transition was not gapless: had_lookahead=False")
    ]
    ex.check_mutant_reason(right)


def test_mutant_line_is_in_the_restart_branch_exactly_once() -> None:
    text = (ex.REPO_ROOT / ex.MUTANT_FILE).read_text(encoding="utf-8")
    assert text.count(ex.MUTANT_LINE) == 1
