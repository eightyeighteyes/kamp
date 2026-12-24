"""KAMP-835: the album normaliser, on synthetic in-memory albums (no files).

Every case is a whole album. Repair cases assert the exact patches; refusal
cases assert the undecidable code too, so a normaliser that returns nothing
cannot pass them. Every case is also checked for idempotence (the KAMP-836
loop guard) and determinism.
"""

from __future__ import annotations

import ast
import random
import unicodedata
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import pytest

from kamp_core import album_normalizer as an
from kamp_core.album_normalizer import (
    ALBUM_ARTIST_MAJORITY,
    DOMINANT_MIN_SHARE,
    VARIOUS_ARTISTS,
    AlbumNormalization,
    TagPatch,
    apply_patches,
    assess_album,
    date_refines,
    harness_transform,
    normalize_album,
    title_disc_marker,
)
from kamp_core.album_tags import (
    TrackTags,
    distinct_years,
    missing_track_numbers,
    player_split_groups,
    year_of,
)

# ---------------------------------------------------------------- builders


def track(n: int, **kw: Any) -> TrackTags:
    """Track *n* of a clean album; keyword arguments override fields."""
    stem = kw.pop("stem", f"{n:02d} - Song {n}")
    base: dict[str, Any] = {
        "rel_path": kw.pop("rel", f"{stem}.mp3"),
        "album": "Album",
        "album_artist": "Artist",
        "artist": "Artist",
        "title": f"Song {n}",
        "track_number": n,
        "track_total": None,
        "date": "2001",
        "filename_stem": stem,
    }
    base.update(kw)
    return TrackTags(**base)


def album(count: int = 10, **kw: Any) -> list[TrackTags]:
    """A consistent album of *count* tracks, totals set to *count*."""
    kw.setdefault("track_total", count)
    return [track(i, **kw) for i in range(1, count + 1)]


def edit(tracks: list[TrackTags], idx: int | range | list[int], **kw: Any) -> None:
    """Replace fields on the tracks at *idx* (0-based) in place."""
    indices = [idx] if isinstance(idx, int) else list(idx)
    for i in indices:
        tracks[i] = replace(tracks[i], **kw)


def patched(result: AlbumNormalization, name: str) -> dict[str, Any]:
    """``{rel_path: new}`` for one field."""
    return {p.rel_path: p.new for p in result.patches if p.field == name}


def codes(result: AlbumNormalization) -> set[str]:
    return {u.code for u in result.undecidable}


def coded(result: AlbumNormalization, code: str, name: str | None) -> bool:
    return any(u.code == code and u.field == name for u in result.undecidable)


def assert_fixed_point(tracks: list[TrackTags], result: AlbumNormalization) -> None:
    again = assess_album(apply_patches(tracks, result.patches))
    assert again.patches == (), again.patches


# ---------------------------------------------------------------- consistency


def test_a_consistent_album_needs_no_patch() -> None:
    tracks = album(10)
    result = assess_album(tracks)
    assert result.patches == ()
    assert result.undecidable == ()
    assert result.exempt is None
    stat = result.field_stats["album"]
    assert (stat.dominant, stat.support, stat.known, stat.deviating) == (
        "Album",
        10,
        10,
        0,
    )
    assert result.filename_numbering == "matches"
    assert normalize_album(tracks) == []


def test_case_whitespace_nfd_and_feat_variants_take_the_representative() -> None:
    tracks = album(10, album="Café Song (feat. Guest)")
    edit(tracks, 0, album="café song (feat. guest)")
    edit(tracks, 1, album="Café  Song   (feat. Guest) ")
    edit(tracks, 2, album=unicodedata.normalize("NFD", "Café Song (feat. Guest)"))
    edit(tracks, 3, album="Café Song ft. Guest")
    edit(tracks, 4, album="Café Song [Featuring Guest]")
    result = assess_album(tracks)
    fixed = patched(result, "album")
    assert set(fixed) == {t.rel_path for t in tracks[:5]}
    assert set(fixed.values()) == {"Café Song (feat. Guest)"}
    assert all(p.basis == "consensus" for p in result.patches)
    assert all(p.rule == "album.dominant" for p in result.patches)
    # The old value is what the file carries now.
    assert {p.old for p in result.patches} == {t.album for t in tracks[:5]}
    assert_fixed_point(tracks, result)


def test_a_tie_between_two_albums_is_undecidable() -> None:
    tracks = album(12)
    edit(tracks, range(6), album="Other")
    result = assess_album(tracks)
    assert patched(result, "album") == {}
    assert coded(result, "no_dominant_value", "album")


def test_two_albums_on_the_same_positions_are_never_merged() -> None:
    # 7 X numbered 1..7 and 5 Y numbered 1..5: adopting X would give two
    # tracks position 1.
    tracks = album(7, album="X") + [
        track(i, album="Y", stem=f"y{i:02d} - B side {i}", track_total=7)
        for i in range(1, 6)
    ]
    result = assess_album(tracks)
    assert patched(result, "album") == {}
    assert patched(result, "album_artist") == {}
    assert coded(result, "would_merge_two_albums", "album")


def test_an_unnumbered_minority_album_is_not_merged_silently() -> None:
    tracks = album(7, album="X") + [
        track(0, album="Y", track_number=None, stem=f"B side {i}", track_total=None)
        for i in range(5)
    ]
    result = assess_album(tracks)
    assert patched(result, "album") == {}
    assert coded(result, "would_merge_two_albums", "album")


def test_a_duplicate_inside_the_winning_album_does_not_trip_the_guard() -> None:
    tracks = album(10, album="X")
    tracks.append(track(3, album="X", stem="03 - Song 3 (alt)", track_total=10))
    tracks.append(track(11, album="X (Bonus)", track_total=10))
    result = assess_album(tracks)
    assert patched(result, "album") == {tracks[-1].rel_path: "X"}
    assert not coded(result, "would_merge_two_albums", "album")
    assert "duplicate_track_numbers" in codes(result)


