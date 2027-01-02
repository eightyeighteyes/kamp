"""Tag provenance vocabulary and the MusicBrainz overwrite rule (KAMP-840)."""

from __future__ import annotations

import pytest

from kamp_core.album_normalizer import PATCH_FIELDS
from kamp_core.tag_provenance import (
    CORE_TAG_FIELDS,
    DETAIL_FIELDS,
    RECHECK_FIELDS,
    TAG_FIELDS,
    TAG_SOURCES,
    changed_fields,
    display_edits,
    from_display_field,
    from_patch_field,
    genre_key,
    mb_may_overwrite,
    parse_source,
    recheck_plan_fields,
    recheck_written,
    scanned_source,
    user_edits,
)


class TestRecheckWritten:
    def test_maps_the_written_patch_fields(self) -> None:
        result = {
            "status": "applied",
            "written": [
                {"path": "01.mp3", "fields": ["date", "track_total"]},
                {"path": "02.mp3", "fields": ["album"]},
            ],
        }
        assert recheck_written(result) == {
            ("01.mp3", "release_date"),
            ("01.mp3", "track_total"),
            ("02.mp3", "album"),
        }

    def test_a_unit_that_was_not_applied_wrote_nothing(self) -> None:
        stale = {"status": "stale", "written": [{"path": "a", "fields": ["album"]}]}
        assert recheck_written(stale) == set()
        assert recheck_written({}) == set()


class TestUserEdits:
    def test_records_user_for_changed_fields_only(self) -> None:
        assert user_edits(7, {"title": "A", "artist": "B"}, {"title": "C"}) == {
            7: {"title": "user"}
        }

    def test_a_no_op_save_records_nothing(self) -> None:
        assert user_edits(7, {"title": "A"}, {"title": "A"}) == {}


class TestDisplayEdits:
    def test_setting_an_override_is_user(self) -> None:
        assert display_edits(1, {"display_title": None}, {"display_title": "X"}) == {
            1: {"title": "user"}
        }

    def test_clearing_an_override_is_import(self) -> None:
        assert display_edits(1, {"display_album": "X"}, {"display_album": ""}) == {
            1: {"album": "import"}
        }

    def test_an_unchanged_override_records_nothing(self) -> None:
        before = {"display_album": "X", "display_album_artist": None}
        after = {"display_album": "X", "display_album_artist": ""}
        assert display_edits(1, before, after) == {}


class TestGenreKey:
    def test_case_order_and_spacing_do_not_count(self) -> None:
        assert genre_key("Rock; jazz") == genre_key(" Jazz ;rock")
        assert genre_key("Rock") != genre_key("Rock; Jazz")
        assert genre_key("") == ()


class TestMbMayOverwrite:
    def test_only_a_user_value_is_protected(self) -> None:
        assert mb_may_overwrite("user") is False

    @pytest.mark.parametrize("source", ["import", "heuristic", "mb"])
    def test_every_other_source_may_be_overwritten(self, source: str) -> None:
        # Decision 3: a confident match may correct an earlier wrong match.
        assert mb_may_overwrite(source) is True  # type: ignore[arg-type]

    def test_no_record_reads_as_import(self) -> None:
        # A track an older build added has no rows: missing means import.
        assert mb_may_overwrite(None) is True


class TestParseSource:
    @pytest.mark.parametrize("raw", list(TAG_SOURCES))
    def test_known_sources_round_trip(self, raw: str) -> None:
        assert parse_source(raw) == raw

    def test_missing_row_is_import(self) -> None:
        assert parse_source(None) == "import"

    def test_an_unknown_source_is_protected(self) -> None:
        # A newer build may add a source this one has never heard of. Reading it
        # as import would let MusicBrainz overwrite it; reading it as user
        # cannot lose anything.
        assert parse_source("locked_by_future_build") == "user"
        assert mb_may_overwrite(parse_source("locked_by_future_build")) is False


