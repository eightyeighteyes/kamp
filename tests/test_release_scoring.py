"""KAMP-76: choose a MusicBrainz release by evidence, not by vote order.

Releases are rendered as MusicBrainz XML by the harness stand-in and parsed
by musicbrainzngs, so every dict has exactly the shape the product's own
lookups see. No network.
"""

from __future__ import annotations

import random
from typing import Any, Sequence

import musicbrainzngs.mbxml as mbxml
import pytest

from kamp_core.release_match import similarity2
from kamp_core.release_scoring import (
    COMPONENTS,
    DURATION_AGREE_S,
    FORMAT_WEIGHT,
    RUNNER_UP_MARGIN,
    ObservedTrack,
    date_sort_key,
    evidence_components,
    rank_releases,
)
from scripts.harness.tagcompare.standin import Catalogue

TITLES = ["Alpha", "Bravo Charlie", "Delta", "Echo Foxtrot", "Golf"]
LENGTHS_S = [201, 187, 240, 305, 222]
ARTIST = "Edition Ensemble"
ALBUM = "Pressing Matters"


def _mbid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def _raw(
    n: int,
    *,
    media: Sequence[tuple[str, Sequence[tuple[str, int]]]] | None = None,
    date: str = "2019-03-01",
    country: str = "XE",
    title: str = ALBUM,
    artist: str = ARTIST,
    numbers: Sequence[str] | None = None,
) -> dict[str, Any]:
    """One release, parsed by musicbrainzngs from the stand-in's XML.

    *media* is ``[(format, [(title, length_ms), ...]), ...]``; the default
    is one CD of TITLES at LENGTHS_S.
    """
    if media is None:
        media = [("CD", [(t, s * 1000) for t, s in zip(TITLES, LENGTHS_S)])]
    rel = {
        "id": _mbid(n),
        "title": title,
        "artist_credit": [
            {"name": artist, "artist_id": _mbid(9000), "sort_name": artist}
        ],
        "date": date,
        "country": country,
        "status": "Official",
        "release_group": {"id": _mbid(8000), "primary_type": "Album"},
        "media": [
            {
                "position": i,
                "format": fmt,
                "tracks": [
                    {
                        "number": (
                            numbers[j] if numbers is not None and i == 1 else str(j + 1)
                        ),
                        "title": t,
                        "length": length,
                        "recording_id": _mbid(n * 100 + i * 10 + j),
                    }
                    for j, (t, length) in enumerate(tracks)
                ],
            }
            for i, (fmt, tracks) in enumerate(media, start=1)
        ],
    }
    body = Catalogue.of([rel]).release_xml(rel["id"])
    assert body is not None
    parsed: dict[str, Any] = mbxml.parse_message(body)["release"]
    return parsed


def _without_lengths(raw: dict[str, Any]) -> dict[str, Any]:
    for medium in raw["medium-list"]:
        for track in medium["track-list"]:
            for key in ("length", "track_or_recording_length"):
                track.pop(key, None)
            track.get("recording", {}).pop("length", None)
    return raw


def _without_format(raw: dict[str, Any]) -> dict[str, Any]:
    for medium in raw["medium-list"]:
        medium.pop("format", None)
    return raw


def _observed(
    titles: Sequence[str] = TITLES,
    lengths: Sequence[float] | None = None,
    *,
    discs: Sequence[int] | None = None,
    album: str = ALBUM,
    artist: str = ARTIST,
) -> list[ObservedTrack]:
    lengths = list(LENGTHS_S) if lengths is None else list(lengths)
    return [
        ObservedTrack(
            title=t,
            artist=artist,
            album=album,
            album_artist=artist,
            track_number=i,
            disc_number=discs[i - 1] if discs else 0,
            duration=float(lengths[i - 1]) if i - 1 < len(lengths) else 0.0,
        )
        for i, t in enumerate(titles, start=1)
    ]


