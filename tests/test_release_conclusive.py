"""KAMP-894: when one album search settles the release.

``is_conclusive`` decides whether the per-track searches may be skipped, so
each test takes a release that agrees with the files completely and breaks
exactly one thing.
"""

from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any, Sequence

import pytest

from kamp_core import release_scoring as rs
from kamp_core.release_scoring import (
    CONCLUSIVE_LENGTH_S,
    ObservedTrack,
    could_be_conclusive,
    fully_described,
    is_conclusive,
    page_may_be_cut,
    rank_releases,
    shortlist_hits,
    worth_looking_up,
)

ARTIST = "Edition Ensemble"
ALBUM = "Pressing Matters"
TITLES = ["Alpha", "Bravo Charlie", "Delta", "Echo Foxtrot", "Golf", "Hotel India"]
LENGTHS = [201.0, 187.0, 240.0, 305.0, 222.0, 199.0]


def _files(
    titles: Sequence[str] = TITLES, lengths: Sequence[float] = LENGTHS
) -> list[ObservedTrack]:
    return [
        ObservedTrack(
            title=t,
            artist=ARTIST,
            album=ALBUM,
            album_artist=ARTIST,
            track_number=i,
            duration=s,
        )
        for i, (t, s) in enumerate(zip(titles, lengths), start=1)
    ]


def _raw(
    *discs: Sequence[tuple[str, float]], title: str = ALBUM, artist: str = ARTIST
) -> dict[str, Any]:
    media = discs or (list(zip(TITLES, LENGTHS)),)
    return {
        "id": "r",
        "title": title,
        "artist-credit": [{"name": artist, "artist": {"name": artist}}],
        "medium-list": [
            {
                "position": str(d),
                "format": "CD",
                "track-count": len(tracks),
                "track-list": [
                    {
                        "number": str(n),
                        "position": str(n),
                        "title": t,
                        "length": str(int(s * 1000)),
                        "recording": {"id": f"{d}-{n}", "title": t},
                    }
                    for n, (t, s) in enumerate(tracks, start=1)
                ],
            }
            for d, tracks in enumerate(media, start=1)
        ],
    }


def _conclusive(files: Sequence[ObservedTrack], raw: dict[str, Any]) -> bool:
    return is_conclusive(files, raw, rank_releases(files, [raw]).best)


def _shift(by: float, count: int = 1) -> list[float]:
    """The last *count* lengths off by *by* seconds."""
    keep = len(LENGTHS) - count
    return LENGTHS[:keep] + [s + by for s in LENGTHS[keep:]]


def test_a_release_that_agrees_on_everything_is_conclusive() -> None:
    assert _conclusive(_files(), _raw())


def test_the_strict_numbers_are_the_scorers_own() -> None:
    # A change to either scorer constant must be a decision about this too.
    assert CONCLUSIVE_LENGTH_S == rs.DURATION_AGREE_S == 3.0
    assert rs.CONCLUSIVE_EVIDENCE == 1.0 - rs.RUNNER_UP_MARGIN == 0.95


@pytest.mark.parametrize(("off", "expected"), [(3.0, True), (3.1, False)])
def test_one_track_off_by_more_than_the_tolerance_is_enough_to_refuse(
    off: float, expected: bool
) -> None:
    # The median cannot see it: five of six lengths agree exactly.
    files = _files(lengths=_shift(off))
    assert rank_releases(files, [_raw()]).best.components["duration"] == 1.0
    assert _conclusive(files, _raw()) is expected


def test_every_track_five_to_eight_seconds_off_is_refused() -> None:
    # The review's blocker: the scorer still calls this agreement.
    files = _files(lengths=[s + 5 + i % 4 for i, s in enumerate(LENGTHS)])
    best = rank_releases(files, [_raw()]).best
    assert (best.components["duration"] or 0) >= 0.8 and best.evidence >= 0.95
    assert not _conclusive(files, _raw())


def test_a_median_the_scorer_doubts_is_refused_even_when_positions_agree() -> None:
    # Same-titled tracks: the scorer pairs each file with the first one, so
    # its lengths disagree although every position does agree.
    titles = ["Untitled"] * len(TITLES)
    lengths = [200.0, 204.0, 205.0, 205.0, 206.0, 207.0]
    raw, files = _raw(list(zip(titles, lengths))), _files(titles, lengths)
    best = rank_releases(files, [raw]).best
    assert (best.components["duration"] or 0) < 1.0 and best.evidence >= 0.95
    assert not _conclusive(files, raw)


