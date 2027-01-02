"""KAMP-850: the detail-tags harness stays able to fail.

The harness starts real daemons (minutes for the controls), so it is a manual
step (scripts/harness/README.md). This pins what keeps it meaningful: each
mutant still matches, each check has a mutant of its own, and the pure checks
fail on what the controls produce.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from kamp_core.tag_provenance import DETAIL_FIELDS
from kamp_core.tag_reader import read_track_tags
from scripts.harness.examples import kamp850_tag_fields as k850
from scripts.harness.isolation import REPO_ROOT


def test_each_mutant_edit_matches_exactly_once() -> None:
    for label, edits in k850.MUTANTS.items():
        for path, old, new in edits:
            text = (REPO_ROOT / path).read_text(encoding="utf-8")
            assert text.count(old) == 1 and old != new, label


def test_every_check_has_a_mutant_that_fails_it() -> None:
    """origin/main fails everything, so on its own it is no control."""
    assert set(k850.EXPECTED_FAILURES) == {"branch", k850.MAIN_TREE, *k850.MUTANTS}
    assert k850.EXPECTED_FAILURES["branch"] == set()
    by_mutant = [k850.EXPECTED_FAILURES[label] for label in k850.MUTANTS]
    assert all(by_mutant) and set().union(*by_mutant) == set(k850.CHECKS)


def test_the_fixtures_cover_every_detail_field_and_every_edit_differs() -> None:
    assert set(k850.DETAILS) == set(DETAIL_FIELDS)
    assert set(k850.EDITS) == set(DETAIL_FIELDS) | {"mb_release_id", "mb_recording_id"}
    assert all(k850.EDITS[n] != value for n, value in k850.DETAILS.items())


@pytest.mark.parametrize("fmt", k850.FORMATS)
def test_plain_tags_round_trip(
    fmt: str, tmp_path: Path, make_audio: Callable[[Path], Path]
) -> None:
    path = make_audio(tmp_path / f"x.{fmt}")
    k850.write_track(path, 3, "T", "A", k850.DETAILS)
    got = k850.read_plain(path)
    assert {n: got[n] for n in k850.DETAILS} == k850.DETAILS
    tags = read_track_tags(path)
    assert (tags.title, tags.track_number, tags.disc_number) == ("T", 3, 1)


def test_refusals_fail_a_wrong_reason_and_a_touched_file() -> None:
    wanted = [("failed", "stale_file", None), ("written", None, None)]
    rows: list[dict[str, Any]] = [
        {"status": s, "reason": r, "field": f} for s, r, f in wanted
    ]
    assert k850.check_refusals(rows, [False, True], wanted).passed
    assert not k850.check_refusals(rows, [True, True], wanted).passed
    assert not k850.check_refusals(rows, [False, False], wanted).passed
    assert not k850.check_refusals(rows[:1], [False, True], wanted).passed
    rows[0]["reason"] = "invalid_value"
    assert not k850.check_refusals(rows, [False, True], wanted).passed


@pytest.mark.parametrize(
    "wrong",
    [
        {"rows": [{**k850.DETAILS, "composer": None}]},
        {"rows": []},
        {"version": 69},
        {"new_backups": 2},
        {"new_backups": 0},
        {"review_status": "stale"},
        {"touched_files": 1},
        {"fills": []},
        {"later_fills": [k850.FILL_LINE]},
    ],
)
def test_the_upgrade_check_fails_each_thing_it_looks_at(wrong: dict[str, Any]) -> None:
    good: dict[str, Any] = {
        "rows": [dict(k850.DETAILS)],
        "wanted_rows": 1,
        "version": 70,
        "new_backups": 1,
        "review_status": "open",
        "touched_files": 0,
        "fills": [f"INFO {k850.FILL_LINE} of 1 of 1 tracks in 0.1s"],
        "later_fills": [],
    }
    assert k850.check_upgrade(**good).passed
    assert not k850.check_upgrade(**{**good, **wrong}).passed