def test_a_blank_album_on_a_minority_is_filled() -> None:
    tracks = album(10)
    edit(tracks, [2, 5, 8], album="")
    result = assess_album(tracks)
    assert patched(result, "album") == {tracks[i].rel_path: "Album" for i in (2, 5, 8)}
    assert_fixed_point(tracks, result)


def test_one_titled_track_never_names_eleven_blank_ones() -> None:
    tracks = album(12)
    edit(tracks, range(1, 12), album="")
    result = assess_album(tracks)
    assert patched(result, "album") == {}
    assert coded(result, "no_dominant_value", "album")


def _marked_discs(
    first: str = "Album (Disc 1)",
    second: str = "Album [CD 2]",
    discs: tuple[int | None, int | None] = (1, 2),
) -> list[TrackTags]:
    disc1 = [
        track(i, album=first, disc_number=discs[0], track_total=14)
        for i in range(1, 15)
    ]
    disc2 = [
        track(
            i,
            album=second,
            disc_number=discs[1],
            track_total=12,
            stem=f"2-{i:02d} Song {i}",
        )
        for i in range(1, 13)
    ]
    return disc1 + disc2


def test_disc_marker_titles_become_one_album() -> None:
    # KAMP-837 (the user's call): "Album (Disc 1)" / "Album [CD 2]" are one
    # album. Before, they were kept apart as no_dominant_value.
    tracks = _marked_discs()
    result = assess_album(tracks)
    assert set(patched(result, "album").values()) == {"Album"}
    assert len(patched(result, "album")) == len(tracks)
    assert {p.rule for p in result.patches if p.field == "album"} == {
        "album.disc_marker"
    }
    assert patched(result, "disc_number") == {}  # the tags already agree
    assert not coded(result, "no_dominant_value", "album")
    assert_fixed_point(tracks, result)


def test_disc_marker_titles_give_untagged_tracks_their_disc_and_total() -> None:
    tracks = _marked_discs(discs=(None, None))
    result = assess_album(tracks)
    view = apply_patches(tracks, result.patches)
    assert {t.album for t in view} == {"Album"}
    assert [t.disc_number for t in view] == [1] * 14 + [2] * 12
    assert {t.disc_total for t in view} == {2}
    assert "disc_assignment_unknown" not in codes(result)
    assert_fixed_point(tracks, result)


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Druqs [CD1]", ("Druqs", 1)),
        ("Foundation Ska (CD2)", ("Foundation Ska", 2)),
        ("Album (Disc 2)", ("Album", 2)),
        ("Album [cd 01]", ("Album", 1)),
        ("Album - Disc 3", ("Album", 3)),
        ("Album, Disc Two", ("Album", 2)),
        ("Album Disc 2", ("Album", 2)),
        ("Bomber (Disk One)", ("Bomber", 1)),
        ("Album \u2013 CD 2", ("Album", 2)),
        # Not a disc marker: the word alone, a range, nothing left, mid-title.
        ("Disc Wars", None),
        ("Floppy Disk Overdrive", None),
        ("Album (CD 1-2)", None),
        ("Album (Disc 1 & 2)", None),
        ("CD 2", None),
        ("(Disc 1)", None),
        ("Disc 2 Live Sessions", None),
        ("Album (Disc 0)", None),
    ],
)
def test_title_disc_marker_forms(title: str, expected: tuple[str, int] | None) -> None:
    assert title_disc_marker(title) == expected


def test_a_title_marker_contradicting_a_disc_tag_refuses_the_rule() -> None:
    tracks = _marked_discs(discs=(1, 3))
    result = assess_album(tracks)
    assert patched(result, "album") == {}
    assert patched(result, "disc_number") == {}
    assert coded(result, "disc_assignment_unknown", "disc_number")
    # The album rule's own guard still keeps the two titles apart.
    assert coded(result, "no_dominant_value", "album")


def test_a_title_that_is_only_a_marker_is_kept() -> None:
    tracks = album(4, album="CD 2")
    assert assess_album(tracks).patches == ()


def test_a_disc_word_without_a_number_is_a_title() -> None:
    tracks = album(4, album="Disc Wars")
    assert assess_album(tracks).patches == ()


def test_a_single_marked_disc_gets_its_disc_and_no_total() -> None:
    tracks = album(10, album="Bomber (Disk One)")
    result = assess_album(tracks)
    assert set(patched(result, "album").values()) == {"Bomber"}
    assert set(patched(result, "disc_number").values()) == {1}
    assert patched(result, "disc_total") == {}
    assert_fixed_point(tracks, result)


def test_a_title_marker_agreeing_with_its_folder_strips_the_title() -> None:
    tracks = [
        replace(t, album=f"Druqs [CD{t.rel_path[6]}]")
        for t in _disc_folders("Disc 01", "Disc 02")
    ]
    result = assess_album(tracks)
    view = apply_patches(tracks, result.patches)
    assert {t.album for t in view} == {"Druqs"}
    assert sorted({(t.disc_number, t.disc_total) for t in view}) == [(1, 2), (2, 2)]
    assert_fixed_point(tracks, result)


def test_a_bandcamp_album_keeps_its_disc_marker_title() -> None:
    tracks = _marked_discs(discs=(None, None))
    edit(tracks, 0, sale_item_id="123")
    assert assess_album(tracks).patches == ()


def test_an_album_with_no_album_tag_at_all_is_reported() -> None:
    tracks = album(5, album="")
    result = assess_album(tracks)
    assert patched(result, "album") == {}
    assert coded(result, "missing_artist_or_album", "album")


