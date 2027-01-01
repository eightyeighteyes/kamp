"""KAMP-849: the advanced edit Electron example's control expectations.

Written before any run, and --controls fails if a tree disagrees. These tests
pin them, and the facts they rest on, so an edit can't quietly weaken the
control. The end-to-end run itself needs 47483 free.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mutagen import id3

from scripts.harness.controls import ControlMismatch, Outcome
from scripts.harness.examples import kamp849_advanced_edit as ex
from scripts.harness.isolation import REPO_ROOT
from scripts.harness.media import set_mp3_artist, set_mp3_numbers


def test_check_names_are_the_drivers_unique_checks() -> None:
    assert len(ex.CHECK_NAMES) == len(set(ex.CHECK_NAMES)) == 16
    source = ex.DRIVER.read_text(encoding="utf-8")
    for name in ex.CHECK_NAMES:
        # Exactly once as a string literal: a renamed check fails here, not
        # as a confusing "stopped early" in CI.
        assert source.count(f"'{name}'") == 1, name


def test_expected_failures_are_pinned() -> None:
    assert ex.EXPECTED_FAILURES == {
        "branch": set(),
        "mutant-quick-stays-on": {ex.MODES},
        "mutant-same-value-is-a-change": {ex.STAGE, ex.REVERT},
        "mutant-enter-goes-across": {ex.RING},
        "mutant-undo-does-nothing": {ex.UNDO, ex.AUTO},
        "mutant-set-all-first-row": {ex.SET_ALL},
        "mutant-numbers-by-text": {ex.AUTO},
        "mutant-nothing-is-invalid": {ex.VALIDATE},
        "mutant-failed-is-written": {ex.SAVE_FAILS, ex.RETRY},
        "mutant-reload-takes-the-version": {ex.SAVE_FAILS, ex.RETRY, ex.EARLY},
        "mutant-failed-keeps-its-version": {ex.RETRY},
        "mutant-disc-is-dropped": {ex.PERSIST},
        "mutant-leaves-without-asking": {ex.LEAVE},
        "mutant-quick-tab-is-lost": {ex.QUICK},
        "mutant-mouse-ring": {ex.FOCUS},
        "mutant-keys-leak": {ex.KEYS},
    }
    assert set(ex.MUTANTS) == set(ex.EXPECTED_FAILURES) - {"branch"}


def test_every_check_has_a_mutant_that_fails_it() -> None:
    assert set().union(*ex.EXPECTED_FAILURES.values()) == set(ex.CHECK_NAMES)


@pytest.mark.parametrize("label", sorted(ex.MUTANTS))
def test_each_mutant_edit_matches_exactly_once(label: str) -> None:
    path, old, new = ex.MUTANTS[label]
    text = (REPO_ROOT / path).read_text(encoding="utf-8")
    assert text.count(old) == 1
    assert old != new


def test_the_key_leak_check_is_last() -> None:
    """On a leak, Space and the arrows move the player."""
    assert ex.CHECK_NAMES[-1] == ex.KEYS


def test_every_failure_must_be_for_its_own_reason() -> None:
    wanted = {(label, name) for label, f in ex.EXPECTED_FAILURES.items() for name in f}
    assert set(ex.REASONS) == wanted
    good = {
        label: [
            Outcome(name, "FAIL", ex.REASONS.get((label, name), ""))
            for name in ex.CHECK_NAMES
        ]
        for label in ex.MUTANTS
    }
    ex.check_reasons(good)
    for label, name in ex.REASONS:
        other = {
            **good,
            label: [
                Outcome(o.name, "FAIL", "error" if o.name == name else o.detail)
                for o in good[label]
            ],
        }
        with pytest.raises(ControlMismatch):
            ex.check_reasons(other)


def test_the_bare_albums_files_sort_differently_as_text() -> None:
    """Or the order mutant could not fail."""
    assert sorted(ex.BARE_FILES) != ex.BARE_FILES


def test_the_fixture_tags_change_only_what_they_name(tmp_path: Path) -> None:
    path = tmp_path / "01.mp3"
    path.write_bytes(b"\xff\xfb" * 64)
    tags = id3.ID3()
    tags.add(id3.TIT2(encoding=3, text="Song"))
    tags.add(id3.TPE1(encoding=3, text="Harness"))
    tags.add(id3.TPE2(encoding=3, text="Harness"))
    tags.add(id3.TRCK(encoding=3, text="1/4"))
    tags.add(id3.TPOS(encoding=3, text="1/1"))
    tags.save(str(path))

    set_mp3_artist(path, "Guest")
    set_mp3_numbers(path, track="2/4", disc="1/2")
    numbered = id3.ID3(str(path))
    set_mp3_numbers(path, track=None, disc=None)
    bare = id3.ID3(str(path))

    assert {k: str(v) for k, v in numbered.items()} == {
        "TIT2": "Song",
        "TPE1": "Guest",
        "TPE2": "Harness",
        "TRCK": "2/4",
        "TPOS": "1/2",
    }
    assert set(bare) == {"TIT2", "TPE1", "TPE2"}