def _best(observed: Sequence[ObservedTrack], *raws: dict[str, Any]) -> str:
    return rank_releases(observed, list(raws)).best.mbid


# ------------------------------------------------------------ components


def test_the_scorer_returns_every_named_component() -> None:
    parts = evidence_components(_observed(), _raw(1))
    assert set(parts) == set(COMPONENTS)
    assert parts == {
        "album": 1.0,
        "album_artist": 1.0,
        "track_count": 1.0,
        "titles": 1.0,
        "duration": 1.0,
    }


def test_album_and_artist_similarity_reuse_the_reference_similarity() -> None:
    parts = evidence_components(
        _observed(album="Pressing Matter", artist="Edition Ensembl"), _raw(1)
    )
    assert parts["album"] == pytest.approx(similarity2("Pressing Matter", ALBUM))
    assert parts["album_artist"] == pytest.approx(
        similarity2("Edition Ensembl", ARTIST)
    )
    assert parts["album"] is not None and parts["album"] < 1.0


def test_track_count_is_compared_per_medium() -> None:
    six = [(t, 100000) for t in ["A", "B", "C", "D", "E", "F"]]
    two_discs = _raw(1, media=[("CD", six[:3]), ("CD", six[3:])])
    one_disc = _raw(2, media=[("CD", six)])
    observed = _observed(
        ["A", "B", "C", "D", "E", "F"], [100] * 6, discs=[1, 1, 1, 2, 2, 2]
    )
    assert evidence_components(observed, two_discs)["track_count"] == 1.0
    # Six files on two discs against one six-track medium: disc 1 has 3 of
    # 6, and the release has no disc 2.
    assert evidence_components(observed, one_disc)["track_count"] == pytest.approx(0.25)
    assert _best(observed, one_disc, two_discs) == two_discs["id"]


def test_without_disc_numbers_the_folder_is_compared_with_the_whole_release() -> None:
    seven = [(t, s * 1000) for t, s in zip(TITLES, LENGTHS_S)] + [
        ("Bonus One", 100000),
        ("Bonus Two", 110000),
    ]
    deluxe = _raw(1, media=[("CD", seven)])
    plain = _raw(2)
    assert evidence_components(_observed(), deluxe)["track_count"] == pytest.approx(
        5 / 7
    )
    assert _best(_observed(), deluxe, plain) == plain["id"]


def test_a_vinyl_side_numbering_still_counts_the_medium() -> None:
    lp = _raw(
        1,
        media=[('12" Vinyl', [(t, s * 1000) for t, s in zip(TITLES, LENGTHS_S)])],
        numbers=["A1", "A2", "A3", "B1", "B2"],
    )
    parts = evidence_components(_observed(), lp)
    assert parts["track_count"] == 1.0 and parts["titles"] == 1.0


def test_durations_within_about_three_seconds_agree() -> None:
    shifted = [s + DURATION_AGREE_S - 0.5 for s in LENGTHS_S]
    assert evidence_components(_observed(lengths=shifted), _raw(1))["duration"] == 1.0


def test_duration_uses_the_median_so_one_odd_track_does_not_decide() -> None:
    lengths = list(LENGTHS_S)
    lengths[2] += 90  # one hidden-track rip
    assert evidence_components(_observed(lengths=lengths), _raw(1))["duration"] == 1.0


def test_a_remaster_with_other_lengths_scores_lower_on_duration() -> None:
    remaster = _raw(
        1,
        media=[
            ("Digital Media", [(t, (s + 15) * 1000) for t, s in zip(TITLES, LENGTHS_S)])
        ],
    )
    original = _raw(
        2, media=[("Digital Media", [(t, s * 1000) for t, s in zip(TITLES, LENGTHS_S)])]
    )
    duration = evidence_components(_observed(), remaster)["duration"]
    assert duration is not None and 0.0 < duration < 1.0
    assert _best(_observed(), remaster, original) == original["id"]