def test_the_representative_prefers_mixed_case_then_more_accents() -> None:
    tracks = album(6, album="the album")
    edit(tracks, [2, 3], album="The Album")
    edit(tracks, [4, 5], album="THE ALBUM")
    assert set(patched(assess_album(tracks), "album").values()) == {"The Album"}
    # casefold() maps ß to ss, so these are one class; the accented
    # spelling wins a tie.
    tracks = album(4, album="Strasse")
    edit(tracks, [2, 3], album="Straße")
    assert set(patched(assess_album(tracks), "album").values()) == {"Straße"}
    # A full tie inside one class ends in a lexicographic rule.
    tracks = album(2, album="Abc")
    edit(tracks, 1, album="ABc")
    assert set(patched(assess_album(tracks), "album").values()) == {"ABc"}


# ---------------------------------------------------------------- album artist


def test_a_blank_album_artist_comes_from_one_track_artist() -> None:
    tracks = album(6, album_artist="")
    result = assess_album(tracks)
    assert patched(result, "album_artist") == {t.rel_path: "Artist" for t in tracks}
    assert {p.rule for p in result.patches} == {"album_artist.from_track_artists"}
    assert {p.basis for p in result.patches} == {"heuristic"}
    assert patched(result, "compilation") == {}
    assert_fixed_point(tracks, result)


def test_a_featured_guest_does_not_become_the_album_artist() -> None:
    tracks = album(6, album_artist="", artist="Artist")
    edit(tracks, [1, 4], artist="Artist feat. Guest")
    edit(tracks, 5, artist="Artist (ft. Other)")
    result = assess_album(tracks)
    assert set(patched(result, "album_artist").values()) == {"Artist"}
    assert len(patched(result, "album_artist")) == 6


def test_many_track_artists_make_various_artists_and_a_compilation() -> None:
    tracks = [track(i, album_artist="", artist=f"Act {i}") for i in range(1, 9)]
    result = assess_album(tracks)
    assert patched(result, "album_artist") == {
        t.rel_path: VARIOUS_ARTISTS for t in tracks
    }
    assert patched(result, "compilation") == {t.rel_path: True for t in tracks}
    assert {p.basis for p in result.patches if p.field == "compilation"} == {
        "heuristic"
    }
    assert {p.basis for p in result.patches if p.field == "album_artist"} == {
        "heuristic"
    }
    assert_fixed_point(tracks, result)


def test_various_artists_spellings_are_one_class_and_canonicalised() -> None:
    tracks = album(10, album_artist="various artists", compilation=True)
    edit(tracks, range(5), album_artist="Various")
    result = assess_album(tracks)
    assert patched(result, "album_artist") == {
        t.rel_path: VARIOUS_ARTISTS for t in tracks
    }
    assert not coded(result, "no_dominant_value", "album_artist")
    assert patched(result, "compilation") == {}  # already set everywhere
    assert_fixed_point(tracks, result)


def test_a_compilation_flag_is_only_proposed_where_absent() -> None:
    tracks = album(4, album_artist=VARIOUS_ARTISTS)
    edit(tracks, 0, compilation=True)
    edit(tracks, 1, compilation=False)
    result = assess_album(tracks)
    assert patched(result, "compilation") == {
        tracks[2].rel_path: True,
        tracks[3].rel_path: True,
    }


def test_no_artist_anywhere_is_reported() -> None:
    tracks = album(4, album_artist="", artist="")
    result = assess_album(tracks)
    assert patched(result, "album_artist") == {}
    assert coded(result, "missing_artist_or_album", "album_artist")


def test_one_album_artist_never_names_eleven_blank_compilation_tracks() -> None:
    tracks = [track(i, album_artist="", artist=f"Act {i}") for i in range(1, 13)]
    edit(tracks, 0, album_artist="Act 1")
    result = assess_album(tracks)
    fixed = patched(result, "album_artist")
    assert "Act 1" not in fixed.values()
    assert set(fixed.values()) == {VARIOUS_ARTISTS}
    assert len(fixed) == 12
    assert_fixed_point(tracks, result)


def test_album_artists_that_mirror_each_track_artist_are_left_alone() -> None:
    tracks = [
        track(i, album_artist=f"Act {i % 4}", artist=f"Act {i % 4}")
        for i in range(1, 9)
    ]
    result = assess_album(tracks)
    assert patched(result, "album_artist") == {}
    assert coded(result, "album_artist_mirrors_track_artist", "album_artist")


def test_varied_album_artists_without_a_mirror_have_no_dominant_value() -> None:
    tracks = [
        track(i, album_artist=f"Label {i % 3}", artist="Someone") for i in range(1, 7)
    ]
    result = assess_album(tracks)
    assert patched(result, "album_artist") == {}
    assert coded(result, "no_dominant_value", "album_artist")


def test_a_minority_album_artist_is_reconciled_to_the_dominant_one() -> None:
    tracks = album(12)
    edit(tracks, [10, 11], album_artist="Artist & Guest")
    result = assess_album(tracks)
    assert patched(result, "album_artist") == {
        tracks[10].rel_path: "Artist",
        tracks[11].rel_path: "Artist",
    }
    assert {p.rule for p in result.patches} == {"album_artist.dominant"}


def test_an_album_merge_refusal_also_holds_the_album_artist() -> None:
    tracks = album(7, album="X") + [
        track(i, album="Y", album_artist="Other", stem=f"y{i:02d}", track_total=7)
        for i in range(1, 6)
    ]
    result = assess_album(tracks)
    assert patched(result, "album_artist") == {}


# ---------------------------------------------------------------- dates


def test_a_finer_date_of_the_same_year_wins_and_none_is_shortened() -> None:
    tracks = album(12)
    edit(tracks, [3, 7], date="2001-05-14")
    result = assess_album(tracks)
    fixed = patched(result, "date")
    assert len(fixed) == 10
    assert set(fixed.values()) == {"2001-05-14"}
    assert {p.basis for p in result.patches} == {"consensus"}
    assert_fixed_point(tracks, result)


