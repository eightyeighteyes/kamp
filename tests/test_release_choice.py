"""KAMP-76: tier 1 of the MusicBrainz lookup chooses by evidence.

MusicBrainz is a fake ``tagger._mb_call`` that answers from an in-test
catalogue rendered by the harness stand-in and parsed by musicbrainzngs, so
every response has the real shape. Nothing reaches the network: anything
the fake does not know raises.
"""

from __future__ import annotations

import dataclasses
import logging
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence
from unittest.mock import MagicMock, patch

import musicbrainzngs
import musicbrainzngs.mbxml as mbxml
import mutagen.id3 as id3
import pytest

from kamp_core.release_scoring import ObservedTrack
from kamp_daemon import tagger
from kamp_daemon.ext.builtin.musicbrainz import KampMusicBrainzTagger
from kamp_daemon.ext.context import KampGround, PlaybackSnapshot
from kamp_daemon.ext.types import TrackMetadata
from kamp_daemon.tagger import (
    ReleaseInfo,
    TaggingError,
    TrackInfo,
    choose_release,
    lookup_release_from_tracks,
    read_track_metadata_from_file,
)
from scripts.harness.tagcompare.reader import write_silent_mp3
from scripts.harness.tagcompare.standin import Catalogue
from tests.mb_stubs import stub_choose

TITLES = ["Alpha", "Bravo Charlie", "Delta", "Echo Foxtrot", "Golf"]
LENGTHS_S = [201, 187, 240, 305, 222]
ARTIST = "Edition Ensemble"
ALBUM = "Pressing Matters"


def _mbid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def _release(
    n: int,
    fmt: str,
    *,
    date: str = "2019-03-01",
    extra: int = 0,
    shift_s: int = 0,
) -> dict[str, Any]:
    tracks = [
        {
            "number": str(i),
            "title": t,
            "length": (s + shift_s) * 1000,
            # Editions share recordings, as on MusicBrainz.
            "recording_id": _mbid(7000 + i),
        }
        for i, (t, s) in enumerate(zip(TITLES, LENGTHS_S), start=1)
    ]
    tracks += [
        {
            "number": str(len(TITLES) + k),
            "title": f"Bonus {k}",
            "length": 100000,
            "recording_id": _mbid(7100 + k),
        }
        for k in range(1, extra + 1)
    ]
    return {
        "id": _mbid(n),
        "title": ALBUM,
        "artist_credit": [
            {"name": ARTIST, "artist_id": _mbid(9000), "sort_name": ARTIST}
        ],
        "date": date,
        "country": "XE",
        "status": "Official",
        "release_group": {"id": _mbid(8000), "primary_type": "Album"},
        "media": [{"position": 1, "format": fmt, "tracks": tracks}],
    }