# ------------------------------------------------------------ unknown is neutral


def test_three_or_fewer_tracks_leave_duration_unknown() -> None:
    three = _observed(TITLES[:3], LENGTHS_S[:3])
    raw = _raw(
        1, media=[("CD", [(t, s * 1000) for t, s in zip(TITLES[:3], LENGTHS_S)])]
    )
    assert evidence_components(three, raw)["duration"] is None


def test_files_with_no_readable_length_leave_duration_unknown() -> None:
    assert evidence_components(_observed(lengths=[0] * 5), _raw(1))["duration"] is None


def test_missing_release_lengths_are_neutral_not_a_penalty() -> None:
    no_lengths = _without_lengths(_raw(1, date="2019-01-01"))
    with_lengths = _raw(2, date="2019-06-01")
    assert evidence_components(_observed(), no_lengths)["duration"] is None
    ranking = rank_releases(_observed(), [with_lengths, no_lengths])
    # Same score: the unknown component is left out, not counted as 0, so
    # the earlier date decides.
    assert ranking.ranked[0].score == ranking.ranked[1].score
    assert ranking.best.mbid == no_lengths["id"]


def test_a_missing_format_is_neither_a_penalty_nor_a_bonus() -> None:
    unknown = _without_format(_raw(1, media=[("Digital Media", _tracks())]))
    digital = _raw(2, media=[("Digital Media", _tracks())])
    cd = _raw(3, media=[("CD", _tracks())])
    ranking = rank_releases(_observed(), [digital, unknown])
    assert ranking.ranked[0].score == ranking.ranked[1].score
    by_id = {c.mbid: c for c in ranking.ranked}
    assert by_id[unknown["id"]].physical is None
    assert by_id[digital["id"]].physical is False
    assert _best(_observed(), digital, unknown, cd) == cd["id"]


def _tracks() -> list[tuple[str, int]]:
    return [(t, s * 1000) for t, s in zip(TITLES, LENGTHS_S)]


# ------------------------------------------------------------ format, country, date


def test_physical_formats_rank_above_digital_on_equal_evidence() -> None:
    # The digital edition has the lowest MBID, so a vote-order or MBID
    # tie-break would pick it.
    digital = _raw(1, media=[("Digital Media", _tracks())])
    cd = _raw(2, media=[("CD", _tracks())])
    lp = _raw(3, media=[('12" Vinyl', _tracks())], date="2019-05-01")
    ranking = rank_releases(_observed(), [digital, cd, lp])
    assert [c.mbid for c in ranking.ranked] == [cd["id"], lp["id"], digital["id"]]
    assert ranking.best.physical is True
    assert ranking.best.score - ranking.ranked[2].score == pytest.approx(
        FORMAT_WEIGHT, abs=1e-9
    )


def test_better_evidence_beats_a_physical_format() -> None:
    # Format is a small weight: a digital edition whose track count matches
    # beats a CD with two extra tracks.
    digital = _raw(1, media=[("Digital Media", _tracks())])
    cd_deluxe = _raw(2, media=[("CD", _tracks() + [("X", 1000), ("Y", 1000)])])
    assert _best(_observed(), cd_deluxe, digital) == digital["id"]


def test_with_no_physical_release_the_format_does_not_apply() -> None:
    remaster = _raw(
        1,
        media=[
            ("Digital Media", [(t, (s + 20) * 1000) for t, s in zip(TITLES, LENGTHS_S)])
        ],
    )
    original = _raw(2, media=[("Digital Media", _tracks())])
    ranking = rank_releases(_observed(), [remaster, original])
    assert ranking.best.mbid == original["id"]
    assert all(c.score == c.evidence for c in ranking.ranked)


def test_the_earliest_date_is_the_last_tie_break() -> None:
    # The later edition has the lower MBID and comes first in the input.
    later = _raw(1, date="2021-04-30")
    earlier = _raw(2, date="2020-03-27")
    assert _best(_observed(), later, earlier) == earlier["id"]
    undated = _raw(3, date="")
    assert _best(_observed(), undated, later) == later["id"]