def test_an_even_split_between_years_is_undecidable() -> None:
    tracks = album(12)
    edit(tracks, range(6), date="2003")
    result = assess_album(tracks)
    assert patched(result, "date") == {}
    assert coded(result, "year_conflict", "date")


def test_a_minority_year_is_patched_to_the_dominant_year() -> None:
    tracks = album(10)
    edit(tracks, 4, date="2003")
    result = assess_album(tracks)
    assert patched(result, "date") == {tracks[4].rel_path: "2001"}


def test_a_minority_years_full_date_never_replaces_the_winning_year() -> None:
    tracks = album(10, date="2003")
    edit(tracks, 9, date="2001-05-14")
    result = assess_album(tracks)
    assert patched(result, "date") == {tracks[9].rel_path: "2003"}
    assert len(result.patches) == 1


@pytest.mark.parametrize("junk", ["0000", "Unknown", "  "])
def test_junk_dates_are_replaced(junk: str) -> None:
    tracks = album(10)
    edit(tracks, 0, date=junk)
    assert patched(assess_album(tracks), "date") == {tracks[0].rel_path: "2001"}


def test_two_full_dates_in_one_year_at_equal_counts_are_undecidable() -> None:
    tracks = album(10)
    edit(tracks, range(3), date="2001-05-14")
    edit(tracks, range(3, 6), date="2001-09-01")
    result = assess_album(tracks)
    assert patched(result, "date") == {}
    assert coded(result, "year_conflict", "date")


def test_the_more_common_full_date_wins_inside_the_year() -> None:
    tracks = album(10)
    edit(tracks, range(3), date="2001-05-14")
    edit(tracks, 3, date="2001-09-01")
    edit(tracks, 4, date="2001-05")
    result = assess_album(tracks)
    fixed = patched(result, "date")
    assert set(fixed.values()) == {"2001-05-14"}
    assert len(fixed) == 7
    assert_fixed_point(tracks, result)


def test_a_timestamp_keeps_its_raw_form() -> None:
    tracks = album(4, date="2001-05-14")
    edit(tracks, 0, date="2001-05-14T10:00:00")
    edit(tracks, 1, date="2001-05-14 10:00")
    result = assess_album(tracks)
    assert patched(result, "date") == {}


def test_blank_dates_are_filled_only_from_a_majority() -> None:
    tracks = album(10)
    edit(tracks, [0, 1], date="")
    assert set(patched(assess_album(tracks), "date")) == {
        tracks[0].rel_path,
        tracks[1].rel_path,
    }
    tracks = album(12, date="")
    edit(tracks, 0, date="2001")
    # Regression guard: one dated track does not date eleven others.
    assert patched(assess_album(tracks), "date") == {}


def test_date_refines() -> None:
    assert date_refines("2001-05-14", "2001")
    assert date_refines("2001-05-14", "2001-05")
    assert date_refines("2001-05", "2001-05")
    assert date_refines("2001-05-14T10:00", "2001-05-14")
    assert not date_refines("2001", "2001-05-14")
    assert not date_refines("2001-06-01", "2001-05")
    assert not date_refines("2003-05-14", "2001")
    assert not date_refines("Unknown", "2001")
    assert not date_refines("2001", "0000")


# ---------------------------------------------------------------- track numbers


def test_missing_numbers_come_from_numbered_file_names() -> None:
    tracks = album(8)
    edit(tracks, range(8), track_number=None)
    result = assess_album(tracks)
    assert patched(result, "track_number") == {
        t.rel_path: i for i, t in enumerate(tracks, start=1)
    }
    assert {p.basis for p in result.patches} == {"heuristic"}
    assert {p.rule for p in result.patches} == {"track_number.filename"}
    assert result.filename_numbering == "partial"
    assert_fixed_point(tracks, result)


def test_track_number_zero_counts_as_missing() -> None:
    tracks = album(4)
    edit(tracks, 2, track_number=0)
    assert patched(assess_album(tracks), "track_number") == {tracks[2].rel_path: 3}


def test_unnumbered_file_names_give_no_numbers() -> None:
    tracks = album(4)
    for i in range(4):
        edit(tracks, i, track_number=None, filename_stem=f"Song {i}")
    result = assess_album(tracks)
    assert patched(result, "track_number") == {}
    assert coded(result, "no_track_numbers", "track_number")
    assert result.filename_numbering == "absent"


def test_a_digit_leading_artist_name_is_ambiguous() -> None:
    tracks = album(4)
    for i in range(4):
        edit(tracks, i, track_number=None, filename_stem=f"2 Unlimited - Hit {i}")
    result = assess_album(tracks)
    assert patched(result, "track_number") == {}
    assert coded(result, "filename_numbers_ambiguous", "track_number")


def test_a_file_name_that_disagrees_with_a_tag_is_ambiguous() -> None:
    tracks = album(4)
    edit(tracks, 0, track_number=None)
    edit(tracks, 1, filename_stem="07 - Song 2")
    result = assess_album(tracks)
    assert patched(result, "track_number") == {}
    assert coded(result, "filename_numbers_ambiguous", "track_number")
    assert result.filename_numbering == "conflicts"


def test_a_derived_number_that_collides_is_ambiguous() -> None:
    tracks = album(4)
    edit(tracks, 3, track_number=None, filename_stem="02 - Song 4")
    result = assess_album(tracks)
    assert patched(result, "track_number") == {}
    assert coded(result, "filename_numbers_ambiguous", "track_number")


def test_a_disc_track_name_is_read_only_on_its_own_disc() -> None:
    tracks = album(3, disc_number=1)
    for i in range(3):
        edit(tracks, i, track_number=None, filename_stem=f"1-0{i + 1} Song")
    assert patched(assess_album(tracks), "track_number") == {
        t.rel_path: i for i, t in enumerate(tracks, start=1)
    }
    disc2 = album(3, disc_number=2)
    for i in range(3):
        edit(disc2, i, track_number=None, filename_stem=f"1-0{i + 1} Song")
    result = assess_album(disc2)
    assert patched(result, "track_number") == {}
    assert coded(result, "filename_numbers_ambiguous", "track_number")


