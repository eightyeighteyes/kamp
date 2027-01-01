"""The batch tag edit's value rules, without a server or a file (KAMP-848)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from kamp_core import tag_edit as te
from kamp_core.album_tags import TrackTags


def _problem(name: str, value: Any) -> te.Problem:
    fields, problem = te.check_fields({name: value})
    assert problem is not None, fields
    assert fields == {}
    return problem


@pytest.mark.parametrize("name", ["track_number", "disc_number"])
@pytest.mark.parametrize("value", [0, -1, 65536, True, 3.0, "3", None, [3]])
def test_a_number_is_a_real_integer_in_range(name: str, value: Any) -> None:
    problem = _problem(name, value)
    assert (problem.reason, problem.field) == (te.INVALID_VALUE, name)


@pytest.mark.parametrize("value", [1, 65535])
def test_the_number_limits_are_inclusive(value: int) -> None:
    assert te.check_fields({"track_number": value}) == ({"track_number": value}, None)


@pytest.mark.parametrize("value", ["2024", "2024-02", "2024-02-29", ""])
def test_a_date_may_be_partial_or_empty(value: str) -> None:
    assert te.check_fields({"release_date": value}) == ({"release_date": value}, None)


@pytest.mark.parametrize(
    "value",
    [
        "2023-02-29",
        "2024-13",
        "0000",
        "24",
        "2024-1-1",
        "2024/01/01",
        "May 2024",
        "٢٠٢٤",
        2024,
        None,
    ],
)
def test_a_date_off_the_calendar_is_refused(value: Any) -> None:
    assert _problem("release_date", value).reason == te.INVALID_VALUE


@pytest.mark.parametrize("name", ["title", "album", "album_artist"])
@pytest.mark.parametrize("value", ["", "   ", None, 5, "a\0b"])
def test_a_name_that_builds_a_path_is_never_empty(name: str, value: Any) -> None:
    assert _problem(name, value).field == name


@pytest.mark.parametrize("name", ["artist", "label"])
def test_other_text_may_be_cleared(name: str) -> None:
    assert te.check_fields({name: " "}) == ({name: ""}, None)


def test_genres_are_trimmed_and_deduplicated() -> None:
    fields, problem = te.check_fields({"genres": [" Dub ", "dub", "", "Jazz"]})
    assert problem is None
    assert fields == {"genres": ["Dub", "Jazz"]}


@pytest.mark.parametrize("value", ["Jazz", None, [1], ["a\0b"]])
def test_genres_are_a_list_of_text(value: Any) -> None:
    assert _problem("genres", value).reason == te.INVALID_VALUE


def test_an_unknown_field_is_named() -> None:
    fields, problem = te.check_fields({"title": "T", "bpm": 120})
    assert fields == {}
    assert problem is not None
    assert (problem.reason, problem.field) == (te.UNKNOWN_FIELD, "bpm")


def test_no_fields_is_a_problem() -> None:
    _, problem = te.check_fields({})
    assert problem is not None and problem.reason == te.INVALID_VALUE


def test_every_batch_field_has_a_file_writer() -> None:
    from kamp_core.library import FILE_FIELDS

    assert set(te.BATCH_FIELDS) <= set(FILE_FIELDS)


class TestTotals:
    tags = TrackTags(rel_path="x", track_total=12, disc_total=2)

    @pytest.mark.parametrize("name,number", [("track_number", 13), ("disc_number", 3)])
    def test_a_number_past_its_total_is_refused(self, name: str, number: int) -> None:
        problem = te.check_totals({name: number}, self.tags)
        assert problem is not None
        assert (problem.reason, problem.field) == (te.NUMBER_EXCEEDS_TOTAL, name)

    def test_the_last_number_fits(self) -> None:
        fields = {"track_number": 12, "disc_number": 2}
        assert te.check_totals(fields, self.tags) is None

    def test_a_file_with_no_total_takes_any_number(self) -> None:
        fields = {"track_number": 99, "disc_number": 9}
        assert te.check_totals(fields, TrackTags(rel_path="x")) is None


class TestFileVersion:
    def test_it_moves_with_the_mtime_and_with_the_size(self, tmp_path: Path) -> None:
        f = tmp_path / "x"
        f.write_bytes(b"abc")
        # Whole seconds: NTFS keeps mtimes in 100 ns ticks, so closer times collapse.
        os.utime(f, ns=(1_000_000_000, 1_000_000_000))
        first = te.file_version(f)
        os.utime(f, ns=(2_000_000_000, 2_000_000_000))
        touched = te.file_version(f)
        f.write_bytes(b"abcd")
        os.utime(f, ns=(2_000_000_000, 2_000_000_000))
        assert len({first, touched, te.file_version(f)}) == 3

    def test_a_missing_file_has_none(self, tmp_path: Path) -> None:
        assert te.file_version(tmp_path / "gone") is None
