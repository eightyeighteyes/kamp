"""The review store's pure vocabulary (KAMP-841): codes, hashes, the codec."""

from __future__ import annotations

import enum
import subprocess
import sys
from dataclasses import dataclass
from typing import Any

import pytest

from kamp_core import curation_review as cr
from kamp_core.tag_provenance import CORE_TAG_FIELDS, DETAIL_FIELDS


def _values(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "title": "Song",
        "artist": "Artist",
        "album_artist": "Artist",
        "album": "Album",
        "genre": "Rock",
        "label": "Label",
        "release_date": "2001",
        "mb_release_id": "",
        "mb_recording_id": "",
        "track_number": 1,
        "disc_number": 1,
    }
    base.update(kw)
    return base


class TestHash:
    def test_the_hash_ignores_input_order(self) -> None:
        values = _values()
        reordered = dict(reversed(list(values.items())))
        assert cr.track_state_hash(values) == cr.track_state_hash(reordered)

    @pytest.mark.parametrize("field", cr.REVIEW_HASH_FIELDS)
    def test_every_hash_field_changes_the_track_and_album_hash(
        self, field: str
    ) -> None:
        before = _values()
        after = _values(**{field: 7 if isinstance(before[field], int) else "x"})
        assert cr.track_state_hash(before) != cr.track_state_hash(after)
        assert cr.album_state_hash(
            {1: cr.track_state_hash(before)}
        ) != cr.album_state_hash({1: cr.track_state_hash(after)})

    def test_genre_is_not_part_of_the_state(self) -> None:
        # Genre is never touched by a fix and is written without provenance,
        # so a genre edit must not make a review stale.
        assert "genre" not in cr.REVIEW_HASH_FIELDS
        assert cr.track_state_hash(_values()) == cr.track_state_hash(
            _values(genre="Jazz")
        )

    def test_hash_fields_are_the_core_fields_minus_genre(self) -> None:
        assert set(cr.REVIEW_HASH_FIELDS) == set(CORE_TAG_FIELDS) - {"genre"}

    def test_a_stored_hash_still_matches(self) -> None:
        """Computed by the build before KAMP-850. Libraries hold hashes like
        it, and a different answer would mark every open review stale."""
        stored = "7b3bbef474cc4a40d7dbe08fe23bc0529adbd0b098d7b560f9577a496cbdd4ac"
        assert cr.track_state_hash(_values()) == stored
        details = {name: "x" for name in DETAIL_FIELDS}
        assert cr.track_state_hash(_values(**details)) == stored

    def test_a_number_and_its_text_hash_differently(self) -> None:
        # "1" and 1 are different DB values: the hash keeps the type.
        assert cr.track_state_hash(_values(track_number=1)) != cr.track_state_hash(
            _values(track_number="1")
        )

    def test_the_album_hash_ignores_track_order(self) -> None:
        assert cr.album_state_hash({1: "a", 2: "b"}) == cr.album_state_hash(
            {2: "b", 1: "a"}
        )
        assert cr.album_state_hash({1: "a", 2: "b"}) != cr.album_state_hash(
            {1: "b", 2: "a"}
        )


class _Plain(enum.Enum):
    ONE = "one"


class _Str(enum.StrEnum):
    TWO = "two"


@dataclass(frozen=True)
class _Inner:
    tags: frozenset[str]
    pair: tuple[int, int]


@dataclass(frozen=True)
class _Outer:
    inner: _Inner
    reasons: tuple[_Str, ...]
    kind: _Plain


class TestJsonable:
    def test_nested_dataclasses_sets_tuples_and_enums(self) -> None:
        value = _Outer(
            inner=_Inner(tags=frozenset({"b", "a"}), pair=(1, 2)),
            reasons=(_Str.TWO,),
            kind=_Plain.ONE,
        )
        assert cr.to_jsonable(value) == {
            "inner": {"tags": ["a", "b"], "pair": [1, 2]},
            "reasons": ["two"],
            "kind": "one",
        }

    def test_mappings_and_scalars_pass_through(self) -> None:
        assert cr.to_jsonable({"a": [1, None, True, 1.5]}) == {
            "a": [1, None, True, 1.5]
        }

    def test_an_object_it_does_not_know_raises(self) -> None:
        with pytest.raises(TypeError):
            cr.to_jsonable({"a": object()})

    def test_a_non_text_key_raises(self) -> None:
        with pytest.raises(TypeError):
            cr.to_jsonable({(1, 2): "x"})