@pytest.mark.parametrize("stem", ["A{n} Song", "Artist - 0{n} - Song", "[0{n}] Song"])
def test_vinyl_sides_and_mid_name_numbers_are_rejected(stem: str) -> None:
    tracks = album(3)
    for i in range(3):
        edit(tracks, i, track_number=None, filename_stem=stem.format(n=i + 1))
    result = assess_album(tracks)
    assert patched(result, "track_number") == {}
    assert coded(result, "no_track_numbers", "track_number")


def test_a_number_beyond_the_disc_is_ambiguous() -> None:
    tracks = album(3, track_total=None)
    edit(tracks, 2, track_number=None, filename_stem="99 Hidden")
    result = assess_album(tracks)
    assert patched(result, "track_number") == {}
    assert coded(result, "filename_numbers_ambiguous", "track_number")


def test_some_numbered_some_not_is_ambiguous() -> None:
    tracks = album(4)
    edit(tracks, 0, track_number=None, filename_stem="Intro")
    edit(tracks, 1, track_number=None)
    result = assess_album(tracks)
    assert patched(result, "track_number") == {}
    assert coded(result, "filename_numbers_ambiguous", "track_number")


def _disc_folders(*folders: str, n: int = 3) -> list[TrackTags]:
    """Untagged tracks 1..n in each folder: no disc, number or total tags."""
    return [
        track(
            i,
            rel=f"{folder}/{i:02d} - Song.mp3",
            stem=f"{i:02d} - Song",
            track_number=None,
            track_total=None,
        )
        for folder in folders
        for i in range(1, n + 1)
    ]


def test_disc_subfolders_give_discs_then_numbers_and_totals_per_disc() -> None:
    # Red on main (KAMP-835 refused: disc_assignment_unknown). KAMP-837 rule
    # 1a: the folder names the disc, and every later rule runs per disc.
    tracks = _disc_folders("Disc 1", "Disc 2")
    result = assess_album(tracks)
    assert patched(result, "disc_number") == {
        t.rel_path: int(t.rel_path[5]) for t in tracks
    }
    assert set(patched(result, "disc_total").values()) == {2}
    assert patched(result, "track_number") == {
        t.rel_path: int(t.filename_stem[:2]) for t in tracks
    }
    assert set(patched(result, "track_total").values()) == {3}
    assert not coded(result, "disc_assignment_unknown", "disc_number")
    assert {p.basis for p in result.patches if p.field.startswith("disc")} == {
        "heuristic"
    }
    assert_fixed_point(tracks, result)


@pytest.mark.parametrize(
    ("folders", "discs"),
    [
        (("Disk One", "Disk Two"), (1, 2)),
        (("CD 01", "CD 02"), (1, 2)),
        (("Album/cd1", "Album/cd2"), (1, 2)),
        (("Disc 1 - Studio", "Disc 2 - Live"), (1, 2)),
    ],
)
def test_disc_folder_spellings(
    folders: tuple[str, ...], discs: tuple[int, ...]
) -> None:
    # Red on main. Only the folder's own (leaf) name counts.
    tracks = _disc_folders(*folders, n=1)
    assert list(patched(assess_album(tracks), "disc_number").values()) == list(discs)


def test_a_lone_disc_two_folder_gives_disc_two_and_no_total() -> None:
    # Red on main (one folder was disc 1). One folder says nothing about
    # how many discs the set has.
    result = assess_album(_disc_folders("CD 2"))
    assert set(patched(result, "disc_number").values()) == {2}
    assert patched(result, "disc_total") == {}


def test_discs_one_and_three_get_no_total() -> None:
    # Red on main for the discs.
    result = assess_album(_disc_folders("Disc 1", "Disc 3", n=1))
    assert list(patched(result, "disc_number").values()) == [1, 3]
    assert patched(result, "disc_total") == {}


def test_a_carried_disc_total_is_left_to_the_dominant_rule() -> None:
    # Red on main for the discs.
    tracks = _disc_folders("Disc 1", "Disc 2", n=2)
    edit(tracks, 0, disc_total=3)
    result = assess_album(tracks)
    assert len(patched(result, "disc_number")) == 4
    assert set(patched(result, "disc_total").values()) == {3}


def test_macos_zip_debris_is_not_a_disc_folder() -> None:
    # Red on main. The census skips __MACOSX and dot paths, so the real folders still
    # give their discs (the debris itself is never patched).
    tracks = _disc_folders("Disc 1", "Disc 2", n=1) + [
        track(1, rel="__MACOSX/Disc 1/._01 - Song.mp3", stem="._01 - Song"),
        track(1, rel=".hidden/01 - Song.mp3", stem="01 - Song"),
    ]
    edit(tracks, [2, 3], disc_number=None, track_number=None, track_total=None)
    fixed = patched(assess_album(tracks), "disc_number")
    assert fixed == {"Disc 1/01 - Song.mp3": 1, "Disc 2/01 - Song.mp3": 2}


@pytest.mark.parametrize(
    "folders",
    [
        ("Disc 1", "Bonus"),  # one folder names no disc
        ("CD1&2", "CD3"),  # one folder holds two discs
        ("CD 1-2", "CD 3"),
        ("1", "2"),  # bare numbers are not disc folders
        ("A/CD1", "B/CD1"),  # two albums, each with a "CD1"
        ("Disc 1/Part A", "Disc 1/Part B"),  # nested: the leaf counts
    ],
)
def test_folders_that_do_not_each_name_a_distinct_disc_are_not_guessed(
    folders: tuple[str, ...],
) -> None:
    # Guard (passes on main).
    result = assess_album(_disc_folders(*folders, n=1))
    assert patched(result, "disc_number") == {}
    assert coded(result, "disc_assignment_unknown", "disc_number")


