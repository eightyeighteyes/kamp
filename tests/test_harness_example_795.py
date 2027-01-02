"""KAMP-817: the KAMP-795 Electron example's control expectations.

The expectations were written from App.tsx and panelPlacement.ts before
any run, and --controls fails if a tree disagrees. These tests pin them,
and the facts they rest on, so an edit can't quietly weaken the control.
"""

from __future__ import annotations

import re

import pytest

from scripts.harness.controls import ControlMismatch, Outcome
from scripts.harness.examples import kamp795_playlists as ex
from scripts.harness.isolation import REPO_ROOT


def test_check_names_are_the_drivers_twelve_unique_checks() -> None:
    assert len(ex.CHECK_NAMES) == len(set(ex.CHECK_NAMES)) == 12
    source = ex.DRIVER.read_text(encoding="utf-8")
    for name in ex.CHECK_NAMES:
        # Exactly once as a string literal: a renamed check fails here, not
        # as a confusing "stopped early" in CI.
        assert source.count(f"'{name}'") == 1, name


def test_mutant_must_fail_only_the_legacy_check_and_branch_nothing() -> None:
    assert ex.EXPECTED_FAILURES == {"branch": set(), "mutant": {ex.LEGACY}}
    assert ex.LEGACY in ex.CHECK_NAMES


def test_mutant_edit_matches_exactly_once() -> None:
    text = (REPO_ROOT / ex.MUTANT_FILE).read_text(encoding="utf-8")
    assert text.count(ex.MUTANT_OLD) == 1


def test_registration_order_puts_playlists_after_library() -> None:
    """The fact the control rests on: placeNewPanel follows this order, and
    appending (the mutant) moves Playlists behind Crate."""
    app = (REPO_ROOT / "kamp_ui/src/renderer/src/App.tsx").read_text(encoding="utf-8")
    ids = re.findall(r"registerBuiltInPanel\(\{\s*id: '(kamp\.[a-z-]+)'", app)
    main = ids[: ids.index("kamp.wishlist") + 1]
    assert main == [
        "kamp.base-kamp",
        "kamp.library",
        # KAMP-846 put Needs Review between the two.
        "kamp.review",
        "kamp.playlists",
        "kamp.now-playing",
        "kamp.downloads",
        "kamp.crate",
        "kamp.wishlist",
    ]


def test_the_smoke_is_the_only_harness_ci_names() -> None:
    """KAMP-897: a ticket's harness runs by dispatch, never on every PR."""
    workflow = REPO_ROOT / ".github/workflows/harness-electron.yml"
    named = re.findall(r"kamp\d+_\w+", workflow.read_text(encoding="utf-8"))
    assert set(named) == {"kamp795_playlists"}


def test_mutant_failing_the_legacy_check_another_way_is_a_mismatch() -> None:
    wrong = [Outcome(ex.LEGACY, "FAIL", "Base Kamp | Playlists | Needs Review")]
    with pytest.raises(ControlMismatch):
        ex.check_mutant_reason(wrong)
    right = [
        Outcome(
            ex.LEGACY,
            "FAIL",
            "Base Kamp | Library | Now Playing | Needs Review | Playlists",
        )
    ]
    ex.check_mutant_reason(right)