class TestStatus:
    @pytest.mark.parametrize("raw", cr.STATUSES)
    def test_known_statuses_read_as_themselves(self, raw: str) -> None:
        assert cr.parse_status(raw) == raw

    @pytest.mark.parametrize("raw", ["archived", "", None, "OPEN"])
    def test_an_unknown_status_reads_as_stale(self, raw: str | None) -> None:
        # A newer build's status must never read as open: that would let a
        # proposal through that this build cannot reason about.
        assert cr.parse_status(raw) == cr.STALE

    def test_active_statuses(self) -> None:
        assert set(cr.ACTIVE_STATUSES) == {cr.OPEN, cr.DISMISSED, cr.STALE}


class TestCodes:
    def test_every_refusal_code_has_words(self) -> None:
        assert set(cr.REFUSAL_TEXT) == set(cr.REFUSALS)
        assert all(cr.REFUSAL_TEXT[c].strip() for c in cr.REFUSALS)

    def test_every_undo_failure_has_words(self) -> None:
        assert set(cr.UNDO_FAILURE_TEXT) == set(cr.UNDO_FAILURES)
        assert all(cr.UNDO_FAILURE_TEXT[c].strip() for c in cr.UNDO_FAILURES)

    def test_refuse_carries_the_code_and_its_words(self) -> None:
        check = cr.refuse(cr.FILES_CHANGED)
        assert not check.ok
        assert check.code == "files_changed"
        assert check.message == cr.REFUSAL_TEXT["files_changed"]

    def test_ok_has_no_code(self) -> None:
        assert cr.PROPOSAL_OK.ok and cr.PROPOSAL_OK.code is None

    def test_undoable_fields_are_the_hash_fields(self) -> None:
        assert set(cr.UNDOABLE_FIELDS) == set(cr.REVIEW_HASH_FIELDS)


class TestClassifyUndo:
    def test_kamps_value_still_there_is_planned(self) -> None:
        assert cr.classify_undo(previous="Old", new="New", current="New") == "planned"

    def test_the_previous_value_back_already_is_already(self) -> None:
        assert cr.classify_undo(previous="Old", new="New", current="Old") == "already"

    def test_anything_else_is_a_conflict(self) -> None:
        # Someone changed it after the fix: never overwrite their value.
        assert (
            cr.classify_undo(previous="Old", new="New", current="Theirs") == "conflict"
        )


class TestUndoOutcome:
    def _result(self, status: str) -> cr.UndoTrackResult:
        return cr.UndoTrackResult(track_id=1, path="", status=status)

    def test_all_restored_or_already_is_complete(self) -> None:
        assert cr.undo_complete(
            [self._result(cr.UNDO_RESTORED), self._result(cr.UNDO_ALREADY)]
        )

    @pytest.mark.parametrize("bad", [cr.UNDO_FAILED, cr.UNDO_CONFLICT])
    def test_any_failure_or_conflict_is_not_complete(self, bad: str) -> None:
        # Property over every mix that is not all-success: never complete.
        import itertools

        statuses = [cr.UNDO_RESTORED, cr.UNDO_ALREADY, cr.UNDO_FAILED, cr.UNDO_CONFLICT]
        for n in range(1, 4):
            for mix in itertools.product(statuses, repeat=n):
                results = [self._result(s) for s in mix]
                ok = all(s in (cr.UNDO_RESTORED, cr.UNDO_ALREADY) for s in mix)
                assert cr.undo_complete(results) is ok
        assert not cr.undo_complete([self._result(bad)])

    def test_nothing_is_not_complete(self) -> None:
        assert not cr.undo_complete([])


def test_the_module_loads_no_sqlite_mutagen_or_musicbrainz() -> None:
    code = (
        "import sys, kamp_core.curation_review;"
        "bad = {'sqlite3', 'mutagen', 'musicbrainzngs'} & set(sys.modules);"
        "print(sorted(bad))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "[]"