def test_a_preferred_country_breaks_a_tie_before_the_date() -> None:
    xe = _raw(1, date="2019-01-01", country="XE")
    gb = _raw(2, date="2019-09-01", country="GB")
    assert _best(_observed(), xe, gb) == xe["id"]  # no preference: the date
    ranking = rank_releases(_observed(), [xe, gb], preferred_countries=("GB",))
    assert ranking.best.mbid == gb["id"]


def test_date_sort_key_orders_partial_dates_after_full_ones_in_the_year() -> None:
    assert (
        date_sort_key("2019-03-01") < date_sort_key("2019-03") < date_sort_key("2019")
    )
    assert date_sort_key("2019") < date_sort_key("2020-01-01") < date_sort_key("")


# ------------------------------------------------------------ ranking


def test_the_order_is_deterministic_whatever_the_input_order() -> None:
    raws = [
        _raw(1, media=[("Digital Media", _tracks())]),
        _raw(2),
        _raw(3, date="2018-01-01"),
        _raw(4, media=[('7" Vinyl', _tracks())]),
        _raw(5),
    ]
    expected = [c.mbid for c in rank_releases(_observed(), raws).ranked]
    rng = random.Random(76)
    for _ in range(10):
        shuffled = raws[:]
        rng.shuffle(shuffled)
        assert [c.mbid for c in rank_releases(_observed(), shuffled).ranked] == expected
    # Identical evidence, format, country and date: the MBID decides.
    assert expected.index(_mbid(2)) < expected.index(_mbid(5))


def test_a_close_runner_up_is_flagged_with_its_margin() -> None:
    a, b = _raw(1), _raw(2, date="2020-01-01")
    close = rank_releases(_observed(), [a, b])
    assert close.margin == 0.0 and close.close_runner_up
    assert close.runner_up is not None and close.runner_up.mbid == b["id"]

    other = _raw(3, title="Something Else Entirely", artist="Nobody")
    clear = rank_releases(_observed(), [a, other])
    assert clear.margin is not None and clear.margin >= RUNNER_UP_MARGIN
    assert not clear.close_runner_up


def test_one_candidate_has_no_runner_up() -> None:
    ranking = rank_releases(_observed(), [_raw(1)])
    assert ranking.runner_up is None and ranking.margin is None
    assert not ranking.close_runner_up


def test_each_candidate_records_its_release_track_count() -> None:
    # KAMP-839: the evidence model compares the files with the release's
    # track count, so the ranking carries it for every candidate.
    six = [(t, 100000) for t in ["A", "B", "C", "D", "E", "F"]]
    two_discs = _raw(1, media=[("CD", six[:4]), ("CD", six[4:])])
    ranking = rank_releases(_observed(), [two_discs, _raw(2)])
    counts = {c.mbid: c.release_track_count for c in ranking.ranked}
    assert counts == {_mbid(1): 6, _mbid(2): 5}


def test_a_medium_without_a_track_count_counts_its_track_list() -> None:
    raw = _raw(1)
    for medium in raw["medium-list"]:
        medium.pop("track-count", None)
    assert rank_releases(_observed(), [raw]).best.release_track_count == 5


def test_no_candidates_is_an_error() -> None:
    with pytest.raises(ValueError):
        rank_releases(_observed(), [])


def test_scores_stay_between_zero_and_one() -> None:
    for raw in (
        _raw(1),
        _raw(2, title="Other", artist="Other"),
        _without_lengths(_raw(3)),
    ):
        for c in rank_releases(
            _observed(), [raw, _raw(4, media=[("Digital Media", _tracks())])]
        ).ranked:
            assert 0.0 <= c.score <= 1.0
            assert all(v is None or 0.0 <= v <= 1.0 for v in c.components.values())
