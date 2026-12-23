"""KAMP-834: per-album tag metrics a music player would show.

These are the pure measurements the tag-compare harness reports per state
(original, Kamp, reference). KAMP-835 builds its normaliser on the same
functions, so each one is pinned here by behaviour, not by implementation.
"""

from __future__ import annotations

from dataclasses import replace

from kamp_core.album_tags import (
    COMPARED_FIELDS,
    TrackTags,
    distinct_years,
    folder_merges,
    kamp_album_key,
    missing_track_numbers,
    normalize_text,
    player_split_groups,
    year_of,
)


def _album(n: int = 4, **overrides: object) -> list[TrackTags]:
    base = TrackTags(
        rel_path="",
        album="Druqs",
        album_artist="Aphex Twin",
        artist="Aphex Twin",
        track_total=n,
        disc_number=1,
        disc_total=1,
        date="2001-10-22",
        release_mbid="rel-1",
    )
    return [
        replace(base, rel_path=f"{i:02d}.mp3", title=f"T{i}", track_number=i)
        for i in range(1, n + 1)
    ]


# ---------------------------------------------------------------- text


def test_normalize_text_folds_case_width_and_whitespace() -> None:
    assert normalize_text("  Aphex\tTWIN  ") == "aphex twin"
    # NFC: a decomposed e + combining acute equals the precomposed letter.
    assert normalize_text("Beyonce\u0301") == normalize_text("Beyonc\u00e9")


def test_year_of_reads_the_leading_year_only() -> None:
    assert year_of("1978-02-10") == "1978"
    assert year_of("1978") == "1978"
    assert year_of("") == ""
    assert year_of("unknown") == ""


# ---------------------------------------------------------------- splits


def test_a_consistent_album_shows_as_one() -> None:
    assert player_split_groups(_album()) == 0


def test_one_album_artist_variant_splits_the_album() -> None:
    tracks = _album()
    tracks[2] = replace(tracks[2], album_artist="Aphex Twin feat. Someone")
    assert player_split_groups(tracks) == 1


def test_album_name_differing_only_in_case_does_not_split() -> None:
    tracks = _album()
    tracks[1] = replace(tracks[1], album="DRUQS")
    assert player_split_groups(tracks) == 0


def test_a_release_mbid_difference_splits() -> None:
    tracks = _album()
    tracks[0] = replace(tracks[0], release_mbid="rel-2")
    assert player_split_groups(tracks) == 1


def test_disc_two_with_its_own_track_total_does_not_split() -> None:
    disc1 = _album(3)
    disc2 = [
        replace(t, rel_path=f"d2-{t.rel_path}", disc_number=2, track_total=5)
        for t in _album(3)
    ]
    tracks = [replace(t, disc_total=2) for t in disc1 + disc2]
    assert player_split_groups(tracks) == 0


def test_track_totals_that_disagree_within_a_disc_split() -> None:
    tracks = _album()
    tracks[3] = replace(tracks[3], track_total=12)
    assert player_split_groups(tracks) == 1


def test_disc_total_disagreement_splits() -> None:
    tracks = _album()
    tracks[3] = replace(tracks[3], disc_total=2)
    assert player_split_groups(tracks) == 1


def test_missing_album_artist_falls_back_to_artist() -> None:
    # A player (and Kamp's scanner) shows TPE1 when TPE2 is absent, so a track
    # with no album artist but the same artist is not a split.
    tracks = _album()
    tracks[0] = replace(tracks[0], album_artist="")
    assert player_split_groups(tracks) == 0


def test_unreadable_tracks_are_excluded_not_counted() -> None:
    tracks = _album()
    tracks[0] = TrackTags(rel_path=tracks[0].rel_path, read_ok=False)
    assert player_split_groups(tracks) == 0
    assert missing_track_numbers(tracks) == 0
    assert distinct_years(tracks) == {"2001"}


def test_an_empty_album_shows_nothing() -> None:
    assert player_split_groups([]) == 0


# ---------------------------------------------------------------- numbers, years


def test_missing_track_numbers_counts_none_and_zero() -> None:
    tracks = _album()
    tracks[0] = replace(tracks[0], track_number=None)
    tracks[1] = replace(tracks[1], track_number=0)
    assert missing_track_numbers(tracks) == 2


def test_distinct_years_ignores_precision_but_not_the_year() -> None:
    tracks = _album()
    tracks[0] = replace(tracks[0], date="2001")
    assert distinct_years(tracks) == {"2001"}
    tracks[1] = replace(tracks[1], date="1999-01-01")
    assert distinct_years(tracks) == {"1999", "2001"}


def test_undated_tracks_add_no_year() -> None:
    tracks = [replace(t, date="") for t in _album()]
    assert distinct_years(tracks) == set()


# ---------------------------------------------------------------- Kamp's key


def test_kamp_album_key_is_case_insensitive_and_falls_back_to_artist() -> None:
    t = TrackTags(rel_path="a.mp3", album="Stained Class", artist="Judas Priest")
    assert kamp_album_key(t) == ("judas priest", "stained class")
    assert kamp_album_key(replace(t, album="")) is None


def test_two_folders_with_the_same_tags_merge_in_kamp() -> None:
    a = [TrackTags(rel_path="x/01.mp3", album="Stained Class", album_artist="JP")]
    b = [TrackTags(rel_path="y/01.mp3", album="STAINED CLASS", album_artist="jp")]
    c = [TrackTags(rel_path="z/01.mp3", album="Other", album_artist="jp")]
    merges = folder_merges({"x": a, "y": b, "z": c})
    assert merges == {("jp", "stained class"): ["x", "y"]}


def test_compared_fields_are_track_tag_attributes() -> None:
    sample = TrackTags(rel_path="a")
    for name in COMPARED_FIELDS:
        assert hasattr(sample, name)
