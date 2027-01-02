"""KAMP-894: choose_release asks for the album once before every track.

MusicBrainz is the fake of ``test_release_choice``: lookups and recording
searches are rendered by the stand-in, and the album search answers with hits
shaped as MusicBrainz sends them (no medium position, no tracks or lengths).
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any, Callable, Iterator, Sequence
from unittest.mock import patch

import musicbrainzngs
import pytest

from kamp_daemon import tagger
from kamp_daemon.tagger import choose_release
from tests.test_release_choice import (
    ALBUM,
    ARTIST,
    LENGTHS_S,
    TITLES,
    FakeMusicBrainz,
    _mbid,
    _observed,
    _release,
    _unlisted,
)


def _hit(release: dict[str, Any], score: int = 100) -> dict[str, Any]:
    """A release search hit as parsed from MusicBrainz's own answer: track
    counts and formats only (KAMP-894's review checked 3290 cached ones)."""
    return {
        "id": release["id"],
        "ext:score": str(score),
        "title": release["title"],
        "date": release["date"],
        "artist-credit": [
            {"name": c["name"], "artist": {"id": c["artist_id"], "name": c["name"]}}
            for c in release["artist_credit"]
        ],
        "medium-list": [
            {
                "format": m["format"],
                "disc-list": [],
                "disc-count": 0,
                "track-list": [],
                "track-count": len(m["tracks"]),
            }
            for m in release["media"]
        ],
        "medium-track-count": sum(len(m["tracks"]) for m in release["media"]),
    }


def _other(n: int) -> dict[str, Any]:
    """An unrelated result: MusicBrainz ORs the words of a search."""
    hit = _hit({**_release(n, "CD"), "title": f"Unrelated {n}"}, 30)
    hit["artist-credit"] = [{"name": "Nobody", "artist": {"name": "Nobody"}}]
    return hit


@pytest.fixture
def musicbrainz() -> Iterator[Callable[..., FakeMusicBrainz]]:
    made: list[FakeMusicBrainz] = []

    def make(
        releases: Sequence[dict[str, Any]],
        *,
        found: Sequence[dict[str, Any]] | None = None,
        ghosts: Sequence[str] = (),
    ) -> FakeMusicBrainz:
        """*found* is what the album search lists (default: every release),
        on a full page as real ones are."""
        fake = FakeMusicBrainz(releases, ghosts)
        hits = [_hit(r) for r in (releases if found is None else found)]
        hits += [_other(n) for n in range(500, 600 - len(hits))]
        fake.album_first = lambda _album: list(hits)
        made.append(fake)
        return fake

    with patch.object(
        tagger, "_mb_call", side_effect=lambda *a, **k: made[-1](*a, **k)
    ):
        yield make


def _kinds(fake: FakeMusicBrainz) -> dict[str, int]:
    kinds = [kind for kind, _ in fake.calls]
    return {k: kinds.count(k) for k in dict.fromkeys(kinds)}


def _todays(
    fake: FakeMusicBrainz, tracks: Sequence[Any]
) -> tuple[tagger.ReleaseChoice, list[tuple[str, str]]]:
    """What the per-track path alone answers and asks."""
    fake.calls.clear()
    with patch.object(tagger, "fully_described", return_value=False):
        choice = choose_release(tracks)
    calls = list(fake.calls)
    fake.calls.clear()
    return choice, calls


class TestConclusive:
    def test_a_well_tagged_album_asks_for_no_track(
        self, musicbrainz: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = musicbrainz([_release(1, "Digital Media"), _release(2, "CD")])
        choice = choose_release(_observed())
        assert choice.release.mbid == _mbid(2) and choice.source == "album"
        assert _kinds(fake) == {"album_first": 1, "get": 2}

    def test_the_choice_and_its_ranking_are_what_every_track_would_give(
        self, musicbrainz: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = musicbrainz(
            [
                _release(1, "Digital Media"),
                _release(2, "CD", extra=2),
                _release(3, "CD"),
            ]
        )
        before, _ = _todays(fake, _observed())
        after = choose_release(_observed())
        assert after.release == before.release and after.ranking == before.ranking
        assert after.top_raws == before.top_raws and after.best_raw == before.best_raw
        # The wrong-count edition is looked up too: it is a close runner-up,
        # which the review lists and the decision flags.
        assert after.ranking is not None and after.ranking.close_runner_up

    def test_the_search_asks_for_a_full_page_of_the_album_by_its_artist(
        self, musicbrainz: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = musicbrainz([_release(1, "CD")])
        seen: list[dict[str, Any]] = []
        call = tagger._mb_call

        def spy(fn: Any, *a: Any, **k: Any) -> Any:
            if fn is musicbrainzngs.search_releases:
                seen.append(k)
            return call(fn, *a, **k)

        tracks = [dataclasses.replace(t, artist="Player") for t in _observed()]
        with patch.object(tagger, "_mb_call", side_effect=spy):
            choose_release(tracks)
        assert seen == [{"artist": ARTIST, "release": ALBUM, "limit": 100}]
        assert fake.gets == [_mbid(1)]

    def test_the_log_line_names_the_path(
        self,
        musicbrainz: Callable[..., FakeMusicBrainz],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        musicbrainz([_release(1, "CD")])
        with caplog.at_level(logging.INFO, logger="kamp_daemon.tagger"):
            choose_release(_observed())
        assert caplog.messages[-1].endswith(" candidates=1 via=album")

    def test_a_merged_edition_is_ranked_once(
        self, musicbrainz: Callable[..., FakeMusicBrainz]
    ) -> None:
        # The index still lists 1, which now answers as 2: ranked twice, the
        # release would be its own close runner-up.
        fake = musicbrainz(
            [_release(2, "CD")], found=[_release(1, "CD"), _release(2, "CD")]
        )
        fake.aliases = {_mbid(1): _mbid(2)}
        choice = choose_release(_observed())
        assert choice.source == "album" and choice.ranking is not None
        assert [c.mbid for c in choice.ranking.ranked] == [_mbid(2)]


class TestFallsBack:
    def test_the_exact_edition_outside_the_shortlist_still_wins(
        self, musicbrainz: Callable[..., FakeMusicBrainz]
    ) -> None:
        # The review's blocker. Six pressings tie on everything a hit shows,
        # the five CDs take the shortlist (physical first), and each is 5 to
        # 8 s off, which the scorer calls agreement. The digital edition the
        # files came from is never looked up by the album search.
        exact = _release(9, "Digital Media", date="2018-01-01")
        pressings = [
            _release(n, "CD", date=f"2019-0{n}-01", shift_s=4 + min(n, 4))
            for n in range(1, 7)
        ]
        fake = musicbrainz([*pressings, exact])
        choice = choose_release(_observed())
        assert choice.release.mbid == _mbid(9) and choice.source == "recordings"
        assert _mbid(9) not in fake.gets[:5]
        # ...and had the shortlist been trusted, a pressing would have won.
        with patch.object(tagger, "is_conclusive", return_value=True):
            assert choose_release(_observed()).release.mbid == _mbid(1)

    def test_the_fallback_is_todays_path_with_nothing_fetched_twice(
        self, musicbrainz: Callable[..., FakeMusicBrainz]
    ) -> None:
        releases = [_release(n, "CD", shift_s=6) for n in range(1, 4)]
        fake = musicbrainz(releases)
        before, calls = _todays(fake, _observed())
        after = choose_release(_observed())
        assert after == before and after.source == "recordings"
        assert [c for c in fake.calls if c[0] == "search"] == [
            c for c in calls if c[0] == "search"
        ]
        assert sorted(fake.gets) == sorted(m for k, m in calls if k == "get")

    def test_a_release_that_is_gone_is_not_asked_for_again(
        self, musicbrainz: Callable[..., FakeMusicBrainz]
    ) -> None:
        ghost, real = _release(1, "CD"), _release(2, "CD", shift_s=6)
        fake = musicbrainz([ghost, real], ghosts=[_mbid(1)])
        assert choose_release(_observed()).release.mbid == _mbid(2)
        assert sorted(fake.gets) == [_mbid(1), _mbid(2)]

    def test_the_last_resort_search_reuses_bodies_too(
        self, musicbrainz: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = musicbrainz([_release(1, "CD")])
        choice = choose_release(_unlisted())
        assert choice.source == "album_search" and fake.gets == [_mbid(1)]

    def test_when_every_shortlisted_release_is_gone_the_tracks_are_asked(
        self, musicbrainz: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = musicbrainz([_release(2, "CD")], found=[_release(1, "CD")])
        assert choose_release(_observed()).release.mbid == _mbid(2)
        assert fake.gets == [_mbid(1), _mbid(2)]

    def test_no_edition_with_the_right_count_costs_one_request(
        self, musicbrainz: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = musicbrainz([_release(1, "CD", extra=3)])
        _, calls = _todays(fake, _observed())
        assert choose_release(_observed()).source == "recordings"
        assert fake.calls == [("album_first", ALBUM), *calls]

    def test_a_page_cut_inside_this_album_costs_one_request(
        self, musicbrainz: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = musicbrainz([_release(1, "CD")])
        fake.album_first = lambda _a: [_hit(_release(n, "CD")) for n in range(1, 101)]
        _, calls = _todays(fake, _observed())
        assert choose_release(_observed()).source == "recordings"
        assert fake.calls == [("album_first", ALBUM), *calls]

    @pytest.mark.parametrize("blank", ["title", "album", "duration", "track_number"])
    def test_partly_tagged_files_are_searched_as_today(
        self, musicbrainz: Callable[..., FakeMusicBrainz], blank: str
    ) -> None:
        fake = musicbrainz([_release(1, "CD")])
        empty: Any = {"duration": 0.0, "track_number": 0}.get(blank, "")
        tracks = _observed()
        tracks[-1] = dataclasses.replace(tracks[-1], **{blank: empty})
        before, calls = _todays(fake, tracks)
        assert choose_release(tracks) == before and fake.calls == calls

    def test_bare_tuples_are_searched_as_today(
        self, musicbrainz: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = musicbrainz([_release(1, "CD")])
        choose_release([(ARTIST, t, ALBUM) for t in TITLES])
        assert _kinds(fake) == {"search": len(LENGTHS_S), "get": 1}


class TestFailures:
    @pytest.mark.parametrize(
        "error", [tagger.LookupUnavailableError, tagger.LookupRefusedError]
    )
    def test_a_failed_album_search_is_a_failed_lookup(
        self,
        musicbrainz: Callable[..., FakeMusicBrainz],
        error: type[tagger.TaggingError],
    ) -> None:
        # Not a reason to ask once per track: a busy server would be asked
        # ten times more, and another release might be chosen.
        fake = musicbrainz([_release(1, "CD")])

        def fail(_album: str) -> list[dict[str, Any]]:
            raise error("busy")

        fake.album_first = fail
        with pytest.raises(error):
            choose_release(_observed())
        assert fake.calls == [("album_first", ALBUM)]

    def test_a_failed_lookup_is_a_failed_lookup(
        self, musicbrainz: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = musicbrainz([_release(1, "CD")])
        fake.refused = {_mbid(1)}
        with pytest.raises(tagger.LookupRefusedError):
            choose_release(_observed())
        assert _kinds(fake) == {"album_first": 1, "get": 1}


def test_an_album_by_various_artists_is_searched_as_today(
    musicbrainz: Callable[..., FakeMusicBrainz],
) -> None:
    fake = musicbrainz([_release(1, "CD")])
    tracks = [
        dataclasses.replace(t, album_artist="Various Artists") for t in _observed()
    ]
    choose_release(tracks)
    assert "album_first" not in _kinds(fake)