class TestFieldMapping:
    def test_tag_fields_cover_the_ticket_set(self) -> None:
        assert TAG_FIELDS == CORE_TAG_FIELDS + DETAIL_FIELDS
        assert set(CORE_TAG_FIELDS) == {
            "title",
            "artist",
            "album_artist",
            "album",
            "genre",
            "label",
            "release_date",
            "mb_release_id",
            "mb_recording_id",
            "track_number",
            "disc_number",
        }

    @pytest.mark.parametrize(
        ("patch", "field"),
        [
            ("album", "album"),
            ("album_artist", "album_artist"),
            ("date", "release_date"),
            ("track_number", "track_number"),
            ("disc_number", "disc_number"),
            ("track_total", "track_total"),
            ("disc_total", "disc_total"),
            ("compilation", "compilation"),
            ("not_a_field", None),
        ],
    )
    def test_patch_fields_map_onto_tag_fields(
        self, patch: str, field: str | None
    ) -> None:
        assert from_patch_field(patch) == field

    def test_recheck_fields_are_every_mappable_patch_field(self) -> None:
        # Re-check marks these fields pending before it writes; a new patch
        # field in the normaliser must show up here or it would go unmarked.
        expected = {from_patch_field(p) for p in PATCH_FIELDS} - {None}
        assert set(RECHECK_FIELDS) == expected

    @pytest.mark.parametrize(
        ("display", "field"),
        [
            ("display_title", "title"),
            ("display_artist", "artist"),
            ("display_album", "album"),
            ("display_album_artist", "album_artist"),
        ],
    )
    def test_display_overrides_map_onto_the_field_they_override(
        self, display: str, field: str
    ) -> None:
        assert from_display_field(display) == field

    def test_an_unknown_display_column_raises(self) -> None:
        with pytest.raises(KeyError):
            from_display_field("display_genre")


class TestChangedFields:
    def test_only_keys_whose_value_differs(self) -> None:
        before = {"title": "A", "album": "X", "track_number": 3}
        after = {"title": "B", "album": "X", "track_number": 3}
        assert changed_fields(before, after) == {"title"}

    def test_a_key_absent_from_after_is_not_an_edit(self) -> None:
        assert changed_fields({"title": "A", "album": "X"}, {"title": "A"}) == set()

    def test_a_key_new_in_after_is_a_change(self) -> None:
        assert changed_fields({}, {"label": "L"}) == {"label"}


class TestScannedSource:
    """The source the scanner records for a field whose value changed."""

    def test_a_pending_write_by_kamp_wins_even_over_user(self) -> None:
        # Amendment 2: Re-check and the pipeline are explicit writes, so the
        # record must say what is on disk.
        assert scanned_source("user", "heuristic") == "heuristic"
        assert scanned_source("import", "mb") == "mb"

    def test_an_outside_change_keeps_user(self) -> None:
        # Decision 1: never lose protection to another tool (Picard).
        assert scanned_source("user", None) is None

    @pytest.mark.parametrize("current", ["import", "heuristic", "mb", None])
    def test_an_outside_change_otherwise_becomes_import(
        self, current: str | None
    ) -> None:
        assert scanned_source(current, None) == "import"  # type: ignore[arg-type]

    def test_an_unknown_current_source_is_kept_like_user(self) -> None:
        assert scanned_source(parse_source("future"), None) is None


class TestRecheckPlanFields:
    def test_reads_rel_and_field_from_a_plan_json(self) -> None:
        data = {
            "root": "/lib/A",
            "files": [
                {
                    "path": "01.mp3",
                    "changes": [
                        {"field": "album", "old": "a", "new": "A"},
                        {"field": "track_total", "old": None, "new": 9},
                        {"field": "date", "old": "", "new": "2001"},
                    ],
                },
                {"path": "02.mp3", "changes": []},
            ],
        }
        assert recheck_plan_fields(data) == [
            ("01.mp3", "album"),
            ("01.mp3", "track_total"),
            ("01.mp3", "release_date"),
        ]