class FakeMusicBrainz:
    """``_mb_call`` answering from a stand-in catalogue; records each call."""

    def __init__(
        self, releases: Sequence[dict[str, Any]], ghosts: Sequence[str] = ()
    ) -> None:
        self.catalogue = Catalogue.of(releases, ghosts)
        self.calls: list[tuple[str, str]] = []
        self.search_override: Callable[[str], dict[str, Any]] | None = None
        #: KAMP-894: the album-first search finds nothing unless a test says
        #: otherwise, so the tests of the per-track path still reach it.
        self.album_first: Callable[[str], list[dict[str, Any]]] = lambda _a: []
        #: A merged MBID answers as its target, as MusicBrainz redirects.
        self.aliases: dict[str, str] = {}
        #: Ids answered as _mb_call answers a 400 (LookupRefusedError, no
        #: retry).
        self.refused: set[str] = set()

    def __call__(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if fn is musicbrainzngs.search_recordings:
            title = str(kwargs["recording"])
            self.calls.append(("search", title))
            if self.search_override is not None:
                return self.search_override(title)
            body = self.catalogue.search_recordings_xml(f"recording:({title.lower()})")
            return mbxml.parse_message(body)
        if fn is musicbrainzngs.search_releases:
            # Tier 2 (KAMP-861): the stand-in's exact-title release search.
            album, artist = str(kwargs["release"]), str(kwargs["artist"])
            if kwargs["limit"] == tagger._ALBUM_FIRST_LIMIT:
                self.calls.append(("album_first", album))
                return {"release-list": self.album_first(album)}
            self.calls.append(("search_releases", album))
            query = f"release:({album.lower()}) artist:({artist.lower()})"
            return mbxml.parse_message(self.catalogue.search_releases_xml(query))
        if fn is musicbrainzngs.get_release_by_id:
            mbid = str(args[0])
            self.calls.append(("get", mbid))
            if mbid in self.refused:
                raise tagger.LookupRefusedError(
                    "MusicBrainz refused the request (HTTP 400)"
                )
            xml = self.catalogue.release_xml(self.aliases.get(mbid, mbid))
            if xml is None:
                raise tagger.ReleaseNotFoundError(mbid)
            return mbxml.parse_message(xml)
        raise AssertionError(f"unexpected MusicBrainz call {fn!r}")

    @property
    def gets(self) -> list[str]:
        return [m for kind, m in self.calls if kind == "get"]


@pytest.fixture
def fake_mb() -> Iterator[Callable[[Sequence[dict[str, Any]]], FakeMusicBrainz]]:
    made: list[FakeMusicBrainz] = []

    def make(
        releases: Sequence[dict[str, Any]], ghosts: Sequence[str] = ()
    ) -> FakeMusicBrainz:
        fake = FakeMusicBrainz(releases, ghosts)
        made.append(fake)
        return fake

    with patch.object(
        tagger, "_mb_call", side_effect=lambda *a, **k: made[-1](*a, **k)
    ):
        yield make


def _observed(lengths: Sequence[float] = LENGTHS_S) -> list[ObservedTrack]:
    return [
        ObservedTrack(
            title=t,
            artist=ARTIST,
            album=ALBUM,
            album_artist=ARTIST,
            track_number=i,
            duration=float(lengths[i - 1]),
        )
        for i, t in enumerate(TITLES, start=1)
    ]


# ------------------------------------------------------------ duration hints


class TestDurationHint:
    def test_an_mp3_with_real_frames_reports_its_length(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "01.mp3"
        write_silent_mp3(mp3, 5000)
        id3.ID3().save(str(mp3))
        assert read_track_metadata_from_file(mp3).duration == pytest.approx(
            5.0, abs=0.1
        )

    def test_an_mp3_without_audio_frames_is_unknown(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "01.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)
        tags = id3.ID3()
        tags.add(id3.TIT2(encoding=3, text=["Title"]))
        tags.save(str(mp3))
        tm = read_track_metadata_from_file(mp3)
        assert tm.duration == 0.0 and tm.title == "Title"

    @pytest.mark.parametrize(
        ("name", "target"),
        [
            ("t.m4a", "kamp_daemon.tagger.mutagen.mp4.MP4"),
            ("t.flac", "kamp_daemon.tagger.mutagen.flac.FLAC"),
            ("t.ogg", "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis"),
        ],
    )
    def test_other_formats_report_the_stream_length(
        self, tmp_path: Path, name: str, target: str
    ) -> None:
        f = tmp_path / name
        f.write_bytes(b"\x00" * 32)
        audio = MagicMock()
        audio.tags = {}
        audio.info.length = 187.25
        with patch(target, return_value=audio):
            assert read_track_metadata_from_file(f).duration == 187.25

    def test_a_length_that_is_not_a_number_is_unknown(self, tmp_path: Path) -> None:
        f = tmp_path / "t.flac"
        f.write_bytes(b"\x00" * 32)
        audio = MagicMock()  # info.length is a MagicMock, not a number
        audio.tags = {}
        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=audio):
            assert read_track_metadata_from_file(f).duration == 0.0

    def test_the_extension_passes_lengths_discs_and_numbers_to_the_lookup(
        self,
    ) -> None:
        hints = [
            TrackMetadata(
                title=t,
                artist=ARTIST,
                album=ALBUM,
                album_artist=ARTIST,
                release_date="",
                track_number=i,
                mbid="",
                disc_number=1,
                duration=float(LENGTHS_S[i - 1]),
            )
            for i, t in enumerate(TITLES, start=1)
        ]
        release = ReleaseInfo(
            mbid="r",
            release_group_mbid="rg",
            title=ALBUM,
            artist=ARTIST,
            album_artist=ARTIST,
            release_date="",
            tracks={"1-1": TrackInfo(number=1, disc=1, title="Alpha")},
        )
        seen: list[Any] = []

        def lookup(tracks: Any) -> ReleaseInfo:
            seen.append(list(tracks))
            return release

        ctx = KampGround(playback=PlaybackSnapshot(), library_tracks=[])
        with stub_choose(side_effect=lookup):
            KampMusicBrainzTagger(ctx).tag_release(hints)
        assert seen[0] == [
            ObservedTrack(
                title=t,
                artist=ARTIST,
                album=ALBUM,
                album_artist=ARTIST,
                track_number=i,
                disc_number=1,
                duration=float(LENGTHS_S[i - 1]),
            )
            for i, t in enumerate(TITLES, start=1)
        ]

    def test_the_hint_keeps_its_length_through_a_position_repair(self) -> None:
        hint = TrackMetadata("t", "a", "b", "a", "", 0, "", duration=12.5)
        assert dataclasses.replace(hint, track_number=3).duration == 12.5


# ------------------------------------------------------------ tier 1


class TestTierOneChoosesByEvidence:
    def test_a_cd_beats_the_digital_edition_the_vote_order_would_pick(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        # Every edition shares the recordings, so votes tie 5:5:5, and the
        # digital edition is listed first (lowest MBID).
        fake_mb(
            [
                _release(1, "Digital Media"),
                _release(2, "CD"),
                _release(3, '12" Vinyl', date="2019-05-01"),
            ]
        )
        release = lookup_release_from_tracks(_observed())
        assert release.mbid == _mbid(2)

    def test_the_choice_carries_the_ranking_and_runner_up(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake_mb([_release(1, "Digital Media"), _release(2, "CD")])
        choice = choose_release(_observed())
        assert choice.release.mbid == _mbid(2)
        assert choice.ranking is not None
        assert [c.mbid for c in choice.ranking.ranked] == [_mbid(2), _mbid(1)]
        assert choice.ranking.close_runner_up  # identical evidence

    def test_the_edition_with_the_right_track_count_wins(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake_mb([_release(1, "CD", extra=2), _release(2, "Digital Media")])
        assert lookup_release_from_tracks(_observed()).mbid == _mbid(2)

    def test_with_no_physical_edition_the_lengths_decide(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake_mb(
            [
                _release(1, "Digital Media", shift_s=20),
                _release(2, "Digital Media"),
            ]
        )
        assert lookup_release_from_tracks(_observed()).mbid == _mbid(2)

    def test_tuples_without_lengths_still_work(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake_mb([_release(1, "Digital Media"), _release(2, "CD")])
        release = lookup_release_from_tracks([(ARTIST, t, ALBUM) for t in TITLES])
        assert release.mbid == _mbid(2)

    def test_requests_are_the_searches_plus_at_most_max_candidates_lookups(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = fake_mb(
            [_release(n, "CD", date=f"20{10 + n}-01-01") for n in range(1, 8)]
        )
        lookup_release_from_tracks(_observed())
        searches = [m for kind, m in fake.calls if kind == "search"]
        assert len(searches) == len(TITLES)
        assert len(fake.gets) == tagger._MAX_MB_CANDIDATES

    def test_candidates_are_ranked_by_votes_then_earliest_date_then_mbid(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = fake_mb([_release(n, "CD") for n in range(1, 9)])

        def hits(title: str) -> dict[str, Any]:
            # Release 8 is on every track; the rest on one track each, with
            # dates that put 5 and 6 earliest and 2/3 tied on date.
            dates = {
                1: "2015",
                2: "2001-01-01",
                3: "2001-01-01",
                4: "2014",
                5: "1999-05-05",
                6: "1999-06-06",
                7: "",
            }
            rels = [{"id": _mbid(8), "date": "2020"}]
            if title == TITLES[0]:
                rels += [{"id": _mbid(n), "date": d} for n, d in dates.items()]
            return {"recording-list": [{"release-list": rels}]}

        fake.search_override = hits
        lookup_release_from_tracks(_observed())
        assert fake.gets == [_mbid(8), _mbid(5), _mbid(6), _mbid(2), _mbid(3)]

    def test_an_unparseable_or_missing_candidate_is_skipped(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = fake_mb([_release(2, "Digital Media")])

        def hits(_title: str) -> dict[str, Any]:
            # 1 is not in the catalogue (404); 2 exists.
            return {
                "recording-list": [
                    {"release-list": [{"id": _mbid(1)}, {"id": _mbid(2)}]}
                ]
            }

        fake.search_override = hits
        assert lookup_release_from_tracks(_observed()).mbid == _mbid(2)
        assert fake.gets == [_mbid(1), _mbid(2)]

    def test_when_no_candidate_hydrates_tier_two_is_used(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        # The only voted candidate (1) is gone; the album search finds 2.
        fake = fake_mb([_release(2, "CD")])
        fake.search_override = lambda _t: {
            "recording-list": [{"release-list": [{"id": _mbid(1)}]}]
        }
        choice = choose_release(_observed())
        assert choice.release.mbid == _mbid(2)
        assert choice.source == "album_search"
        assert ("search_releases", ALBUM) in fake.calls

    def test_no_votes_falls_back_to_tier_two_as_before(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = fake_mb([_release(2, "CD")])
        fake.search_override = lambda _t: {"recording-list": []}
        assert lookup_release_from_tracks(_observed()).mbid == _mbid(2)

    def test_no_tracks_is_an_error(self) -> None:
        with pytest.raises(TaggingError):
            lookup_release_from_tracks([])

    def test_the_choice_is_logged_for_the_harness_histogram(
        self,
        fake_mb: Callable[..., FakeMusicBrainz],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fake_mb([_release(1, "Digital Media"), _release(2, "CD")])
        with caplog.at_level(logging.INFO, logger="kamp_daemon.tagger"):
            lookup_release_from_tracks(_observed())
        lines = [r.getMessage() for r in caplog.records]
        assert any(
            m.startswith(f"Release scoring: chose {_mbid(2)} score=")
            and "margin=0.010" in m
            and "candidates=2" in m
            for m in lines
        ), lines

    def test_a_tier_one_choice_says_it_came_from_the_recordings(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake_mb([_release(1, "Digital Media"), _release(2, "CD")])
        choice = choose_release(_observed())
        assert choice.source == "recordings"
        assert choice.best_raw is not None and choice.best_raw["id"] == _mbid(2)


# ------------------------------------------------------------ tier 2 (KAMP-861)

#: Titles no recording search matches, so only the album search can find
#: the release (the harness's E13 control has the same shape).
UNLISTED = [f"Unlisted {n}" for n in range(1, len(TITLES) + 1)]


def _unlisted() -> list[ObservedTrack]:
    return [dataclasses.replace(t, title=u) for t, u in zip(_observed(), UNLISTED)]


class TestTierTwoIsRanked:
    def test_the_album_search_match_is_scored_as_one_candidate(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = fake_mb([_release(1, "CD")])
        choice = choose_release(_unlisted())
        assert choice.release.mbid == _mbid(1)
        assert choice.source == "album_search"
        # Before KAMP-861 tier 2 carried no ranking, which KAMP-839 reads
        # as "unranked" and always holds.
        assert choice.ranking is not None
        assert [c.mbid for c in choice.ranking.ranked] == [_mbid(1)]
        assert choice.ranking.margin is None
        assert not choice.ranking.close_runner_up
        expected_raw = mbxml.parse_message(fake.catalogue.release_xml(_mbid(1)))
        assert choice.best_raw == expected_raw["release"]

    def test_tier_two_requests_are_unchanged(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = fake_mb([_release(1, "CD"), _release(2, "Digital Media")])
        choose_release(_unlisted())
        assert [k for k, _ in fake.calls if k == "search_releases"] == [
            "search_releases"
        ]
        # The first usable release only (KAMP-856); ranking adds no lookup.
        assert fake.gets == [_mbid(1)]

    def test_the_log_line_names_the_path_last(
        self,
        fake_mb: Callable[..., FakeMusicBrainz],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fake_mb([_release(1, "CD")])
        with caplog.at_level(logging.INFO, logger="kamp_daemon.tagger"):
            choose_release(_unlisted())
        scored = [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith("Release scoring:")
        ]
        assert len(scored) == 1
        assert scored[0].endswith(" candidates=1 via=album_search")
        assert "margin=none" in scored[0]

    def test_the_tier_one_line_is_unchanged(
        self,
        fake_mb: Callable[..., FakeMusicBrainz],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fake_mb([_release(1, "Digital Media"), _release(2, "CD")])
        with caplog.at_level(logging.INFO, logger="kamp_daemon.tagger"):
            choose_release(_observed())
        scored = [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith("Release scoring:")
        ]
        assert scored and scored[0].endswith(" candidates=2 close-runner-up")

    def test_the_harness_regex_reads_a_suffixed_line(self) -> None:
        # The tag-compare child's regex is unanchored at the end, so a
        # ``via=`` suffix after ``close-runner-up`` must not hide the flag.
        from scripts.harness.tagcompare.child import _release_score

        line = (
            f"Release scoring: chose {_mbid(1)} score=0.958 margin=0.010"
            " candidates=2 close-runner-up via=album_search"
        )
        parsed = _release_score([line])
        assert parsed is not None
        assert parsed["close_runner_up"] is True
        assert parsed["candidates"] == 2


# ------------------------------------------------------- through the pipeline


def _drop_album(item: Path, titles: Sequence[str], *, mbid: str = "") -> None:
    """Fake MP3s (tests/CLAUDE.md) tagged with *titles*, optionally an MBID."""
    for i, title in enumerate(titles, start=1):
        path = item / f"{i:02d} - {title}.mp3"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xfb" * 64)
        tags = id3.ID3()
        tags.add(id3.TIT2(encoding=3, text=[title]))
        tags.add(id3.TPE1(encoding=3, text=[ARTIST]))
        tags.add(id3.TPE2(encoding=3, text=[ARTIST]))
        tags.add(id3.TALB(encoding=3, text=[ALBUM]))
        tags.add(id3.TRCK(encoding=3, text=[str(i)]))
        if mbid:
            tags.add(id3.TXXX(encoding=3, desc="MusicBrainz Album Id", text=[mbid]))
        tags.save(str(path))


def _import(tmp_path: Path, titles: Sequence[str], *, mbid: str = "") -> Path:
    """Run the real pipeline on one dropped album; returns the watch folder."""
    from kamp_daemon import pipeline_impl
    from kamp_daemon.config import (
        ArtworkConfig,
        Config,
        LibraryConfig,
        MusicBrainzConfig,
        PathsConfig,
    )

    watch, lib = tmp_path / "watch", tmp_path / "lib"
    _drop_album(watch / ALBUM, titles, mbid=mbid)
    lib.mkdir()
    config = Config(
        paths=PathsConfig(watch_folder=watch, library=lib),
        musicbrainz=MusicBrainzConfig(),
        artwork=ArtworkConfig(min_dimension=1000, max_bytes=5_000_000),
        library=LibraryConfig(
            path_template="{album_artist}/{album}/{track:02d} - {title}.{ext}"
        ),
    )
    # The Cover Art Archive is a network call, and artwork is not under test.
    with patch.object(pipeline_impl, "_fetch_and_embed_via_extension"):
        pipeline_impl.run(watch / ALBUM, config)
    return watch


class TestTierTwoSkipsAMissingSearchResult:
    def test_a_first_result_that_404s_imports_instead_of_quarantining(
        self, fake_mb: Callable[..., FakeMusicBrainz], tmp_path: Path
    ) -> None:
        # Red on main: the ghost's 404 escaped _first_usable_release and the
        # album went to errors/. Through the real pipeline, tagger and mover.
        ghost = _release(1, "CD")  # sorts first in the search; lookup 404s
        fake = fake_mb([ghost, _release(2, "CD")], ghosts=[_mbid(1)])
        watch = _import(tmp_path, UNLISTED)
        assert not (watch / "errors").exists()
        imported = sorted((tmp_path / "lib").rglob("*.mp3"))
        assert len(imported) == len(TITLES)
        album_ids = {
            str(id3.ID3(str(p)).get("TXXX:MusicBrainz Album Id")) for p in imported
        }
        assert album_ids == {_mbid(2)}
        assert fake.gets == [_mbid(1), _mbid(2)]


# ------------------------------------------------------- rank_by_mbid (KAMP-861)


class TestRankByMbid:
    def test_one_lookup_per_distinct_mbid_capped_at_the_candidate_limit(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = fake_mb([_release(n, "CD") for n in range(1, 8)])
        mbids = [_mbid(n) for n in (3, 3, 1, 2, 1, 4, 5, 6, 7)]
        choice = tagger.rank_by_mbid(_observed(), mbids)
        # First-seen order, duplicates dropped, at most _MAX_MB_CANDIDATES.
        assert fake.gets == [_mbid(n) for n in (3, 1, 2, 4, 5)]
        assert choice.ranking is not None and len(choice.ranking.ranked) == 5
        assert fake.calls == [("get", m) for m in fake.gets]  # no searches

    def test_a_single_mbid_is_ranked_as_the_mbid_source(
        self,
        fake_mb: Callable[..., FakeMusicBrainz],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fake_mb([_release(1, "CD")])
        with caplog.at_level(logging.INFO, logger="kamp_daemon.tagger"):
            choice = tagger.rank_by_mbid(_observed(), [_mbid(1)] * 5)
        assert choice.source == "mbid"
        assert choice.release.mbid == _mbid(1)
        assert choice.ranking is not None and choice.ranking.margin is None
        assert choice.best_raw is not None and choice.best_raw["id"] == _mbid(1)
        assert any(
            r.getMessage().startswith(f"Release scoring: chose {_mbid(1)} ")
            and r.getMessage().endswith(" candidates=1 via=mbid")
            for r in caplog.records
        )

    def test_a_missing_release_is_skipped(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = fake_mb([_release(2, "CD")])
        choice = tagger.rank_by_mbid(_observed(), [_mbid(1), _mbid(2)])
        assert choice.release.mbid == _mbid(2)
        assert fake.gets == [_mbid(1), _mbid(2)]

    def test_when_nothing_resolves_it_is_no_release_found(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake_mb([])
        with pytest.raises(TaggingError) as raised:
            tagger.rank_by_mbid(_observed(), [_mbid(1)])
        # Exactly NoReleaseFoundError, never ReleaseNotFoundError (KAMP-874).
        assert type(raised.value) is tagger.NoReleaseFoundError
        assert "none of the files' release MBIDs resolved" in str(raised.value)

    def test_a_refused_request_propagates(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = fake_mb([_release(1, "CD"), _release(2, "CD")])
        fake.refused = {_mbid(1)}
        with pytest.raises(TaggingError, match="HTTP 400"):
            tagger.rank_by_mbid(_observed(), [_mbid(1), _mbid(2)])
        assert fake.gets == [_mbid(1)]

    def test_merged_mbids_rank_their_target_once(
        self, fake_mb: Callable[..., FakeMusicBrainz]
    ) -> None:
        fake = fake_mb([_release(3, "CD")])
        fake.aliases = {_mbid(1): _mbid(3), _mbid(2): _mbid(3)}
        choice = tagger.rank_by_mbid(_observed(), [_mbid(1), _mbid(2)])
        assert choice.ranking is not None
        assert [c.mbid for c in choice.ranking.ranked] == [_mbid(3)]
        assert choice.release.mbid == _mbid(3)

    def test_no_mbids_is_an_error(self) -> None:
        with pytest.raises(TaggingError):
            tagger.rank_by_mbid(_observed(), ["", ""])

    def test_the_all_tagged_import_is_one_lookup_by_its_mbid(
        self, fake_mb: Callable[..., FakeMusicBrainz], tmp_path: Path
    ) -> None:
        # KAMP-862 wires rank_by_mbid into the pipeline: an all-MBID import
        # costs exactly one request (the claimed release), and no search.
        fake = fake_mb([_release(1, "CD")])
        watch = _import(tmp_path, TITLES, mbid=_mbid(1))
        assert fake.calls == [("get", _mbid(1))]
        assert not (watch / "errors").exists()
