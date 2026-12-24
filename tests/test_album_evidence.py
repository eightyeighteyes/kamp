"""KAMP-839: the per-album evidence model (fix, fix-and-flag, or hold).

Pure: hand-built TrackTags and real ``rank_releases`` output over release
dicts rendered by the harness stand-in and parsed by musicbrainzngs, the
shape the product's own lookups see. No mocks, no network.
"""

from __future__ import annotations

from kamp_core import album_evidence as ae
from kamp_core.album_normalizer import PATCH_FIELDS
from kamp_core.album_tags import COMPARED_FIELDS
from kamp_core.recheck import REASONS as RECHECK_REASONS
from kamp_core.tag_provenance import TAG_FIELDS, from_patch_field

# ------------------------------------------------------------ vocabulary


def test_the_seven_reasons_are_the_tickets_words_in_its_order() -> None:
    assert [ae.REASON_TEXT[r] for r in ae.REASONS] == [
        "No track numbers",
        "Tracks disagree on year",
        "Low-confidence match",
        "No match found",
        "Several close matches",
        "Missing artist or album title",
        "Incomplete tracklist",
    ]
    # Stable codes (what KAMP-841 stores), not the words.
    assert all(r.value == r.value.lower() and " " not in r.value for r in ae.Reason)


def test_internal_codes_sort_after_the_seven_and_have_words() -> None:
    assert ae.REASON_ORDER[: len(ae.REASONS)] == ae.REASONS
    assert set(ae.REASON_ORDER) == set(ae.Reason)
    assert set(ae.INTERNAL_REASONS) == set(ae.Reason) - set(ae.REASONS)
    assert ae.INTERNAL_REASONS  # unreadable files, an unranked match, a user edit
    assert set(ae.REASON_TEXT) == set(ae.Reason)
    assert all(ae.REASON_TEXT[r] for r in ae.Reason)


def test_codes_shared_with_recheck_keep_recheck_s_words() -> None:
    # Drift guard: the same code must not read two ways in two features.
    shared = {r for r in ae.Reason if r.value in RECHECK_REASONS}
    assert {r.value for r in shared} >= {
        "no_track_numbers",
        "year_conflict",
        "missing_artist_or_album",
        "unknown_tracks_present",
    }
    for r in shared:
        assert ae.REASON_TEXT[r] == RECHECK_REASONS[r.value], r


def test_never_touched_is_apart_from_both_writers() -> None:
    assert not ae.NEVER_TOUCHED & ae.LOCAL_REPAIRABLE
    assert not ae.NEVER_TOUCHED & ae.MB_OVERWRITE
    assert ae.LOCAL_REPAIRABLE == frozenset(PATCH_FIELDS)
    # The two writers overlap: a field the normaliser repairs is still one a
    # confident match overwrites (review F1).
    assert ae.LOCAL_REPAIRABLE <= ae.MB_OVERWRITE


def test_every_known_field_has_a_class() -> None:
    classified = ae.LOCAL_REPAIRABLE | ae.MB_OVERWRITE | ae.NEVER_TOUCHED
    assert set(COMPARED_FIELDS) <= classified
    assert set(PATCH_FIELDS) <= classified
    for name in TAG_FIELDS:
        assert ae.EVIDENCE_FIELD[name] in classified, name
    assert "genre" in ae.NEVER_TOUCHED and "label" in ae.MB_OVERWRITE
    for name, classes in ae.FIELD_CLASSES.items():
        assert classes, name
        assert ("never" in classes) == (classes == frozenset({"never"})), name


def test_provenance_names_map_both_ways() -> None:
    # 840 stores release_date and mb_*_id; the classes say date and *_mbid.
    assert set(ae.EVIDENCE_FIELD) == set(TAG_FIELDS)
    assert {v: k for k, v in ae.EVIDENCE_FIELD.items()} == ae.PROVENANCE_FIELD
    assert ae.PROVENANCE_FIELD["date"] == "release_date"
    assert ae.PROVENANCE_FIELD["release_mbid"] == "mb_release_id"
    # A normaliser patch field records provenance under the same name 840 does.
    for name in PATCH_FIELDS:
        assert ae.PROVENANCE_FIELD.get(name) == from_patch_field(name), name


def test_fields_without_provenance_can_never_be_protected() -> None:
    assert ae.UNPROTECTABLE == frozenset(
        {
            "track_total",
            "disc_total",
            "compilation",
            "original_date",
            "release_group_mbid",
        }
    )
    assert not ae.UNPROTECTABLE & set(ae.PROVENANCE_FIELD)
