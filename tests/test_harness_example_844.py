"""KAMP-844: the MusicBrainz dialog Electron example's control expectations.

The expectations were written from the final check sequence before any run,
and --controls fails if a tree disagrees. These tests pin them, and the facts
they rest on, so an edit can't quietly weaken the control. The end-to-end run
itself needs 47483 free (Linux CI, harness-electron.yml).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mutagen import id3

from scripts.harness.controls import ControlMismatch, Outcome
from scripts.harness.examples import kamp844_mb_dialog as ex
from scripts.harness.isolation import REPO_ROOT
from scripts.harness.media import set_mp3_date


def test_check_names_are_the_drivers_fifteen_unique_checks() -> None:
    assert len(ex.CHECK_NAMES) == len(set(ex.CHECK_NAMES)) == 15
    source = ex.DRIVER.read_text(encoding="utf-8")
    for name in ex.CHECK_NAMES:
        # Exactly once as a string literal: a renamed check fails here, not
        # as a confusing "stopped early" in CI.
        assert source.count(f"'{name}'") == 1, name


def test_every_harness_wait_dumps_the_page_before_giving_up() -> None:
    """CI run 51627265721 said only "the dialog never opened". A wait that
    fails must name its cause: the pill's state, what the click hit, what the
    stub saw and what the renderer logged."""
    source = ex.DRIVER.read_text(encoding="utf-8")
    bare = [
        ln.strip()
        for ln in source.splitlines()
        if "throw new Error(" in ln and "await" in ln
    ]
    assert bare == [], "route a failed wait through giveUp(), which dumps state"
    assert "stub.served" in source
    page = (ex.DRIVER.parent / "harness" / "page.mjs").read_text(encoding="utf-8")
    for evidence in ("elementFromPoint", "Log.entryAdded", "stubState()"):
        assert evidence in page, evidence


def test_expected_failures_are_pinned() -> None:
    assert ex.EXPECTED_FAILURES == {
        "branch": set(),
        "mutant-applyall": {ex.ALL_LOCAL, ex.TRACKS_MB, ex.KEYS},
        "mutant-nostop": {ex.NO_LEAK},
        "mutant-numbers": {ex.APPLY},
    }
    for failures in ex.EXPECTED_FAILURES.values():
        assert failures <= set(ex.CHECK_NAMES)
    assert set(ex.MUTANTS) == {k for k in ex.EXPECTED_FAILURES if k != "branch"}


@pytest.mark.parametrize("label", sorted(ex.MUTANTS))
def test_each_mutant_edit_matches_exactly_once(label: str) -> None:
    path, old, new = ex.MUTANTS[label]
    text = (REPO_ROOT / path).read_text(encoding="utf-8")
    assert text.count(old) == 1
    assert old != new


def test_the_stop_mutant_removes_the_only_key_stop() -> None:
    """The fact mutant-nostop rests on: the dialog stops keys in one place."""
    path, old, _ = ex.MUTANTS["mutant-nostop"]
    text = (REPO_ROOT / path).read_text(encoding="utf-8")
    keydown_stops = [ln for ln in text.splitlines() if "e.stopPropagation()" in ln]
    # The other stop is the backdrop click guard (onClick), not a key.
    assert [ln.strip() for ln in keydown_stops if "onClick" not in ln] == [old]


def test_no_leak_is_the_last_check() -> None:
    """On a leak, ? and Q open overlays; they must not disturb later checks."""
    assert ex.CHECK_NAMES[-1] == ex.NO_LEAK


def test_every_tree_gets_its_own_library(tmp_path: Path) -> None:
    """Check 14 writes tags, so the trees must not share one (review B4)."""
    roots = {ex.library_root(tmp_path, label) for label in ex.EXPECTED_FAILURES}
    assert len(roots) == len(ex.EXPECTED_FAILURES)
    for label in ex.EXPECTED_FAILURES:
        assert ex.library_root(tmp_path, label).is_relative_to(tmp_path / label)


def test_set_mp3_date_rewrites_only_the_date(tmp_path: Path) -> None:
    """The split-album fixture: track 5 re-dated, everything else kept."""
    path = tmp_path / "05.mp3"
    # A fake MP3 (root CLAUDE.md: Testing): an ID3 header, no real frames.
    path.write_bytes(b"\xff\xfb" * 64)
    tags = id3.ID3()
    tags.add(id3.TDRC(encoding=3, text="2024"))
    tags.add(id3.TIT2(encoding=3, text="MBAlbum 5"))
    tags.save(str(path))

    set_mp3_date(path, "2023")

    after = id3.ID3(str(path))
    assert [str(t) for t in after.getall("TDRC")] == ["2023"]
    assert str(after.getall("TIT2")[0]) == "MBAlbum 5"


def test_a_mutant_failing_another_way_is_a_mismatch() -> None:
    right_applied = '{"closed":true,"written":true,"discWritten":false}'

    def outcomes(
        leak: str, local: str, applied: str = right_applied
    ) -> dict[str, list[Outcome]]:
        return {
            "mutant-nostop": [Outcome(ex.NO_LEAK, "FAIL", leak)],
            "mutant-applyall": [Outcome(ex.ALL_LOCAL, "FAIL", local)],
            "mutant-numbers": [Outcome(ex.APPLY, "FAIL", applied)],
        }

    right_local = 'rows={"album:label":"MB"} album:title=MB page=All MusicBrainz'
    ex.check_mutant_reasons(outcomes('window=["ArrowRight"] document=[]', right_local))
    with pytest.raises(ControlMismatch):
        ex.check_mutant_reasons(outcomes("window=[] document=[]", right_local))
    with pytest.raises(ControlMismatch):
        ex.check_mutant_reasons(outcomes("error: the dialog never opened", right_local))
    with pytest.raises(ControlMismatch):
        ex.check_mutant_reasons(outcomes('window=["l"]', "error: no All local in page"))
    with pytest.raises(ControlMismatch):
        ex.check_mutant_reasons(
            outcomes(
                'window=["l"]',
                right_local,
                '{"closed":true,"written":false,"discWritten":false}',
            )
        )
