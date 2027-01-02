"""The batch tag edit's value rules, without a server or a file (KAMP-848)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from kamp_core import tag_edit as te
from kamp_core.album_tags import TrackTags
from kamp_core.tag_provenance import DETAIL_FIELDS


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


UUID = "0CD62394-3b0a-4f0e-8a3c-1d1c6f0e2b11"
OTHER = "11111111-1111-4111-8111-111111111111"


@pytest.mark.parametrize("name", ["track_total", "disc_total"])
@pytest.mark.parametrize("value", [0, -1, 65536, True, "12", None])
def test_a_total_is_a_number_like_any_other(name: str, value: Any) -> None:
    assert _problem(name, value).field == name


def test_an_original_date_may_be_partial_or_empty() -> None:
    for value in ("1969", "1969-09", "1969-09-26", ""):
        assert te.check_fields({"original_date": value}) == (
            {"original_date": value},
            None,
        )
    assert _problem("original_date", "1969-13").field == "original_date"


@pytest.mark.parametrize("value", [1, 0, "true", None, []])
def test_the_compilation_flag_is_a_real_boolean(value: Any) -> None:
    assert _problem("compilation", value).field == "compilation"
    assert te.check_fields({"compilation": False}) == ({"compilation": False}, None)


@pytest.mark.parametrize(
    "name", ["mb_release_id", "mb_recording_id", "mb_release_group_id"]
)
def test_an_mbid_is_one_uuid_or_blank(name: str) -> None:
    # The case is the user's: a file compared with another keeps what it says.
    assert te.check_fields({name: f" {UUID} "}) == ({name: UUID}, None)
    assert te.check_fields({name: ""}) == ({name: ""}, None)
    for bad in ("nope", UUID[:-1], f"{{{UUID}}}", UUID.replace("-", ""), 5, None):
        assert _problem(name, bad).field == name
    assert _problem(name, f"{UUID}; {OTHER}").field == name


def test_artist_ids_are_uuids_in_a_list() -> None:
    assert te.check_fields({"mb_artist_ids": f"{UUID} ;{OTHER};"}) == (
        {"mb_artist_ids": f"{UUID}; {OTHER}"},
        None,
    )
    assert te.check_fields({"mb_artist_ids": " "}) == ({"mb_artist_ids": ""}, None)
    assert _problem("mb_artist_ids", f"{UUID}; nope").field == "mb_artist_ids"


def test_free_text_is_taken_in_the_form_it_reads_back() -> None:
    """Otherwise the read-back after the write would call a good write lost."""
    fields, problem = te.check_fields(
        {"composer": " A;  B; ", "isrc": "not an isrc", "sort_title": " X;  Y "}
    )
    assert problem is None
    assert fields == {"composer": "A; B", "isrc": "not an isrc", "sort_title": "X;  Y"}
    assert _problem("composer", "a\0b").field == "composer"


def test_every_detail_field_can_be_edited() -> None:
    assert set(DETAIL_FIELDS) <= set(te.BATCH_FIELDS)
    assert {"mb_release_id", "mb_recording_id"} <= set(te.BATCH_FIELDS)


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

    numbered = TrackTags(rel_path="x", track_number=5, disc_number=2, track_total=12)

    @pytest.mark.parametrize("name,total", [("track_total", 4), ("disc_total", 1)])
    def test_a_total_below_the_files_number_is_refused(
        self, name: str, total: int
    ) -> None:
        problem = te.check_totals({name: total}, self.numbered)
        assert problem is not None
        assert (problem.reason, problem.field) == (te.NUMBER_EXCEEDS_TOTAL, name)
        assert te.check_totals({name: total + 1}, self.numbered) is None

    def test_a_pair_is_judged_as_it_will_be(self) -> None:
        up = {"track_number": 13, "track_total": 13}
        assert te.check_totals(up, self.numbered) is None
        down = {"track_number": 3, "track_total": 3}
        assert te.check_totals(down, self.numbered) is None
        problem = te.check_totals({"track_number": 4, "track_total": 3}, self.numbered)
        assert problem is not None and problem.reason == te.NUMBER_EXCEEDS_TOTAL

    @pytest.mark.parametrize("name", ["track_total", "disc_total"])
    def test_a_total_needs_a_number(self, name: str) -> None:
        problem = te.check_totals({name: 3}, TrackTags(rel_path="x"))
        assert problem is not None
        assert (problem.reason, problem.field) == (te.TOTAL_NEEDS_NUMBER, name)
        number = name.replace("total", "number")
        both = {name: 3, number: 1}
        assert te.check_totals(both, TrackTags(rel_path="x")) is None

    def test_what_is_queued_for_the_file_counts_as_in_it(self) -> None:
        """A playing track's file has not seen its last edit yet."""
        queued = {"track_total": 20}
        assert te.check_totals({"track_number": 15}, self.numbered, queued) is None
        problem = te.check_totals({"track_number": 21}, self.numbered, queued)
        assert problem is not None and "20" in problem.message
        problem = te.check_totals(
            {"track_total": 8}, self.numbered, {"track_number": 9}
        )
        assert problem is not None and problem.field == "track_total"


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
