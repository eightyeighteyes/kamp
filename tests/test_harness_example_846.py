"""KAMP-846: the Needs Review Electron example's control expectations.

The expectations were written before any run, and --controls fails if a tree
disagrees. These tests pin them, and the facts they rest on (what each
synthetic review proposes, that a mutant still matches), so an edit can't
quietly weaken the control. The end-to-end run itself needs 47483 free.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mutagen import id3

from kamp_core import curation_proposal as cp
from kamp_core.library import _read_tags
from scripts.harness.controls import ControlMismatch, Outcome
from scripts.harness.examples import kamp846_needs_review as ex
from scripts.harness.isolation import REPO_ROOT
from scripts.harness.media import set_mp3_mbids


def test_check_names_are_the_drivers_unique_checks() -> None:
    assert len(ex.CHECK_NAMES) == len(set(ex.CHECK_NAMES)) == 23
    source = ex.DRIVER.read_text(encoding="utf-8")
    for name in ex.CHECK_NAMES:
        # Exactly once as a string literal: a renamed check fails here, not
        # as a confusing "stopped early" in CI.
        assert source.count(f"'{name}'") + source.count(f'"{name}"') == 1, name


def test_expected_failures_are_pinned() -> None:
    assert ex.EXPECTED_FAILURES == {
        "branch": set(),
        "empty-store": {
            ex.BADGE,
            ex.NO_BLOCK,
            ex.FOCUS,
            ex.ROWS,
            ex.DIFFERS,
            ex.MOVE,
            ex.DETAIL,
            ex.MATCHING,
            ex.SWITCH,
            ex.PICK_STAYS,
            ex.APPLIED,
            ex.OFFLINE,
            ex.RETRY,
            ex.DISMISSED,
            ex.RECLICK,
            ex.DRAWER,
            ex.KEYS_PASS,
            ex.REMOVE,
        },
        "mutant-norefresh": {ex.PICK_STAYS, ex.REMOVE, ex.EMPTY},
        "mutant-stop": {ex.KEYS_PASS},
    }
    assert set(ex.MUTANTS) == {
        k for k in ex.EXPECTED_FAILURES if k.startswith("mutant-")
    }


@pytest.mark.parametrize("label", sorted(ex.MUTANTS))
def test_each_mutant_edit_matches_exactly_once(label: str) -> None:
    path, old, new = ex.MUTANTS[label]
    text = (REPO_ROOT / path).read_text(encoding="utf-8")
    assert text.count(old) == 1
    assert old != new


def test_the_view_never_stops_a_key() -> None:
    """The fact mutant-stop rests on: the branch has no stop to begin with."""
    path = REPO_ROOT / ex.MUTANTS["mutant-stop"][0]
    assert "e.stopPropagation()" not in path.read_text(encoding="utf-8")


def test_only_the_twins_runner_up_has_no_stored_release() -> None:
    """The one pick that would ask MusicBrainz; the driver answers it."""
    unstored = {
        spec["album"]: [
            c.mbid
            for c, values in cp.stored_candidates({"evidence": spec["evidence"]})
            if values is None
        ]
        for spec in ex.review_specs()
    }
    assert {album for album, mbids in unstored.items() if mbids} == {"Twins"}
    assert len(unstored["Twins"]) == 1


def test_a_synthetic_file_reads_back_its_musicbrainz_ids(tmp_path: Path) -> None:
    """ "Years" proposes nothing only if the scanner reads the IDs it carries."""
    path = tmp_path / "01.mp3"
    path.write_bytes(b"\xff\xfb" * 64)
    tags = id3.ID3()
    tags.add(id3.TIT2(encoding=3, text="Years 1"))
    tags.save(str(path))

    set_mp3_mbids(path, release="rel", recording="rec")

    track = _read_tags(path)
    assert track is not None
    assert (track.mb_release_id, track.mb_recording_id) == ("rel", "rec")
    assert track.title == "Years 1"


def test_a_mutant_failing_another_way_is_a_mismatch() -> None:
    def outcomes(keys: str, removed: str) -> dict[str, list[Outcome]]:
        return {
            "mutant-stop": [Outcome(ex.KEYS_PASS, "FAIL", keys)],
            "mutant-norefresh": [Outcome(ex.REMOVE, "FAIL", removed)],
        }

    keys, removed = 'missing=["j"] undelivered=[]', '{"badge":"5","gone":false}'
    ex.check_reasons(outcomes(keys, removed))
    with pytest.raises(ControlMismatch):
        ex.check_reasons(outcomes("missing=[] undelivered=[]", removed))
    with pytest.raises(ControlMismatch):
        ex.check_reasons(outcomes("error: nothing to click", removed))
    with pytest.raises(ControlMismatch):
        ex.check_reasons(outcomes(keys, "error: nothing to click"))