def test_audio_at_the_root_beside_a_disc_folder_is_not_guessed() -> None:
    # Guard (passes on main).
    tracks = _disc_folders("Disc 2", n=2) + [
        track(1, rel="01 - Song.mp3", track_number=None, track_total=None)
    ]
    result = assess_album(tracks)
    assert patched(result, "disc_number") == {}
    assert coded(result, "disc_assignment_unknown", "disc_number")


def test_a_disc_tag_contradicting_its_folder_refuses_the_rule() -> None:
    # Guard (passes on main). A stray "1" (an old Kamp import forced it) in
    # "Disc 2": the folder and the tag disagree, so neither is trusted.
    tracks = _disc_folders("Disc 1", "Disc 2", n=2)
    edit(tracks, 2, disc_number=1)
    result = assess_album(tracks)
    assert patched(result, "disc_number") == {}
    assert coded(result, "disc_assignment_unknown", "disc_number")


def test_disc_tags_that_agree_with_their_folders_need_no_disc_patch() -> None:
    # Red on main for the total (the folders 1..2 now give it).
    tracks = _disc_folders("Disc 1", "Disc 2", n=2)
    for i, t in enumerate(tracks):
        edit(tracks, i, disc_number=int(t.rel_path[5]))
    result = assess_album(tracks)
    assert patched(result, "disc_number") == {}
    assert set(patched(result, "disc_total").values()) == {2}
    assert_fixed_point(tracks, result)


def test_an_untagged_disc_next_to_disc_two_is_undecidable() -> None:
    tracks = album(3, disc_number=2) + [
        track(i, disc_number=None, stem=f"x{i}", track_total=3) for i in range(1, 4)
    ]
    result = assess_album(tracks)
    assert coded(result, "disc_assignment_unknown", "disc_number")


def test_backslash_paths_are_folders_too() -> None:
    # KAMP-837 changed the outcome: "CD1"/"CD2" now name their discs (was
    # disc_assignment_unknown); a Windows-style path still splits folders.
    tracks = [
        track(i, rel=f"CD{d}\\{i:02d}.mp3", stem=f"{i:02d}", track_total=None)
        for d in (1, 2)
        for i in range(1, 3)
    ]
    assert sorted(patched(assess_album(tracks), "disc_number").values()) == [
        1,
        1,
        2,
        2,
    ]
    bonus = [replace(t, rel_path=t.rel_path.replace("CD2", "Bonus")) for t in tracks]
    assert coded(assess_album(bonus), "disc_assignment_unknown", "disc_number")


def test_existing_duplicate_numbers_are_reported_not_repaired() -> None:
    tracks = album(4)
    edit(tracks, 3, track_number=2)
    result = assess_album(tracks)
    assert patched(result, "track_number") == {}
    assert coded(result, "duplicate_track_numbers", "track_number")


def test_an_unreadable_track_blocks_derivation() -> None:
    tracks = album(4)
    edit(tracks, 0, track_number=None)
    tracks.append(TrackTags(rel_path="05 - Song 5.mp3", read_ok=False))
    result = assess_album(tracks)
    assert patched(result, "track_number") == {}
    assert coded(result, "unknown_tracks_present", None)


# ---------------------------------------------------------------- totals


def test_disagreeing_totals_take_the_dominant_one() -> None:
    tracks = album(12)
    edit(tracks, [0, 1], track_total=11)
    result = assess_album(tracks)
    assert patched(result, "track_total") == {
        tracks[0].rel_path: 12,
        tracks[1].rel_path: 12,
    }
    assert {p.rule for p in result.patches} == {"track_total.dominant"}


def test_no_totals_take_the_file_count() -> None:
    tracks = album(5, track_total=None)
    result = assess_album(tracks)
    assert patched(result, "track_total") == {t.rel_path: 5 for t in tracks}
    assert {p.basis for p in result.patches} == {"heuristic"}
    assert {p.rule for p in result.patches} == {"track_total.file_count"}
    assert_fixed_point(tracks, result)


def test_a_total_below_the_highest_number_falls_back_to_the_file_count() -> None:
    tracks = album(5, track_total=3)
    assert patched(assess_album(tracks), "track_total") == {
        t.rel_path: 5 for t in tracks
    }


def test_a_total_and_file_count_both_below_the_highest_number_are_undecidable() -> None:
    # A partial download: tracks 1, 2 and 9 of an album with a wrong total.
    tracks = [track(n, track_total=2) for n in (1, 2, 9)]
    result = assess_album(tracks)
    assert patched(result, "track_total") == {}
    assert coded(result, "track_total_contradicts_numbers", "track_total")


def test_totals_are_per_disc() -> None:
    disc1 = album(4, disc_number=1, track_total=None)
    disc2 = [
        track(i, disc_number=2, stem=f"2-{i:02d} x", track_total=None)
        for i in range(1, 7)
    ]
    result = assess_album(disc1 + disc2)
    fixed = patched(result, "track_total")
    assert {fixed[t.rel_path] for t in disc1} == {4}
    assert {fixed[t.rel_path] for t in disc2} == {6}


def test_conflicting_totals_without_a_majority_are_undecidable() -> None:
    tracks = album(12)
    edit(tracks, range(6), track_total=14)
    result = assess_album(tracks)
    assert patched(result, "track_total") == {}
    assert coded(result, "no_dominant_value", "track_total")