def test_an_unknown_length_on_either_side_is_refused() -> None:
    assert not _conclusive(_files(lengths=LENGTHS[:-1] + [0.0]), _raw())
    raw = _raw()
    del raw["medium-list"][0]["track-list"][-1]["length"]
    assert not _conclusive(_files(), raw)


def test_a_recordings_length_stands_in_for_a_tracks() -> None:
    raw = _raw()
    track = raw["medium-list"][0]["track-list"][-1]
    track["recording"]["length"] = track.pop("length")
    assert _conclusive(_files(), raw)


def test_a_file_without_a_title_is_refused() -> None:
    # Titles and lengths are scored over titled files only, so four good
    # titles would otherwise speak for the two nobody checked.
    files = _files()
    files[4:] = [replace(t, title="") for t in files[4:]]
    best = rank_releases(files, [_raw()]).best
    assert best.components["titles"] == best.components["duration"] == 1.0
    assert not _conclusive(files, _raw())


def test_another_track_count_is_refused() -> None:
    longer = _raw([*zip(TITLES, LENGTHS), ("Bonus", 100.0)])
    assert rank_releases(_files(), [longer]).best.evidence >= 0.95
    assert not _conclusive(_files(), longer)


def test_a_resequenced_edition_is_refused() -> None:
    order = [1, 0, 2, 3, 4, 5]
    raw = _raw([(TITLES[i], LENGTHS[i]) for i in order])
    assert rank_releases(_files(), [raw]).best.evidence == 1.0
    assert not _conclusive(_files(), raw)


def test_resequenced_tracks_with_nearly_the_same_title_are_refused() -> None:
    # "Movement I" is like "Movement II" and as long: only "another track
    # matches better" can tell them apart.
    titles = ["Movement I", "Movement II", *TITLES[2:]]
    lengths = [200.0, 200.0, *LENGTHS[2:]]
    swapped = ["Movement II", "Movement I", *TITLES[2:]]
    assert _conclusive(_files(titles, lengths), _raw(list(zip(titles, lengths))))
    assert not _conclusive(_files(titles, lengths), _raw(list(zip(swapped, lengths))))


def test_one_different_song_is_refused_though_the_mean_hides_it() -> None:
    titles = [f"Number {w}" for w in "one two three four five six seven".split()]
    titles += [f"Chapter {w}" for w in "red blue green black white grey".split()]
    titles += TITLES
    lengths = [200.0] * len(titles)
    raw = _raw(list(zip([*titles[:-1], "Hotel Zzyzx"], lengths)))
    files = _files(titles, lengths)
    assert (rank_releases(files, [raw]).best.components["titles"] or 0) >= 0.95
    assert not _conclusive(files, raw)


def test_titles_that_are_all_a_little_off_are_refused() -> None:
    # Each one pairs, and no other track is nearer, but together they say
    # this is not quite the album.
    titles = [f"{t}s" for t in TITLES]
    files = _files(titles)
    best = rank_releases(files, [_raw()]).best
    assert (best.components["titles"] or 0) < 0.95 <= best.evidence
    assert not _conclusive(files, _raw())


def test_an_album_by_another_name_is_refused() -> None:
    other = _raw(title="Pressing Matters Deluxe Box")
    best = rank_releases(_files(), [other]).best
    assert best.evidence < 0.95 and best.components["titles"] == 1.0
    assert not _conclusive(_files(), other)


def test_a_track_number_the_release_lacks_or_repeats_is_refused() -> None:
    files = _files()
    for number in (0, 1, 9):
        changed = [*files[:-1], replace(files[-1], track_number=number)]
        assert not _conclusive(changed, _raw())


