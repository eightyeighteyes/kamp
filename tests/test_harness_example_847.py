"""KAMP-847: the review actions Electron example's control expectations.

Written before any run, and --controls fails if a tree disagrees. These tests
pin them, and the facts they rest on, so an edit can't quietly weaken the
control. The end-to-end run itself needs 47483 free.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kamp_core import curation_proposal as cp
from scripts.harness.controls import ControlMismatch, Outcome
from scripts.harness.examples import kamp847_files as files
from scripts.harness.examples import kamp847_review_actions as ex
from scripts.harness.isolation import REPO_ROOT


def test_check_names_are_the_drivers_unique_checks() -> None:
    assert len(ex.CHECK_NAMES) == len(set(ex.CHECK_NAMES)) == 21
    source = ex.DRIVER.read_text(encoding="utf-8")
    for name in ex.CHECK_NAMES:
        # Exactly once as a string literal: a renamed check fails here, not
        # as a confusing "stopped early" in CI.
        assert source.count(f"'{name}'") + source.count(f'"{name}"') == 1, name


def test_expected_failures_are_pinned() -> None:
    assert ex.EXPECTED_FAILURES == {
        "branch": set(),
        "mutant-partial-is-done": {ex.PARTIAL},
        "mutant-409-is-done": {ex.STALE},
        "mutant-undo-not-listed": {ex.UNDO, ex.BATCH_UNDO},
        "mutant-no-write-undo": {ex.NO_WRITE},
        "mutant-held-enter": {ex.HELD_LIST, ex.HELD_BUTTON},
        "mutant-dialog-leak": {ex.DIALOG_KEYS},
        "mutant-batch-ignores-pick": {ex.BATCH},
    }
    assert set(ex.MUTANTS) == set(ex.EXPECTED_FAILURES) - {"branch"}


@pytest.mark.parametrize("label", sorted(ex.MUTANTS))
def test_each_mutant_edit_matches_exactly_once(label: str) -> None:
    path, old, new = ex.MUTANTS[label]
    text = (REPO_ROOT / path).read_text(encoding="utf-8")
    assert text.count(old) == 1
    assert old != new


def test_every_release_is_stored_so_no_pick_asks_musicbrainz() -> None:
    for spec in ex.review_specs():
        found = cp.stored_candidates({"evidence": spec["evidence"]})
        assert found and all(values is not None for _, values in found), spec["album"]


def test_every_mutant_must_fail_for_its_own_reason() -> None:
    assert {label for label, _ in ex.REASONS} == set(ex.MUTANTS)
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


def test_the_file_child_reads_what_another_tagger_wrote(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from mutagen import id3

    path = tmp_path / "01.mp3"
    path.write_bytes(b"\xff\xfb" * 64)
    tags = id3.ID3()
    tags.add(id3.TIT2(encoding=3, text="Before"))
    tags.save(str(path))

    files.main(["tags", str(tmp_path)])
    [before] = json.loads(capsys.readouterr().out)
    files.main(["title", str(path), "After"])
    files.main(["tags", str(tmp_path)])
    [after] = json.loads(capsys.readouterr().out)

    assert (before["tags"]["title"], after["tags"]["title"]) == ("Before", "After")
    assert before["sha"] != after["sha"]