def test_disc_totals() -> None:
    tracks = album(4, disc_number=1)
    assert patched(assess_album(tracks), "disc_total") == {}  # none carried
    edit(tracks, range(3), disc_total=1)
    assert patched(assess_album(tracks), "disc_total") == {tracks[3].rel_path: 1}
    tracks = album(4, disc_number=1, disc_total=1)
    edit(tracks, [0, 1], disc_total=2)
    result = assess_album(tracks)
    assert patched(result, "disc_total") == {}
    assert coded(result, "no_dominant_value", "disc_total")
    # A total below the highest disc number is never adopted.
    tracks = album(2, disc_number=1, disc_total=1) + [
        track(1, disc_number=2, stem="2-01", track_total=1)
    ]
    result = assess_album(tracks)
    assert patched(result, "disc_total") == {}
    assert coded(result, "no_dominant_value", "disc_total")


def test_flac_and_mp3_copies_never_give_a_file_count_total() -> None:
    mp3 = album(3, track_total=None)
    flac = [replace(t, rel_path=t.rel_path[:-4] + ".flac") for t in mp3]
    result = assess_album(mp3 + flac)
    assert patched(result, "track_total") == {}
    assert coded(result, "duplicate_audio_copies", "track_total")


def test_duplicate_numbers_never_give_a_file_count_total() -> None:
    tracks = album(4, track_total=None)
    edit(tracks, 3, track_number=2)
    result = assess_album(tracks)
    assert patched(result, "track_total") == {}
    assert coded(result, "duplicate_track_numbers", "track_total")


# ---------------------------------------------------------------- unknown tracks


def test_unreadable_tracks_are_never_patched_or_counted() -> None:
    tracks = album(10)
    edit(tracks, [0, 1], album="")
    unknown = TrackTags(rel_path="99 - lost.mp3", read_ok=False)
    result = assess_album([*tracks, unknown])
    assert unknown.rel_path not in {p.rel_path for p in result.patches}
    assert len(patched(result, "album")) == 2
    assert result.field_stats["album"].known == 10


def test_eleven_titled_tracks_and_one_unknown_are_not_a_missing_album() -> None:
    tracks = [*album(11, album="X"), TrackTags(rel_path="z.mp3", read_ok=False)]
    result = assess_album(tracks)
    assert result.patches == ()
    assert not coded(result, "missing_artist_or_album", "album")


def test_an_album_of_only_unknown_tracks_has_nothing_to_do() -> None:
    result = assess_album([TrackTags(rel_path="a.mp3", read_ok=False)])
    assert result.patches == () and result.undecidable == ()


def test_unknowns_block_a_file_count_total() -> None:
    tracks = [*album(4, track_total=None), TrackTags(rel_path="z.mp3", read_ok=False)]
    result = assess_album(tracks)
    assert patched(result, "track_total") == {}
    assert coded(result, "unknown_tracks_present", None)


# ---------------------------------------------------------------- Bandcamp


def _damaged() -> list[TrackTags]:
    tracks = album(8, track_total=None)
    edit(tracks, 0, date="1987", album_artist="Somebody Else")
    edit(tracks, 1, album="album", track_number=None)
    return tracks


def test_a_damaged_album_produces_patches_without_provenance() -> None:
    # Positive control for the exemption tests below.
    assert len(assess_album(_damaged()).patches) > 5


def test_one_bandcamp_stamped_track_exempts_the_whole_album() -> None:
    tracks = _damaged()
    edit(tracks, 5, sale_item_id="123456")
    result = assess_album(tracks)
    assert result.exempt == "bandcamp_provenance"
    assert result.patches == ()
    assert normalize_album(tracks) == []


def test_a_caller_supplied_exemption_is_honoured() -> None:
    result = assess_album(_damaged(), exempt="pending_ingest")
    assert result.exempt == "pending_ingest"
    assert result.patches == ()


# ---------------------------------------------------------------- apply, API


def test_apply_patches_replaces_only_the_named_fields() -> None:
    tracks = album(2)
    patch = TagPatch(tracks[0].rel_path, "album", "Album", "New", "x", "consensus")
    stray = TagPatch("not-here.mp3", "album", "", "New", "x", "consensus")
    out = apply_patches(tracks, [patch, stray])
    assert out[0].album == "New" and out[0].title == tracks[0].title
    assert out[1] == tracks[1]


def test_patches_are_ordered_by_file_then_field() -> None:
    tracks = album(6, album_artist="", track_total=None)
    edit(tracks, 0, album="album")
    keys = [(p.rel_path, p.field) for p in assess_album(tracks).patches]
    order = list(an.PATCH_FIELDS)
    assert keys == sorted(keys, key=lambda k: (k[0], order.index(k[1])))


def test_harness_transform_returns_patched_tracks_codes_and_labels() -> None:
    tracks = album(4, track_total=None)
    edit(tracks, 0, date="2003")
    out, undecidable, labels, exempt = harness_transform(tracks)
    assert out[0].date == "2001" and out[0].track_total == 4
    assert undecidable == ()
    assert sorted(labels) == ["date/consensus"] + ["track_total/heuristic"] * 4
    assert exempt == ""
    stamped = [replace(t, sale_item_id="9") for t in tracks]
    assert harness_transform(stamped)[3] == "bandcamp_provenance"
    assert harness_transform(
        [replace(t, album=f"A{i}") for i, t in enumerate(album(4))]
    )[1] == ("no_dominant_value:album",)


def test_constants_are_the_documented_defaults() -> None:
    assert DOMINANT_MIN_SHARE == 0.5 and ALBUM_ARTIST_MAJORITY == 0.5


def test_the_module_is_pure() -> None:
    source = Path(an.__file__).read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add("." * node.level + (node.module or ""))
    assert imported <= {
        "__future__",
        "collections",
        "dataclasses",
        "re",
        "typing",
        "unicodedata",
        ".album_tags",
    }, imported


# ---------------------------------------------------------------- properties