def test_a_two_disc_album_is_placed_by_disc() -> None:
    tracks = list(zip(TITLES, LENGTHS))
    raw = _raw(tracks[:3], tracks[3:])
    discs = [
        replace(t, disc_number=1 + i // 3, track_number=1 + i % 3)
        for i, t in enumerate(_files())
    ]
    assert _conclusive(discs, raw)
    # No disc named: which disc a number belongs to would be a guess.
    assert not _conclusive([replace(t, disc_number=0) for t in discs], raw)


def test_a_side_lettered_vinyl_is_placed_by_position() -> None:
    raw = _raw()
    for i, t in enumerate(raw["medium-list"][0]["track-list"]):
        t["number"] = f"{'AB'[i // 3]}{1 + i % 3}"
    assert _conclusive(_files(), raw)


# ------------------------------------------------- before the first request


@pytest.mark.parametrize(
    "change",
    [
        {"title": ""},
        {"duration": 0.0},
        {"track_number": 0},
        {"track_number": 1},
        {"album": "Another Album"},
        {"album": ""},
        {"album_artist": "Somebody Else"},
    ],
)
def test_one_file_that_says_less_or_otherwise_means_no_album_search(
    change: dict[str, Any],
) -> None:
    files = _files()
    assert fully_described(files)
    assert not fully_described([*files[:-1], replace(files[-1], **change)])


def test_the_track_artist_stands_in_for_a_missing_album_artist() -> None:
    files = [replace(t, album_artist="") for t in _files()]
    assert fully_described(files)
    files[2] = replace(files[2], artist="Edition Ensemble feat. Guest")
    assert not fully_described(files)


def test_short_and_various_artists_albums_are_not_searched_by_name() -> None:
    assert not fully_described(_files()[:3]) and fully_described(_files()[:4])
    for name in ("Various Artists", "VARIOUS ARTISTS"):
        assert not fully_described([replace(t, album_artist=name) for t in _files()])


def test_an_album_no_file_names_is_not_searched_by_name() -> None:
    assert not fully_described([replace(t, album="") for t in _files()])
    nameless = [replace(t, album_artist="", artist="") for t in _files()]
    assert not fully_described(nameless)


def test_a_release_cannot_settle_files_that_say_too_little() -> None:
    # The caller checks first; the rule doesn't depend on it.
    files = [replace(t, album_artist="Various Artists") for t in _files()]
    raw = _raw(artist="Various Artists")
    assert rank_releases(files, [raw]).best.evidence == 1.0
    assert not _conclusive(files, raw)


def test_discs_keep_repeated_numbers_apart() -> None:
    discs = [
        replace(t, disc_number=1 + i // 3, track_number=1 + i % 3)
        for i, t in enumerate(_files())
    ]
    assert fully_described(discs)


# ------------------------------------------------------------ search hits


def _hit(raw: dict[str, Any], mbid: str, **change: Any) -> dict[str, Any]:
    """*raw* as a real search hit: counts and formats, no medium position,
    no tracks, no lengths (0 of 3697 cached media carry any)."""
    hit = {**copy.deepcopy(raw), "id": mbid, "ext:score": "100", **change}
    hit["medium-list"] = [
        {"format": m["format"], "track-count": m["track-count"], "track-list": []}
        for m in raw["medium-list"]
    ]
    return hit


def test_hits_with_the_right_count_are_shortlisted_first() -> None:
    bonus = _raw([*zip(TITLES, LENGTHS), ("Bonus", 100.0)])
    hits = [_hit(bonus, f"bonus-{n}") for n in range(6)] + [_hit(_raw(), "right")]
    short = shortlist_hits(_files(), hits, 5)
    assert short[0].mbid == "right" and len(short) == 5
    assert could_be_conclusive(short[0]) and not could_be_conclusive(short[1])


def test_a_hit_too_far_by_name_cannot_become_conclusive() -> None:
    far = _hit(_raw(title="Pressing Matters Deluxe Box"), "far")
    assert not could_be_conclusive(shortlist_hits(_files(), [far], 5)[0])


def test_only_editions_that_could_come_close_are_worth_looking_up() -> None:
    bonus = _hit(_raw([*zip(TITLES, LENGTHS), ("Bonus", 100.0)]), "bonus")
    other = _hit(_raw(title="Something Else Entirely", artist="Nobody"), "other")
    worth = {
        h.mbid: worth_looking_up(h) for h in shortlist_hits(_files(), [bonus, other], 5)
    }
    assert worth == {"bonus": True, "other": False}


def _page(n_same: int, n_other: int) -> list[dict[str, Any]]:
    """Editions of this album, then other albums with a lower score."""
    other = _raw(title="Something Else Entirely", artist="Nobody")
    return [_hit(_raw(), f"same-{n}") for n in range(n_same)] + [
        _hit(other, f"other-{n}", **{"ext:score": "40"}) for n in range(n_other)
    ]


def test_a_full_page_is_cut_only_if_it_ends_on_this_album() -> None:
    files = _files()
    assert page_may_be_cut(files, _page(10, 0), 10)
    # A usual search: over a hundred results, the last of them unrelated.
    assert not page_may_be_cut(files, _page(6, 4), 10)
    # Everything there is, all of it this album.
    assert not page_may_be_cut(files, _page(9, 0), 10)


def test_the_page_end_is_read_by_score_not_by_place() -> None:
    page = _page(6, 4)
    page[0]["ext:score"] = "40"  # as low as the unrelated hits after it
    assert page_may_be_cut(_files(), page, 10)


def test_no_hits_is_an_empty_shortlist() -> None:
    assert shortlist_hits(_files(), [], 5) == ()