REPAIR_CASES: dict[str, Callable[[], list[TrackTags]]] = {
    "variants": lambda: [
        replace(t, album="album" if i % 3 == 0 else t.album)
        for i, t in enumerate(album(9))
    ],
    "blank_artist": lambda: album(5, album_artist=""),
    "va": lambda: [track(i, album_artist="", artist=f"A{i}") for i in range(1, 6)],
    "dates": lambda: [
        replace(t, date="2001-05-14" if i < 3 else t.date)
        for i, t in enumerate(album(8))
    ],
    "numbers": lambda: [replace(t, track_number=None) for t in album(6)],
    "totals": lambda: album(6, track_total=None),
    "damaged": _damaged,
}


@pytest.mark.parametrize("name", sorted(REPAIR_CASES))
def test_every_repair_case_is_a_fixed_point_after_one_pass(name: str) -> None:
    tracks = REPAIR_CASES[name]()
    result = assess_album(tracks)
    assert result.patches, "a repair case must repair something"
    assert_fixed_point(tracks, result)


def random_album(rng: random.Random) -> list[TrackTags]:
    """A plausible album with random damage, including unknown tracks.

    Public: KAMP-839's evidence fuzz reuses this damage, so both features
    are checked against the same albums.
    """
    count = rng.randint(1, 14)
    disc = rng.choice([None, 1])
    tracks = album(
        count,
        disc_number=disc,
        date=rng.choice(["2001", "2001-05-14", "1999"]),
        track_total=rng.choice([count, None]),
    )
    for i in range(count):
        roll = rng.random()
        if roll < 0.1:
            # Disc-marker titles since KAMP-837 (rule 1b).
            edit(
                tracks,
                i,
                album=rng.choice(
                    ["", "album", "Other", "ALBUM ", "Album (Disc 2)", "Album [CD1]"]
                ),
            )
        elif roll < 0.2:
            edit(tracks, i, album_artist=rng.choice(["", "artist", "Various", "B"]))
        elif roll < 0.3:
            edit(tracks, i, date=rng.choice(["", "0000", "2001-05", "2003", "2001"]))
        elif roll < 0.4:
            edit(tracks, i, track_number=rng.choice([None, 0, 1]))
        elif roll < 0.5:
            edit(tracks, i, track_total=rng.choice([None, count + 1, 1]))
        elif roll < 0.55:
            edit(tracks, i, filename_stem=rng.choice(["Intro", "A1 x", "2 Unlimited"]))
        elif roll < 0.6:
            edit(tracks, i, artist=rng.choice(["", "C", "Artist feat. D"]))
        elif roll < 0.63:
            edit(tracks, i, disc_number=2)
        elif roll < 0.66:
            edit(tracks, i, compilation=rng.choice([True, False]))
    if rng.random() < 0.1:
        tracks.append(TrackTags(rel_path="zz - unknown.mp3", read_ok=False))
    return tracks


@pytest.mark.parametrize("seed", range(200))
def test_random_damaged_albums_are_idempotent_deterministic_and_safe(
    seed: int,
) -> None:
    rng = random.Random(seed)
    tracks = random_album(rng)
    result = assess_album(tracks)
    assert_fixed_point(tracks, result)

    shuffled = list(tracks)
    rng.shuffle(shuffled)
    assert assess_album(shuffled) == result

    by_path = {t.rel_path: t for t in tracks}
    for p in result.patches:
        before = by_path[p.rel_path]
        assert before.read_ok, "an unknown track was patched"
        assert p.old == getattr(before, p.field)
        if p.field == "date" and year_of(str(p.old)) == year_of(str(p.new)):
            assert len(str(p.new)) >= len(str(p.old).split("T")[0][:10]), p

    after = apply_patches(tracks, result.patches)
    assert player_split_groups(after) <= player_split_groups(tracks)
    assert missing_track_numbers(after) <= missing_track_numbers(tracks)
    assert len(distinct_years(after)) <= max(1, len(distinct_years(tracks)))


def test_derivable_damage_is_fully_repaired_in_the_834_metrics() -> None:
    tracks = album(10)
    edit(tracks, range(10), track_number=None)
    edit(tracks, 3, date="1987")
    edit(tracks, 4, album_artist="Artist & Guest")
    edit(tracks, 5, album="ALBUM")
    assert missing_track_numbers(tracks) == 10
    assert len(distinct_years(tracks)) == 2
    assert player_split_groups(tracks) > 0
    after = apply_patches(tracks, assess_album(tracks).patches)
    assert missing_track_numbers(after) == 0
    assert len(distinct_years(after)) == 1
    assert player_split_groups(after) == 0


# ---------------------------------------------------------------- import (836)


def test_import_drops_every_date_patch_when_the_item_may_hold_two_albums() -> None:
    # KAMP-836 guard 1: the year rule has no merge guard, so a drop holding
    # two albums would otherwise get the bigger album's year everywhere.
    first = album(5, album="First", date="2001")
    second = [
        track(i, album="Second", date="1995", stem=f"{i:02d} - B{i}") for i in (1, 2, 3)
    ]
    result = assess_album(first + second)
    assert coded(result, an.WOULD_MERGE_TWO_ALBUMS, "album")
    assert patched(result, "date")  # the normaliser alone would flatten
    kept = an.patches_for_import(result, file_count=8)
    assert not [p for p in kept if p.field in ("date", "album")]


def test_import_keeps_date_patches_for_one_album() -> None:
    tracks = album(5)
    edit(tracks, 1, date="1987")
    result = assess_album(tracks)
    assert an.patches_for_import(result, file_count=5) == result.patches


def test_import_drops_a_file_count_total_for_a_single_file() -> None:
    result = assess_album([track(1, track_total=None)])
    assert patched(result, "track_total") == {"01 - Song 1.mp3": 1}
    assert an.patches_for_import(result, file_count=1) == ()


def test_effective_release_date_never_flattens_a_full_date() -> None:
    assert an.effective_release_date("2026-07-21", "2026") == "2026-07-21"
    assert an.effective_release_date("2026", "2026-07-21") == "2026-07-21"
    assert an.effective_release_date("2019", "2026") == "2026"
    assert an.effective_release_date("2019", "") == "2019"
