"""Tests for kamp_daemon.tagger."""

import copy
import random
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import musicbrainzngs
import mutagen.id3 as id3
import mutagen.mp4
import pytest

from kamp_daemon import tagger
from kamp_daemon.ext.types import TrackMetadata
from kamp_daemon.tagger import (
    ReleaseInfo,
    ReleaseNotFoundError,
    TaggingError,
    TrackInfo,
    _lookup_release_by_acoustid,
    _lookup_release_by_recordings,
    _parse_release,
    _read_existing_metadata,
    _read_track_metadata,
    _search_release,
    _write_acoustid_id,
    _write_flac_tags,
    _write_m4a_tags,
    _write_ogg_tags,
    _write_tags,
    is_tagged,
    lookup_release_by_mbid,
    read_release_mbids,
    read_track_metadata_from_file,
    search_release_candidates,
    tag_directory,
    write_sale_item_id,
    write_tags_from_track_metadata,
)
from kamp_core.library import _read_mp3_tags

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

SAMPLE_RELEASE: dict[str, Any] = {
    "release-list": [
        {
            "id": "abc-123",
            "title": "Great Album",
            "date": "2020-04-01",
            "ext:score": "100",
            "artist-credit": [{"artist": {"name": "Cool Artist"}}],
            "medium-list": [
                {
                    "position": "1",
                    "track-list": [
                        {
                            "number": "1",
                            "position": "1",
                            "recording": {"title": "First Track"},
                        },
                        {
                            "number": "2",
                            "position": "2",
                            "recording": {"title": "Second Track"},
                        },
                    ],
                }
            ],
        }
    ]
}

# Full release detail returned by get_release_by_id — includes all extended fields.
SAMPLE_RELEASE_DETAIL: dict[str, Any] = {
    "release": {
        "id": "abc-123",
        "title": "Great Album",
        "date": "2020-04-01",
        "status": "Official",
        "country": "US",
        "barcode": "123456789",
        "asin": "B08XYZ",
        "text-representation": {"script": "Latn"},
        "artist-credit": [
            {
                "name": "Cool Artist",
                "artist": {
                    "id": "artist-mbid-1",
                    "name": "Cool Artist",
                    "sort-name": "Artist, Cool",
                },
            }
        ],
        "release-group": {
            "id": "rg-456",
            "primary-type": "Album",
            "first-release-date": "2020-04-01",
        },
        "label-info-list": [
            {
                "label": {"name": "Great Label"},
                "catalog-number": "GRL-001",
            }
        ],
        "medium-list": [
            {
                "position": "1",
                "track-list": [
                    {
                        "number": "1",
                        "position": "1",
                        "recording": {"id": "rec-111", "title": "First Track"},
                    },
                    {
                        "number": "2",
                        "position": "2",
                        "recording": {"id": "rec-222", "title": "Second Track"},
                    },
                ],
            }
        ],
    }
}


def _make_mp3(
    path: Path,
    artist: str = "Old Artist",
    album: str = "Old Album",
    track: int = 1,
    title: str = "",
) -> None:
    """Write a minimal ID3-tagged MP3 stub."""
    tags = id3.ID3()
    tags["TPE1"] = id3.TPE1(encoding=3, text=artist)
    tags["TALB"] = id3.TALB(encoding=3, text=album)
    tags["TRCK"] = id3.TRCK(encoding=3, text=str(track))
    if title:
        tags["TIT2"] = id3.TIT2(encoding=3, text=title)
    # Write tags to a file that looks like an MP3 (just needs the tag header)
    path.write_bytes(b"\xff\xfb" * 64)  # minimal fake MP3 frame
    tags.save(str(path))


def _make_m4a(
    path: Path, artist: str = "Old Artist", album: str = "Old Album", track: int = 1
) -> None:
    """Write a minimal M4A stub — we can't easily make a real one, so mock mutagen."""
    path.write_bytes(b"\x00" * 32)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestTagDirectory:
    def test_raises_on_no_audio_files(self, tmp_path: Path) -> None:
        with pytest.raises(TaggingError, match="No audio files found"):
            tag_directory(tmp_path, [])

    def test_raises_when_musicbrainz_fails(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3)

        with patch.object(
            musicbrainzngs,
            "search_releases",
            side_effect=musicbrainzngs.WebServiceError("network error"),
        ):
            with patch("kamp_daemon.tagger.time.sleep"):
                with pytest.raises(TaggingError, match="after 3 retries"):
                    tag_directory(tmp_path, [mp3])

    def test_raises_when_no_results(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3)

        with patch("musicbrainzngs.search_releases", return_value={"release-list": []}):
            with pytest.raises(TaggingError, match="No parseable MusicBrainz release"):
                tag_directory(tmp_path, [mp3])

    def test_mp3_tags_written(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3, track=1)

        with patch("musicbrainzngs.search_releases", return_value=SAMPLE_RELEASE):
            with patch(
                "musicbrainzngs.get_release_by_id", return_value=SAMPLE_RELEASE_DETAIL
            ):
                release = tag_directory(tmp_path, [mp3])

        assert release.mbid == "abc-123"
        assert release.release_group_mbid == "rg-456"
        assert release.title == "Great Album"
        assert release.release_date == "2020-04-01"

        tags = id3.ID3(str(mp3))
        assert str(tags["TALB"]) == "Great Album"
        assert str(tags["TPE1"]) == "Cool Artist"
        assert str(tags["TDRC"]) == "2020-04-01"
        assert str(tags["TXXX:MusicBrainz Album Id"]) == "abc-123"
        # Extended tags
        assert str(tags["TSOP"]) == "Artist, Cool"
        assert str(tags["TXXX:MusicBrainz Artist Id"]) == "artist-mbid-1"
        assert str(tags["TXXX:MusicBrainz Release Group Id"]) == "rg-456"
        assert str(tags["TXXX:MusicBrainz Album Type"]) == "Album"
        assert str(tags["TXXX:MusicBrainz Album Status"]) == "Official"
        assert str(tags["TXXX:MusicBrainz Album Release Country"]) == "US"
        assert str(tags["TPUB"]) == "Great Label"
        assert str(tags["TXXX:CATALOGNUMBER"]) == "GRL-001"
        assert str(tags["TXXX:BARCODE"]) == "123456789"
        assert str(tags["TDOR"]) == "2020-04-01"
        assert str(tags["TRCK"]) == "1/2"
        # Picard's frame for the recording id (KAMP-860).
        assert tags["UFID:http://musicbrainz.org"].data == b"rec-111"

    def test_selects_highest_score(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3)

        multi_result: dict[str, Any] = {
            "release-list": [
                {
                    "id": "low",
                    "title": "Low Score",
                    "date": "",
                    "ext:score": "50",
                    "artist-credit": [{"artist": {"name": "A"}}],
                    "medium-list": [],
                },
                {
                    "id": "high",
                    "title": "High Score",
                    "date": "2021",
                    "ext:score": "99",
                    "artist-credit": [{"artist": {"name": "B"}}],
                    "medium-list": [],
                },
            ]
        }

        with patch("musicbrainzngs.search_releases", return_value=multi_result):
            with patch(
                "musicbrainzngs.get_release_by_id", return_value=SAMPLE_RELEASE_DETAIL
            ) as mock_get:
                tag_directory(tmp_path, [mp3])

        # The highest-scoring MBID ("high") must be fetched first.
        # Candidates are fetched in score order until one parses (KAMP-856),
        # so the first call is the highest-scoring one.
        assert mock_get.call_args_list[0][0][0] == "high"

    def test_tie_breaks_by_earliest_date(self, tmp_path: Path) -> None:
        """When scores are equal, the earlier-dated release is preferred over a
        later vinyl reissue."""
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3)

        tied_result: dict[str, Any] = {
            "release-list": [
                {
                    "id": "vinyl-reissue",
                    "title": "Album",
                    "date": "2021-04-30",
                    "ext:score": "100",
                    "artist-credit": [{"artist": {"name": "Artist"}}],
                },
                {
                    "id": "original",
                    "title": "Album",
                    "date": "2020-03-27",
                    "ext:score": "100",
                    "artist-credit": [{"artist": {"name": "Artist"}}],
                },
            ]
        }

        with patch("musicbrainzngs.search_releases", return_value=tied_result):
            with patch(
                "musicbrainzngs.get_release_by_id", return_value=SAMPLE_RELEASE_DETAIL
            ) as mock_get:
                tag_directory(tmp_path, [mp3])

        # Earlier-dated release must be tried first
        assert mock_get.call_args_list[0][0][0] == "original"

    def test_falls_back_to_next_candidate_on_parse_error(self, tmp_path: Path) -> None:
        """If the top candidate cannot be parsed (e.g. vinyl track numbers),
        the next candidate is tried automatically."""
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3, track=1)

        # First candidate has a vinyl track number ("A1") that fails int()
        vinyl_detail: dict[str, Any] = {
            "release": {
                "id": "vinyl-id",
                "title": "Album",
                "date": "2021-04-30",
                "status": "Official",
                "country": "US",
                "barcode": "",
                "asin": "",
                "text-representation": {},
                "artist-credit": [
                    {"artist": {"id": "a1", "name": "Artist", "sort-name": "Artist"}}
                ],
                "release-group": {
                    "id": "rg-1",
                    "primary-type": "Album",
                    "first-release-date": "",
                },
                "label-info-list": [],
                "medium-list": [
                    {
                        "position": "1",
                        "track-list": [
                            {
                                "number": "A1",
                                "position": "1",
                                "recording": {"id": "rec-111", "title": "Track One"},
                            }
                        ],
                    }
                ],
            }
        }

        def _get_release(mbid: str, **_kwargs: Any) -> dict[str, Any]:
            if mbid == "vinyl-id":
                return vinyl_detail
            return SAMPLE_RELEASE_DETAIL

        two_candidates: dict[str, Any] = {
            "release-list": [
                {
                    "id": "vinyl-id",
                    "date": "2021",
                    "ext:score": "100",
                    "artist-credit": [{"artist": {"name": "Artist"}}],
                },
                {
                    "id": "abc-123",
                    "date": "2020",
                    "ext:score": "100",
                    "artist-credit": [{"artist": {"name": "Artist"}}],
                },
            ]
        }

        with patch("musicbrainzngs.search_releases", return_value=two_candidates):
            with patch("musicbrainzngs.get_release_by_id", side_effect=_get_release):
                release = tag_directory(tmp_path, [mp3])

        assert release.mbid == "abc-123"


class TestParseReleaseVinyl:
    def test_non_numeric_track_number_uses_position(self) -> None:
        """Vinyl track numbers like 'A1' fall back to the medium position."""
        raw: dict[str, Any] = {
            "id": "vinyl-id",
            "title": "Album",
            "date": "2021",
            "status": "Official",
            "country": "US",
            "barcode": "",
            "asin": "",
            "text-representation": {},
            "artist-credit": [
                {"artist": {"id": "a1", "name": "Artist", "sort-name": "Artist"}}
            ],
            "release-group": {
                "id": "rg-1",
                "primary-type": "Album",
                "first-release-date": "",
            },
            "label-info-list": [],
            "medium-list": [
                {
                    "position": "1",
                    "track-list": [
                        {
                            "number": "A1",
                            "position": "1",
                            "recording": {"id": "rec-1", "title": "Side A Track 1"},
                        },
                        {
                            "number": "A2",
                            "position": "2",
                            "recording": {"id": "rec-2", "title": "Side A Track 2"},
                        },
                    ],
                },
                {
                    "position": "2",
                    "track-list": [
                        {
                            "number": "B1",
                            "position": "1",
                            "recording": {"id": "rec-3", "title": "Side B Track 1"},
                        },
                    ],
                },
            ],
        }
        release = _parse_release(raw)

        # Non-numeric "A1" falls back to position=1 on disc 1
        assert "1-1" in release.tracks
        assert release.tracks["1-1"].title == "Side A Track 1"
        assert "1-2" in release.tracks
        assert "2-1" in release.tracks
        assert release.tracks["2-1"].title == "Side B Track 1"


class TestParseReleaseMultiArtist:
    def test_joinphrase_used_in_artist_string(self) -> None:
        """joinphrase connectors from MB artist-credit are preserved in the artist tag."""
        raw: dict[str, Any] = {
            "id": "multi-artist-id",
            "title": "Tirakat",
            "date": "2026-03-20",
            "status": "Official",
            "country": "XW",
            "barcode": "",
            "asin": "",
            "text-representation": {"script": "Latn"},
            # musicbrainzngs returns a flat list: name-credit dicts interleaved with
            # joinphrase strings (not nested inside the dict as in the raw API JSON).
            "artist-credit": [
                {
                    "name": "Ali",
                    "artist": {
                        "id": "00a3ced4-16f5-469e-a7b0-c73c2581a42c",
                        "name": "Ali",
                        "sort-name": "Ali",
                    },
                },
                " & ",
                {
                    "name": "Charif Megarbane",
                    "artist": {
                        "id": "bb18173b-25b4-443f-adcf-bcd74df831b5",
                        "name": "Charif Megarbane",
                        "sort-name": "Megarbane, Charif",
                    },
                },
            ],
            "release-group": {
                "id": "rg-multi",
                "primary-type": "Album",
                "first-release-date": "2026-03-20",
            },
            "label-info-list": [],
            "medium-list": [
                {
                    "position": "1",
                    "track-list": [
                        {
                            "number": "1",
                            "position": "1",
                            "recording": {"id": "rec-1", "title": "Silk End"},
                        }
                    ],
                }
            ],
        }
        release = _parse_release(raw)

        assert release.artist == "Ali & Charif Megarbane"
        assert release.album_artist == "Ali & Charif Megarbane"


# ---------------------------------------------------------------------------
# Per-track artist credit (KAMP-583)
# ---------------------------------------------------------------------------

# A compilation: the release is credited to "Various Artists" while each track
# carries its own artist-credit. Deliberately NOT SAMPLE_RELEASE_DETAIL — that
# fixture is shared by ~24 tests that assert TrackInfo equality, and giving its
# tracks an artist credit would flip TrackInfo.artist non-empty for all of them.
COMPILATION_RELEASE_DETAIL: dict[str, Any] = {
    "release": {
        "id": "comp-1",
        "title": "A Compilation",
        "date": "1999-01-01",
        "artist-credit": [{"name": "Various Artists"}],
        "release-group": {"id": "rg-comp", "primary-type": "Album"},
        "medium-list": [
            {
                "position": "1",
                "track-list": [
                    # Track-level credit: what is printed on THIS release.
                    {
                        "number": "1",
                        "position": "1",
                        "artist-credit": [{"name": "First Act"}],
                        "recording": {"id": "rec-1", "title": "First Track"},
                    },
                    # Multi-artist credit with a joinphrase.
                    {
                        "number": "2",
                        "position": "2",
                        "artist-credit": [
                            {"name": "Ali"},
                            " & ",
                            {"name": "Charif Megarbane"},
                        ],
                        "recording": {"id": "rec-2", "title": "Second Track"},
                    },
                    # No `name` key — only the nested artist.name (the shape the
                    # existing SAMPLE_RELEASE fixture uses).
                    {
                        "number": "3",
                        "position": "3",
                        "artist-credit": [{"artist": {"name": "Nested Only"}}],
                        "recording": {"id": "rec-3", "title": "Third Track"},
                    },
                    # No artist credit at all → empty, never a crash.
                    {
                        "number": "4",
                        "position": "4",
                        "recording": {"id": "rec-4", "title": "Fourth Track"},
                    },
                ],
            }
        ],
    }
}


class TestParseReleaseTrackArtist:
    def _tracks(self) -> dict[str, TrackInfo]:
        return _parse_release(COMPILATION_RELEASE_DETAIL["release"]).tracks

    def test_track_level_credit_is_parsed(self) -> None:
        assert self._tracks()["1-1"].artist == "First Act"

    def test_multi_artist_joinphrase_is_flattened(self) -> None:
        assert self._tracks()["1-2"].artist == "Ali & Charif Megarbane"

    def test_credit_without_name_key_uses_nested_artist_name(self) -> None:
        assert self._tracks()["1-3"].artist == "Nested Only"

    def test_missing_credit_is_empty_string(self) -> None:
        assert self._tracks()["1-4"].artist == ""

    def test_trailing_joinphrase_is_stripped(self) -> None:
        """A dangling joinphrase (MB emits e.g. 'A feat. ') must not leave
        trailing whitespace on the artist string."""
        raw = {
            "id": "r1",
            "title": "T",
            "artist-credit": [{"name": "AA"}],
            "medium-list": [
                {
                    "position": "1",
                    "track-list": [
                        {
                            "number": "1",
                            "position": "1",
                            "artist-credit": [{"name": "Solo Act"}, " & "],
                            "recording": {"id": "rec-1", "title": "T1"},
                        }
                    ],
                }
            ],
        }
        assert _parse_release(raw).tracks["1-1"].artist == "Solo Act &"

    def test_album_artist_parse_is_unaffected(self) -> None:
        """Track credits must not disturb the release-level artist parse."""
        release = _parse_release(COMPILATION_RELEASE_DETAIL["release"])
        assert release.album_artist == "Various Artists"

    def test_release_without_track_credits_leaves_artist_empty(self) -> None:
        """A body without track credits (an old cache, or a lookup without
        the artist-credits include) parses fine and carries no track artist,
        which the writer reads as unknown (KAMP-866)."""
        release = _parse_release(SAMPLE_RELEASE_DETAIL["release"])
        assert all(t.artist == "" for t in release.tracks.values())


class TestMusicBrainzIncludes:
    """KAMP-866: every release lookup asks for the same includes, credits
    included. A track's artist comes only from its own credit, so a path
    that dropped ``artist-credits`` would silently write no artist; one
    shared constant means no path can drift (the KAMP-583 coupling)."""

    def _lookups(self) -> dict[str, list[Any]]:
        """Run every release-lookup path once; the includes each one sent."""
        seen: dict[str, list[Any]] = {}
        current = [""]

        def fake_mb_call(fn: Any, *args: Any, **kwargs: Any) -> Any:
            name = getattr(fn, "__name__", "")
            if name == "get_release_by_id":
                seen.setdefault(current[0], []).append(kwargs.get("includes"))
                return copy.deepcopy(SAMPLE_RELEASE_DETAIL)
            if name == "search_recordings":
                return {"recording-list": [{"release-list": [{"id": "rel-x"}]}]}
            if name == "get_recording_by_id":
                return {"recording": {"release-list": [{"id": "rel-x"}]}}
            raise AssertionError(f"unexpected MusicBrainz call {name}")

        paths: dict[str, Any] = {
            "_hydrate": lambda: tagger._hydrate(["rel-x"]),
            "rank_by_mbid": lambda: tagger.rank_by_mbid(
                [("Artist", "Track One", "Album")], ["rel-x"]
            ),
            "_first_usable_release": lambda: tagger._first_usable_release(
                "Artist", "Album"
            ),
            "_lookup_release_by_recordings": (
                lambda: tagger._lookup_release_by_recordings([Path("a.mp3")])
            ),
            "_lookup_release_by_acoustid": (
                lambda: tagger._lookup_release_by_acoustid([Path("a.mp3")])
            ),
            "lookup_release_by_mbid": lambda: lookup_release_by_mbid("rel-x"),
        }
        with (
            patch.object(tagger, "_mb_call", fake_mb_call),
            patch.object(
                tagger,
                "_search_release_candidates_raw",
                return_value=[{"id": "rel-x"}],
            ),
            patch.object(
                tagger,
                "_read_track_metadata",
                return_value=("Artist", "Track One", "Album"),
            ),
            patch("kamp_daemon.acoustid.fingerprint_file", return_value=(1, "fp")),
            patch(
                "kamp_daemon.acoustid.lookup_matches",
                return_value=[("aid", ["rec-1"])],
            ),
        ):
            for name, call in paths.items():
                current[0] = name
                call()
        return seen

    def test_every_release_lookup_requests_artist_credits(self) -> None:
        seen = self._lookups()
        assert set(seen) == {
            "_hydrate",
            "rank_by_mbid",
            "_first_usable_release",
            "_lookup_release_by_recordings",
            "_lookup_release_by_acoustid",
            "lookup_release_by_mbid",
        }
        for name, includes in seen.items():
            assert includes, name
            for inc in includes:
                assert inc is not None and "artist-credits" in inc, name

    def test_every_release_lookup_shares_one_includes_list(self) -> None:
        for name, includes in self._lookups().items():
            assert all(inc == tagger._RELEASE_INCLUDES for inc in includes), name

    def test_the_includes_carry_what_the_picker_and_the_pipeline_read(self) -> None:
        """KAMP-844: the dialog's original date comes from the release
        group's first-release-date; KAMP-583/866: track credits; labels
        and release artists for the rest of _parse_release."""
        for inc in ("artists", "recordings", "release-groups", "labels"):
            assert inc in tagger._RELEASE_INCLUDES


class TestEditionSuffixRetry:
    def test_retries_with_cleaned_album_name(self, tmp_path: Path) -> None:
        """First search with "(Deluxe Edition)" returns nothing; retry with stripped
        name succeeds and tags are written."""
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3, album="Great Album (Deluxe Edition)", track=1)

        empty: dict[str, Any] = {"release-list": []}

        with patch(
            "musicbrainzngs.search_releases", side_effect=[empty, SAMPLE_RELEASE]
        ) as mock_search:
            with patch(
                "musicbrainzngs.get_release_by_id", return_value=SAMPLE_RELEASE_DETAIL
            ):
                release = tag_directory(tmp_path, [mp3])

        assert release.mbid == "abc-123"
        # First call used the full name; second used the stripped name
        assert mock_search.call_count == 2
        first_call_album = mock_search.call_args_list[0].kwargs["release"]
        second_call_album = mock_search.call_args_list[1].kwargs["release"]
        assert "Deluxe Edition" in first_call_album
        assert "Deluxe Edition" not in second_call_album

    def test_no_retry_when_album_has_no_suffix(self, tmp_path: Path) -> None:
        """Album names without an edition suffix do not trigger a second search."""
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3, album="Great Album", track=1)

        with patch(
            "musicbrainzngs.search_releases", return_value={"release-list": []}
        ) as mock_search:
            with pytest.raises(TaggingError):
                tag_directory(tmp_path, [mp3])

        assert mock_search.call_count == 1

    def test_raises_when_retry_also_finds_nothing(self, tmp_path: Path) -> None:
        """If both the original and cleaned name return no results, TaggingError is raised."""
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3, album="Obscure Album (Remastered)", track=1)

        empty: dict[str, Any] = {"release-list": []}

        with patch("musicbrainzngs.search_releases", return_value=empty):
            with pytest.raises(TaggingError, match="No parseable MusicBrainz release"):
                tag_directory(tmp_path, [mp3])


class TestReadExistingMetadata:
    def test_raises_when_no_tags_and_directory_not_artist_album(
        self, tmp_path: Path
    ) -> None:
        """No readable tags + directory name not 'Artist - Album' → TaggingError
        raised before any MusicBrainz call is made."""
        album_dir = tmp_path / "Psalm 69 The Way to Succeed"
        album_dir.mkdir()
        mp3 = album_dir / "01.mp3"
        # Write a valid MP3 with no artist or album tag
        mp3.write_bytes(b"\xff\xfb" * 64)
        id3.ID3().save(str(mp3))

        with patch("musicbrainzngs.search_releases") as mock_search:
            with pytest.raises(
                TaggingError, match="Could not determine artist or album"
            ):
                tag_directory(album_dir, [mp3])

        mock_search.assert_not_called()


class TestWriteM4aTags:
    """Unit tests for _write_m4a_tags with optional field coverage."""

    def _full_release(self) -> ReleaseInfo:
        return ReleaseInfo(
            mbid="rel-abc",
            release_group_mbid="rg-abc",
            title="Full Album",
            artist="Full Artist",
            album_artist="Full Album Artist",
            release_date="2023",
            tracks={
                "1-1": TrackInfo(
                    number=1,
                    disc=1,
                    title="Track One",
                    recording_mbid="rec-1",
                    total_tracks=5,
                )
            },
            artist_sort="Artist, Full",
            album_artist_sort="Album Artist, Full",
            artists=["Full Artist", "Featured Artist"],
            artist_mbids=["art-1", "art-2"],
            album_artist_mbid="aa-mbid",
            label="Test Label",
            catalog_number="CAT-001",
            barcode="012345678901",
            asin="B0EXAMPLE",
            release_type="Album",
            release_status="Official",
            release_country="US",
            original_date="2022-11-01",
            script="Latn",
            total_discs=2,
        )

    def test_writes_all_optional_fields(self, tmp_path: Path) -> None:
        """_write_m4a_tags writes all optional extended fields when they are set."""
        m4a = tmp_path / "track.m4a"
        m4a.write_bytes(b"\x00" * 32)
        tags: dict[str, object] = {}
        mock_audio = MagicMock()
        mock_audio.tags = tags

        track = TrackInfo(
            number=1, disc=1, title="Track One", recording_mbid="rec-1", total_tracks=5
        )
        with patch("kamp_daemon.tagger.mutagen.mp4.MP4", return_value=mock_audio):
            _write_m4a_tags(m4a, self._full_release(), track)

        assert tags["soar"] == ["Artist, Full"]
        assert tags["soaa"] == ["Album Artist, Full"]
        assert "----:com.apple.iTunes:ARTISTS" in tags
        assert "----:com.apple.iTunes:MusicBrainz Artist Id" in tags
        assert "----:com.apple.iTunes:MusicBrainz Album Artist Id" in tags
        assert "----:com.apple.iTunes:MusicBrainz Release Group Id" in tags
        assert "----:com.apple.iTunes:MusicBrainz Album Type" in tags
        assert "----:com.apple.iTunes:MusicBrainz Album Status" in tags
        assert "----:com.apple.iTunes:MusicBrainz Album Release Country" in tags
        assert "----:com.apple.iTunes:ORIGINALDATE" in tags
        assert "----:com.apple.iTunes:LABEL" in tags
        assert "----:com.apple.iTunes:CATALOGNUMBER" in tags
        assert "----:com.apple.iTunes:BARCODE" in tags
        assert "----:com.apple.iTunes:ASIN" in tags
        assert "----:com.apple.iTunes:SCRIPT" in tags
        assert "----:com.apple.iTunes:MusicBrainz Track Id" in tags

    def test_skips_empty_optional_fields(self, tmp_path: Path) -> None:
        """_write_m4a_tags skips optional fields when they are empty/falsy."""
        m4a = tmp_path / "track.m4a"
        m4a.write_bytes(b"\x00" * 32)
        tags: dict[str, object] = {}
        mock_audio = MagicMock()
        mock_audio.tags = tags

        # Minimal release — all optional fields left at their defaults (empty)
        minimal_release = ReleaseInfo(
            mbid="rel-min",
            release_group_mbid="",
            title="Minimal Album",
            artist="Min Artist",
            album_artist="Min Artist",
            release_date="2020",
            tracks={},
        )
        with patch("kamp_daemon.tagger.mutagen.mp4.MP4", return_value=mock_audio):
            _write_m4a_tags(m4a, minimal_release, track=None)

        assert "soar" not in tags
        assert "soaa" not in tags
        assert "----:com.apple.iTunes:ARTISTS" not in tags
        assert "----:com.apple.iTunes:MusicBrainz Release Group Id" not in tags
        assert "----:com.apple.iTunes:MusicBrainz Album Type" not in tags


class TestTagDirectoryM4a:
    def test_m4a_tags_written(self, tmp_path: Path) -> None:
        """MusicBrainz metadata is written to M4A tag fields."""
        m4a = tmp_path / "01.m4a"
        m4a.write_bytes(b"\x00" * 64)

        # Simulate an iTunes M4A that already has artist/album/track tags
        initial_tags: dict[str, Any] = {
            "\xa9ART": ["Old Artist"],
            "\xa9alb": ["Old Album"],
            "trkn": [(1, 0)],
        }
        mock_mp4 = MagicMock()
        mock_mp4.tags = initial_tags

        with patch("kamp_daemon.tagger.mutagen.mp4.MP4", return_value=mock_mp4):
            with patch("musicbrainzngs.search_releases", return_value=SAMPLE_RELEASE):
                with patch(
                    "musicbrainzngs.get_release_by_id",
                    return_value=SAMPLE_RELEASE_DETAIL,
                ):
                    release = tag_directory(tmp_path, [m4a])

        assert release.mbid == "abc-123"
        assert initial_tags["\xa9ART"] == ["Cool Artist"]
        assert initial_tags["\xa9alb"] == ["Great Album"]
        assert initial_tags["\xa9day"] == ["2020-04-01"]
        assert "----:com.apple.iTunes:MusicBrainz Album Id" in initial_tags
        mock_mp4.save.assert_called()


class TestRetry:
    def test_retries_on_web_service_error(self, tmp_path: Path) -> None:
        """_mb_call retries up to 3 times before raising TaggingError."""
        call_count = 0

        def flaky(*args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise musicbrainzngs.WebServiceError("503")
            return SAMPLE_RELEASE

        with patch.object(musicbrainzngs, "search_releases", side_effect=flaky):
            with patch(
                "musicbrainzngs.get_release_by_id", return_value=SAMPLE_RELEASE_DETAIL
            ):
                with patch("kamp_daemon.tagger.time.sleep"):
                    result = _search_release("Cool Artist", "Great Album")

        assert call_count == 3
        assert result.mbid == "abc-123"

    def test_raises_after_max_retries(self, tmp_path: Path) -> None:
        """TaggingError is raised when all retries are exhausted."""

        def always_fail(*args: Any, **kwargs: Any) -> None:
            raise musicbrainzngs.WebServiceError("503")

        with patch.object(musicbrainzngs, "search_releases", side_effect=always_fail):
            with patch("kamp_daemon.tagger.time.sleep"):
                with pytest.raises(TaggingError, match="after 3 retries"):
                    _search_release("Cool Artist", "Great Album")


def _http_error(code: int) -> Exception:
    return urllib.error.HTTPError(
        "http://mb.test/ws/2/x", code, "status", Message(), None
    )


def _detail(mbid: str) -> dict[str, Any]:
    """A parseable get_release_by_id answer for *mbid*."""
    detail = copy.deepcopy(SAMPLE_RELEASE_DETAIL)
    detail["release"]["id"] = mbid
    return detail


def _search_rows(*mbids: str) -> dict[str, Any]:
    return {
        "release-list": [
            {"id": m, "ext:score": str(100 - i), "date": "2020"}
            for i, m in enumerate(mbids)
        ]
    }


#: Real unparseable answers (KAMP-856 review F2: vinyl "A1" numbers parse).
_UNPARSEABLE: dict[str, Any] = {}  # no "release" key: KeyError in _parse


def _old_search_releases(artist: str, album: str) -> list[ReleaseInfo]:
    """Frozen copy of tagger._search_releases before KAMP-856 (the oracle)."""
    sorted_raw = tagger._search_release_candidates_raw(
        artist, album, tagger._MAX_MB_CANDIDATES
    )
    releases: list[ReleaseInfo] = []
    for candidate in sorted_raw:
        if len(releases) >= tagger._MAX_MB_CANDIDATES:
            break
        candidate_mbid: str = candidate["id"]
        detail = tagger._mb_call(
            musicbrainzngs.get_release_by_id,
            candidate_mbid,
            includes=tagger._RELEASE_INCLUDES,
        )
        try:
            releases.append(tagger._parse_release(detail["release"]))
        except (ValueError, KeyError):
            continue
    return releases


class TestAlbumSearchStopsAtFirstUsableRelease:
    """KAMP-856 cut A: tier 2 used only the first parseable release, but
    hydrated up to five. It now stops at the first one it can use."""

    def _run(
        self, rows: dict[str, Any], answers: dict[str, Any]
    ) -> tuple[ReleaseInfo, list[str], MagicMock]:
        def get(mbid: str, includes: list[str]) -> Any:
            answer = answers[mbid]
            if isinstance(answer, BaseException):
                raise answer
            return answer

        with (
            patch("musicbrainzngs.search_releases", return_value=rows) as search,
            patch("musicbrainzngs.get_release_by_id", side_effect=get) as mock_get,
            patch("kamp_daemon.tagger.time.sleep"),
        ):
            release = _search_release("Cool Artist", "Great Album")
        return release, [c.args[0] for c in mock_get.call_args_list], search

    def test_an_unparseable_first_release_is_skipped_and_the_second_used(
        self,
    ) -> None:
        rows = _search_rows("r1", "r2", "r3", "r4", "r5")
        answers = {"r1": _UNPARSEABLE, **{m: _detail(m) for m in rows_ids(rows)[1:]}}
        release, gets, search = self._run(rows, answers)
        assert release.mbid == "r2"
        assert gets == ["r1", "r2"]  # main hydrated all five
        # The search keeps its limit, so its cache key is unchanged.
        assert search.call_args.kwargs["limit"] == tagger._MAX_MB_CANDIDATES

    def test_a_failure_on_an_unused_later_candidate_no_longer_quarantines(
        self,
    ) -> None:
        # The one intended behaviour change: on main each of these escaped
        # from candidate 3 and the album was quarantined.
        failures: list[Exception] = [
            musicbrainzngs.ResponseError(cause=_http_error(404)),
            musicbrainzngs.ResponseError(cause=_http_error(400)),  # offline miss
            musicbrainzngs.NetworkError(cause=_http_error(503)),
        ]
        for failure in failures:
            rows = _search_rows("r1", "r2", "r3")
            answers = {"r1": _detail("r1"), "r2": _detail("r2"), "r3": failure}
            release, gets, _ = self._run(rows, answers)
            assert release.mbid == "r1" and gets == ["r1"], failure

    def test_a_later_search_row_without_an_id_no_longer_raises(self) -> None:
        rows = _search_rows("r1")
        rows["release-list"].append({"ext:score": "50"})  # no "id"
        release, gets, _ = self._run(rows, {"r1": _detail("r1")})
        assert release.mbid == "r1" and gets == ["r1"]

    # KAMP-861: a search can list a release whose lookup 404s (deleted or
    # merged since the index was built). Skipping it costs one lookup.

    def test_a_404_on_the_first_candidate_skips_to_the_second(self) -> None:
        rows = _search_rows("r1", "r2", "r3")
        answers: dict[str, Any] = {
            "r1": musicbrainzngs.ResponseError(cause=_http_error(404)),
            "r2": _detail("r2"),
            "r3": _detail("r3"),
        }
        release, gets, _ = self._run(rows, answers)
        assert release.mbid == "r2"
        assert gets == ["r1", "r2"]  # exactly one extra lookup per 404

    def test_every_candidate_404ing_is_a_plain_tagging_error(self) -> None:
        rows = _search_rows("r1", "r2")
        gone = musicbrainzngs.ResponseError(cause=_http_error(404))
        with pytest.raises(TaggingError) as raised:
            self._run(rows, {"r1": gone, "r2": gone})
        # Exactly NoReleaseFoundError: before KAMP-861 the first 404 escaped
        # as ReleaseNotFoundError (a sibling subclass), which a broad
        # isinstance can't tell apart (KAMP-874 named the type).
        assert type(raised.value) is tagger.NoReleaseFoundError
        assert "No parseable MusicBrainz release" in str(raised.value)

    def test_a_400_on_the_first_candidate_still_raises_at_once(self) -> None:
        rows = _search_rows("r1", "r2")

        def lookup(mbid: str, includes: list[str]) -> Any:
            if mbid == "r1":
                raise musicbrainzngs.ResponseError(cause=_http_error(400))
            return _detail(mbid)

        with (
            patch("musicbrainzngs.search_releases", return_value=rows),
            patch("musicbrainzngs.get_release_by_id", side_effect=lookup) as get,
            patch("kamp_daemon.tagger.time.sleep"),
        ):
            with pytest.raises(TaggingError) as raised:
                _search_release("Cool Artist", "Great Album")
        assert "HTTP 400" in str(raised.value)
        assert [c.args[0] for c in get.call_args_list] == ["r1"]  # 1 attempt

    def test_a_usable_first_candidate_costs_one_lookup(self) -> None:
        rows = _search_rows("r1", "r2")
        release, gets, _ = self._run(rows, {"r1": _detail("r1"), "r2": _detail("r2")})
        assert release.mbid == "r1" and gets == ["r1"]

    def test_no_parseable_release_still_raises_tagging_error(self) -> None:
        rows = _search_rows("r1", "r2")
        with pytest.raises(TaggingError, match="No parseable"):
            self._run(rows, {"r1": _UNPARSEABLE, "r2": _UNPARSEABLE})

    def test_it_chooses_what_the_old_hydrate_all_chose(self) -> None:
        # Seeded random catalogues of good and unparseable candidates (no
        # failures, so the old code never raised): the same release, and
        # lookups are the old ones up to the first good candidate.
        rng = random.Random(856)
        for _ in range(300):
            n = rng.randint(1, 5)
            mbids = [f"r{i}" for i in range(n)]
            good = {m for m in mbids if rng.random() < 0.5}
            answers = {m: _detail(m) if m in good else _UNPARSEABLE for m in mbids}
            rows = _search_rows(*mbids)

            def get(mbid: str, includes: list[str]) -> Any:
                return answers[mbid]

            with (
                patch("musicbrainzngs.search_releases", return_value=rows),
                patch("musicbrainzngs.get_release_by_id", side_effect=get) as old,
            ):
                expected = _old_search_releases("A", "B")
            old_gets = [c.args[0] for c in old.call_args_list]
            if not expected:
                with pytest.raises(TaggingError):
                    self._run(rows, answers)
                continue
            release, gets, _ = self._run(rows, answers)
            assert release == expected[0]
            assert gets == old_gets[: old_gets.index(release.mbid) + 1]


class TestLookupErrorTypes:
    """KAMP-874: each lookup failure has its own TaggingError subclass, so
    KAMP-862 can tell "no release" from "MusicBrainz said no" from "could
    not reach it" without parsing messages. Every one is still a
    TaggingError, so every existing handler catches the same failures."""

    def test_the_new_types_are_tagging_errors_but_not_release_not_found(
        self,
    ) -> None:
        for cls in (
            tagger.NoReleaseFoundError,
            tagger.LookupRefusedError,
            tagger.LookupUnavailableError,
        ):
            assert issubclass(cls, TaggingError)
            # _hydrate swallows ReleaseNotFoundError; a refusal it swallowed
            # would change which release is chosen.
            assert not issubclass(cls, ReleaseNotFoundError)
            assert not issubclass(ReleaseNotFoundError, cls)

    def test_rank_by_mbid_with_nothing_resolved_is_no_release_found(self) -> None:
        def gone(*args: Any, **kwargs: Any) -> Any:
            raise musicbrainzngs.ResponseError(cause=_http_error(404))

        with patch("musicbrainzngs.get_release_by_id", side_effect=gone):
            with pytest.raises(TaggingError) as raised:
                tagger.rank_by_mbid([("A", "T", "B")], ["m1"])
        assert type(raised.value) is tagger.NoReleaseFoundError
        assert str(raised.value) == "none of the files' release MBIDs resolved"

    def test_messages_are_unchanged(self) -> None:
        def refuse(*args: Any, **kwargs: Any) -> None:
            raise musicbrainzngs.ResponseError(cause=_http_error(400))

        with pytest.raises(tagger.LookupRefusedError) as raised:
            tagger._mb_call(refuse)
        assert str(raised.value).startswith(
            "MusicBrainz refused the request (HTTP 400): "
        )

        def busy(*args: Any, **kwargs: Any) -> None:
            raise musicbrainzngs.NetworkError(cause=_http_error(503))

        with patch("kamp_daemon.tagger.time.sleep"):
            with pytest.raises(tagger.LookupUnavailableError) as raised2:
                tagger._mb_call(busy)
        assert str(raised2.value).startswith(
            "MusicBrainz request failed after 3 retries: "
        )

    def test_no_tracks_stays_a_plain_tagging_error(self) -> None:
        # Unreachable from the pipeline; left untyped (KAMP-862 decides).
        with pytest.raises(TaggingError) as raised:
            tagger.choose_release([])
        assert type(raised.value) is TaggingError


def rows_ids(rows: dict[str, Any]) -> list[str]:
    return [r["id"] for r in rows["release-list"]]


class TestNoRetryOnDeterministicRefusal:
    """KAMP-856 cut B: a 400 (or 401) answers the same every time, so
    _mb_call no longer retries it; a 404 already wasn't, a 5xx still is."""

    def _call(self, exc: Exception) -> tuple[int, list[float], BaseException]:
        calls = 0

        def fail(*args: Any, **kwargs: Any) -> None:
            nonlocal calls
            calls += 1
            raise exc

        with patch("kamp_daemon.tagger.time.sleep") as sleep:
            with pytest.raises(Exception) as raised:
                tagger._mb_call(fail)
        return calls, [c.args[0] for c in sleep.call_args_list], raised.value

    def test_a_400_is_one_request_and_a_tagging_error(self) -> None:
        calls, sleeps, raised = self._call(
            musicbrainzngs.ResponseError(cause=_http_error(400))
        )
        assert calls == 1 and sleeps == []  # main made 4 calls, 7 s of back-off
        # Not ReleaseNotFoundError: _hydrate would swallow that and change
        # which release is chosen.
        assert type(raised) is tagger.LookupRefusedError
        assert "after 3 retries" not in str(raised) and "400" in str(raised)

    def test_a_401_is_not_retried(self) -> None:
        calls, _, raised = self._call(
            musicbrainzngs.AuthenticationError(cause=_http_error(401))
        )
        assert calls == 1 and type(raised) is tagger.LookupRefusedError

    def test_a_503_is_still_retried_with_backoff(self) -> None:
        calls, sleeps, raised = self._call(
            musicbrainzngs.NetworkError(cause=_http_error(503))
        )
        assert calls == 4 and sleeps == [1.0, 2.0, 4.0]
        assert "after 3 retries" in str(raised)
        assert type(raised) is tagger.LookupUnavailableError

    def test_a_429_rate_limit_is_still_retried(self) -> None:
        calls, _, _ = self._call(musicbrainzngs.NetworkError(cause=_http_error(429)))
        assert calls == 4

    def test_an_error_without_a_cause_is_still_retried(self) -> None:
        calls, _, _ = self._call(musicbrainzngs.WebServiceError("503"))
        assert calls == 4

    def test_a_persistent_503_costs_32_http_requests(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Amendment 6: musicbrainzngs retries a 5xx itself (8 tries), and
        # _mb_call wraps that 4 times. Pinned, not changed, by KAMP-856.
        import musicbrainzngs.musicbrainz as mbz

        opens: list[str] = []

        class Opener:
            def open(self, req: Any, body: Any = None) -> Any:
                opens.append(req.get_full_url())
                raise mbz.compat.HTTPError(
                    req.get_full_url(), 503, "busy", Message(), None
                )

        monkeypatch.setattr(mbz, "_useragent", "kamp-test/0 ( unit test )")
        monkeypatch.setattr(mbz, "hostname", "127.0.0.1:9")
        monkeypatch.setattr(mbz, "https", False)
        monkeypatch.setattr(mbz, "do_rate_limit", False)
        monkeypatch.setattr(mbz.compat, "build_opener", lambda *h: Opener())
        with patch("time.sleep"):
            with pytest.raises(TaggingError, match="after 3 retries"):
                tagger._mb_call(musicbrainzngs.get_release_by_id, "r1")
        assert len(opens) == 32


class TestReadExistingMetadataEdgeCases:
    def test_directory_name_heuristic_with_dash_format(self, tmp_path: Path) -> None:
        """'Artist - Album' directory name is used when the file has no tags."""
        album_dir = tmp_path / "Cool Artist - Great Album"
        album_dir.mkdir()
        mp3 = album_dir / "01.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)
        id3.ID3().save(str(mp3))

        artist, album = _read_existing_metadata(mp3)
        assert artist == "Cool Artist"
        assert album == "Great Album"

    def test_m4a_with_none_tags_falls_back(self, tmp_path: Path) -> None:
        """_read_existing_metadata handles M4A with tags=None by falling back."""
        album_dir = tmp_path / "Artist - Album"
        album_dir.mkdir()
        m4a = album_dir / "01.m4a"
        m4a.write_bytes(b"\x00" * 32)

        mock_mp4 = MagicMock()
        mock_mp4.tags = None

        with patch("kamp_daemon.tagger.mutagen.mp4.MP4", return_value=mock_mp4):
            artist, album = _read_existing_metadata(m4a)

        assert artist == "Artist"
        assert album == "Album"

    def test_read_exception_falls_back_to_directory(self, tmp_path: Path) -> None:
        """An exception during tag reading falls back to directory name heuristic."""
        album_dir = tmp_path / "Fallback Artist - Fallback Album"
        album_dir.mkdir()
        m4a = album_dir / "01.m4a"
        m4a.write_bytes(b"\x00" * 32)

        with patch(
            "kamp_daemon.tagger.mutagen.mp4.MP4", side_effect=Exception("corrupt")
        ):
            artist, album = _read_existing_metadata(m4a)

        assert artist == "Fallback Artist"
        assert album == "Fallback Album"


class TestWriteTagsEdgeCases:
    def _make_release(self) -> ReleaseInfo:
        return ReleaseInfo(
            mbid="mbid-1",
            release_group_mbid="rg-1",
            title="Album",
            artist="Artist",
            album_artist="Artist",
            release_date="2020",
            tracks={"1-1": TrackInfo(number=1, disc=1, title="Track One")},
        )

    def test_unsupported_format_logs_warning(self, tmp_path: Path) -> None:
        """_write_tags logs a warning for unsupported formats and does not raise."""
        wav = tmp_path / "track.wav"
        wav.write_bytes(b"RIFF")
        _write_tags(wav, self._make_release())  # must not raise

    def test_mp3_without_id3_header_gets_fresh_tags(self, tmp_path: Path) -> None:
        """_write_tags on an MP3 with no ID3 header creates a fresh tag set."""
        mp3 = tmp_path / "01.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)  # no ID3 header

        _write_tags(mp3, self._make_release())

        tags = id3.ID3(str(mp3))
        assert str(tags["TALB"]) == "Album"


class TestIsTagged:
    def test_mp3_with_mbid_returns_true(self, tmp_path: Path) -> None:
        """is_tagged returns True when the MP3 has a MusicBrainz Release Id frame."""
        mp3 = tmp_path / "01.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)
        tags = id3.ID3()
        tags["TXXX:MusicBrainz Release Id"] = id3.TXXX(
            encoding=3, desc="MusicBrainz Release Id", text="abc-123"
        )
        tags.save(str(mp3))

        assert is_tagged(mp3) is True

    def test_mp3_without_mbid_returns_false(self, tmp_path: Path) -> None:
        """is_tagged returns False when the MP3 has no MusicBrainz Release Id."""
        mp3 = tmp_path / "01.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)
        id3.ID3().save(str(mp3))

        assert is_tagged(mp3) is False

    def test_m4a_with_mbid_returns_true(self, tmp_path: Path) -> None:
        """is_tagged returns True when the M4A has a MusicBrainz Release Id tag."""
        m4a = tmp_path / "01.m4a"
        m4a.write_bytes(b"\x00" * 32)

        mock_mp4 = MagicMock()
        mock_mp4.tags = {"----:com.apple.iTunes:MusicBrainz Release Id": [b"abc-123"]}

        with patch("kamp_daemon.tagger.mutagen.mp4.MP4", return_value=mock_mp4):
            assert is_tagged(m4a) is True

    def test_m4a_without_mbid_returns_false(self, tmp_path: Path) -> None:
        """is_tagged returns False when the M4A has no MusicBrainz Release Id tag."""
        m4a = tmp_path / "01.m4a"
        m4a.write_bytes(b"\x00" * 32)

        mock_mp4 = MagicMock()
        mock_mp4.tags = {}

        with patch("kamp_daemon.tagger.mutagen.mp4.MP4", return_value=mock_mp4):
            assert is_tagged(m4a) is False

    def test_m4a_with_none_tags_returns_false(self, tmp_path: Path) -> None:
        """is_tagged returns False when M4A tags object is None."""
        m4a = tmp_path / "01.m4a"
        m4a.write_bytes(b"\x00" * 32)

        mock_mp4 = MagicMock()
        mock_mp4.tags = None

        with patch("kamp_daemon.tagger.mutagen.mp4.MP4", return_value=mock_mp4):
            assert is_tagged(m4a) is False

    def test_unsupported_format_returns_false(self, tmp_path: Path) -> None:
        """is_tagged returns False for unsupported file formats."""
        flac = tmp_path / "track.flac"
        flac.write_bytes(b"fLaC")

        assert is_tagged(flac) is False

    def test_read_error_returns_false(self, tmp_path: Path) -> None:
        """is_tagged returns False when reading the file raises an exception."""
        mp3 = tmp_path / "01.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)

        with patch("kamp_daemon.tagger.id3.ID3", side_effect=Exception("corrupt")):
            assert is_tagged(mp3) is False


class TestReadReleaseMbids:
    def test_mp3_returns_correct_mbids(self, tmp_path: Path) -> None:
        """read_release_mbids extracts both release and release-group IDs from MP3."""
        mp3 = tmp_path / "01.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)
        tags = id3.ID3()
        tags["TXXX:MusicBrainz Release Id"] = id3.TXXX(
            encoding=3, desc="MusicBrainz Release Id", text="rel-111"
        )
        tags["TXXX:MusicBrainz Release Group Id"] = id3.TXXX(
            encoding=3, desc="MusicBrainz Release Group Id", text="rg-222"
        )
        tags.save(str(mp3))

        rel, rg = read_release_mbids(mp3)
        assert rel == "rel-111"
        assert rg == "rg-222"

    def test_mp3_missing_frames_returns_empty_strings(self, tmp_path: Path) -> None:
        """read_release_mbids returns empty strings for MP3 with no MBID frames."""
        mp3 = tmp_path / "01.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)
        id3.ID3().save(str(mp3))

        rel, rg = read_release_mbids(mp3)
        assert rel == ""
        assert rg == ""

    def test_m4a_returns_correct_mbids(self, tmp_path: Path) -> None:
        """read_release_mbids extracts both MBIDs from M4A tags."""
        m4a = tmp_path / "01.m4a"
        m4a.write_bytes(b"\x00" * 32)

        mock_mp4 = MagicMock()
        mock_mp4.tags = {
            "----:com.apple.iTunes:MusicBrainz Release Id": [b"rel-111"],
            "----:com.apple.iTunes:MusicBrainz Release Group Id": [b"rg-222"],
        }

        with patch("kamp_daemon.tagger.mutagen.mp4.MP4", return_value=mock_mp4):
            rel, rg = read_release_mbids(m4a)

        assert rel == "rel-111"
        assert rg == "rg-222"

    def test_read_error_returns_empty_tuple(self, tmp_path: Path) -> None:
        """read_release_mbids returns ('', '') when reading raises an exception."""
        mp3 = tmp_path / "01.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)

        with patch("kamp_daemon.tagger.id3.ID3", side_effect=Exception("io error")):
            rel, rg = read_release_mbids(mp3)

        assert rel == ""
        assert rg == ""

    def test_flac_returns_correct_mbids(self, tmp_path: Path) -> None:
        """read_release_mbids extracts both MBIDs from FLAC Vorbis comments."""
        flac = tmp_path / "01.flac"
        flac.write_bytes(b"fLaC")

        mock_flac = MagicMock()
        mock_flac.tags = {
            "MUSICBRAINZ_ALBUMID": ["rel-flac"],
            "MUSICBRAINZ_RELEASEGROUPID": ["rg-flac"],
        }

        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_flac):
            rel, rg = read_release_mbids(flac)

        assert rel == "rel-flac"
        assert rg == "rg-flac"


class TestIsTaggedFlac:
    def test_flac_with_mbid_returns_true(self, tmp_path: Path) -> None:
        """is_tagged returns True when the FLAC has a MUSICBRAINZ_ALBUMID tag."""
        flac = tmp_path / "01.flac"
        flac.write_bytes(b"fLaC")

        mock_flac = MagicMock()
        mock_flac.tags = {"MUSICBRAINZ_ALBUMID": ["rel-123"]}

        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_flac):
            assert is_tagged(flac) is True

    def test_flac_without_mbid_returns_false(self, tmp_path: Path) -> None:
        """is_tagged returns False when the FLAC has no MUSICBRAINZ_ALBUMID tag."""
        flac = tmp_path / "01.flac"
        flac.write_bytes(b"fLaC")

        mock_flac = MagicMock()
        mock_flac.tags = {}

        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_flac):
            assert is_tagged(flac) is False

    def test_flac_with_none_tags_returns_false(self, tmp_path: Path) -> None:
        """is_tagged returns False when the FLAC tags object is None."""
        flac = tmp_path / "01.flac"
        flac.write_bytes(b"fLaC")

        mock_flac = MagicMock()
        mock_flac.tags = None

        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_flac):
            assert is_tagged(flac) is False


class TestTagDirectoryFlac:
    def test_flac_tags_written(self, tmp_path: Path) -> None:
        """MusicBrainz metadata is written to FLAC Vorbis comment fields."""
        flac = tmp_path / "01.flac"
        flac.write_bytes(b"fLaC")

        initial_tags: dict[str, Any] = {
            "ARTIST": ["Old Artist"],
            "ALBUM": ["Old Album"],
            "TRACKNUMBER": ["1"],
        }
        mock_flac = MagicMock()
        mock_flac.tags = initial_tags

        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_flac):
            with patch("musicbrainzngs.search_releases", return_value=SAMPLE_RELEASE):
                with patch(
                    "musicbrainzngs.get_release_by_id",
                    return_value=SAMPLE_RELEASE_DETAIL,
                ):
                    release = tag_directory(tmp_path, [flac])

        assert release.mbid == "abc-123"
        assert initial_tags["ARTIST"] == ["Cool Artist"]
        assert initial_tags["ALBUM"] == ["Great Album"]
        assert initial_tags["DATE"] == ["2020-04-01"]
        assert initial_tags["MUSICBRAINZ_ALBUMID"] == ["abc-123"]
        assert initial_tags["MUSICBRAINZ_RELEASEGROUPID"] == ["rg-456"]
        # ORIGINALYEAR is the year-only companion to ORIGINALDATE
        assert initial_tags["ORIGINALDATE"] == ["2020-04-01"]
        assert initial_tags["ORIGINALYEAR"] == ["2020"]
        # Track 1 of 2 on disc 1 of 1
        assert initial_tags["TRACKNUMBER"] == ["1"]
        assert initial_tags["TOTALTRACKS"] == ["2"]
        assert initial_tags["DISCNUMBER"] == ["1"]
        assert initial_tags["TOTALDISCS"] == ["1"]
        mock_flac.save.assert_called()

    def test_flac_match_track_reads_tracknumber(self, tmp_path: Path) -> None:
        """_match_track correctly parses TRACKNUMBER from FLAC Vorbis comments."""
        flac = tmp_path / "01.flac"
        flac.write_bytes(b"fLaC")

        mock_flac = MagicMock()
        mock_flac.tags = {
            "ARTIST": ["Artist"],
            "ALBUM": ["Album"],
            "TRACKNUMBER": ["2/10"],
            "DISCNUMBER": ["1"],
        }

        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_flac):
            with patch("musicbrainzngs.search_releases", return_value=SAMPLE_RELEASE):
                with patch(
                    "musicbrainzngs.get_release_by_id",
                    return_value=SAMPLE_RELEASE_DETAIL,
                ):
                    tag_directory(tmp_path, [flac])

        # Track 2 is "Second Track" in SAMPLE_RELEASE_DETAIL
        assert mock_flac.tags.get("TITLE") == ["Second Track"]

    def test_flac_add_tags_called_when_tags_none(self, tmp_path: Path) -> None:
        """_write_flac_tags calls add_tags() when audio.tags is None."""
        flac = tmp_path / "01.flac"
        flac.write_bytes(b"fLaC")

        tags: dict[str, Any] = {}
        mock_flac = MagicMock()
        mock_flac.tags = None  # simulate file with no tag block

        # add_tags() must actually install the tag dict so the assert passes
        def _install_tags() -> None:
            mock_flac.tags = tags

        mock_flac.add_tags.side_effect = _install_tags

        release = ReleaseInfo(
            mbid="abc-123",
            release_group_mbid="rg-456",
            title="Album",
            artist="Artist",
            album_artist="Artist",
            release_date="2020",
            tracks={},
        )

        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_flac):
            _write_flac_tags(flac, release, None)

        mock_flac.add_tags.assert_called_once()
        assert tags["ARTIST"] == ["Artist"]
        mock_flac.save.assert_called()

    def test_flac_minimal_release_skips_optional_fields(self, tmp_path: Path) -> None:
        """_write_flac_tags does not write optional tag keys when release fields are empty."""
        flac = tmp_path / "01.flac"
        flac.write_bytes(b"fLaC")

        tags: dict[str, Any] = {}
        mock_flac = MagicMock()
        mock_flac.tags = tags

        release = ReleaseInfo(
            mbid="abc-123",
            release_group_mbid="",
            title="Album",
            artist="Artist",
            album_artist="Artist",
            release_date="2020",
            tracks={},
            # all optional fields left at defaults (empty strings / empty lists)
        )

        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_flac):
            _write_flac_tags(flac, release, None)

        # Core fields are always written
        assert tags["ARTIST"] == ["Artist"]
        assert tags["ALBUM"] == ["Album"]
        # Optional fields must be absent when the release has no data for them
        assert "ARTISTSORT" not in tags
        assert "ALBUMARTISTSORT" not in tags
        assert "ARTISTS" not in tags
        assert "MUSICBRAINZ_ARTISTID" not in tags
        assert "MUSICBRAINZ_ALBUMARTISTID" not in tags
        assert "MUSICBRAINZ_RELEASEGROUPID" not in tags
        assert "MUSICBRAINZ_ALBUMTYPE" not in tags
        assert "MUSICBRAINZ_ALBUMSTATUS" not in tags
        assert "RELEASECOUNTRY" not in tags
        assert "ORIGINALDATE" not in tags
        assert "ORIGINALYEAR" not in tags
        assert "LABEL" not in tags
        assert "CATALOGNUMBER" not in tags
        assert "BARCODE" not in tags
        assert "ASIN" not in tags
        assert "SCRIPT" not in tags
        # track is None → TITLE / TRACKNUMBER / DISCNUMBER must not be set
        assert "TITLE" not in tags
        assert "TRACKNUMBER" not in tags
        mock_flac.save.assert_called()

    def test_flac_track_without_recording_mbid(self, tmp_path: Path) -> None:
        """_write_flac_tags omits MUSICBRAINZ_TRACKID when recording_mbid is empty."""
        flac = tmp_path / "01.flac"
        flac.write_bytes(b"fLaC")

        tags: dict[str, Any] = {}
        mock_flac = MagicMock()
        mock_flac.tags = tags

        release = ReleaseInfo(
            mbid="abc-123",
            release_group_mbid="rg-456",
            title="Album",
            artist="Artist",
            album_artist="Artist",
            release_date="2020",
            tracks={},
        )
        track = TrackInfo(number=1, disc=1, title="Track One", recording_mbid="")

        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_flac):
            _write_flac_tags(flac, release, track)

        assert tags["TITLE"] == ["Track One"]
        assert tags["TRACKNUMBER"] == ["1"]
        assert tags["TOTALDISCS"] == ["1"]
        assert "TOTALTRACKS" not in tags  # total_tracks=0 → omitted
        assert "MUSICBRAINZ_TRACKID" not in tags


class TestIsTaggedOgg:
    def test_ogg_with_mbid_returns_true(self, tmp_path: Path) -> None:
        """is_tagged returns True when the OGG has a MUSICBRAINZ_ALBUMID tag."""
        ogg = tmp_path / "01.ogg"
        ogg.write_bytes(b"OggS")

        mock_ogg = MagicMock()
        mock_ogg.tags = {"MUSICBRAINZ_ALBUMID": ["rel-123"]}

        with patch(
            "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", return_value=mock_ogg
        ):
            assert is_tagged(ogg) is True

    def test_ogg_without_mbid_returns_false(self, tmp_path: Path) -> None:
        """is_tagged returns False when the OGG has no MUSICBRAINZ_ALBUMID tag."""
        ogg = tmp_path / "01.ogg"
        ogg.write_bytes(b"OggS")

        mock_ogg = MagicMock()
        mock_ogg.tags = {}

        with patch(
            "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", return_value=mock_ogg
        ):
            assert is_tagged(ogg) is False

    def test_ogg_with_none_tags_returns_false(self, tmp_path: Path) -> None:
        """is_tagged returns False when the OGG tags object is None."""
        ogg = tmp_path / "01.ogg"
        ogg.write_bytes(b"OggS")

        mock_ogg = MagicMock()
        mock_ogg.tags = None

        with patch(
            "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", return_value=mock_ogg
        ):
            assert is_tagged(ogg) is False


class TestReadReleaseMbidsOgg:
    def test_ogg_returns_correct_mbids(self, tmp_path: Path) -> None:
        """read_release_mbids extracts both MBIDs from OGG Vorbis comments."""
        ogg = tmp_path / "01.ogg"
        ogg.write_bytes(b"OggS")

        mock_ogg = MagicMock()
        mock_ogg.tags = {
            "MUSICBRAINZ_ALBUMID": ["rel-abc"],
            "MUSICBRAINZ_RELEASEGROUPID": ["rg-xyz"],
        }

        with patch(
            "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", return_value=mock_ogg
        ):
            rel, rg = read_release_mbids(ogg)

        assert rel == "rel-abc"
        assert rg == "rg-xyz"

    def test_ogg_missing_tags_returns_empty_strings(self, tmp_path: Path) -> None:
        """read_release_mbids returns empty strings for OGG with no MBID tags."""
        ogg = tmp_path / "01.ogg"
        ogg.write_bytes(b"OggS")

        mock_ogg = MagicMock()
        mock_ogg.tags = {}

        with patch(
            "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", return_value=mock_ogg
        ):
            rel, rg = read_release_mbids(ogg)

        assert rel == ""
        assert rg == ""


class TestTagDirectoryOgg:
    def test_ogg_tags_written(self, tmp_path: Path) -> None:
        """MusicBrainz metadata is written to OGG Vorbis comment fields."""
        ogg = tmp_path / "01.ogg"
        ogg.write_bytes(b"OggS")

        initial_tags: dict[str, Any] = {
            "ARTIST": ["Old Artist"],
            "ALBUM": ["Old Album"],
            "TRACKNUMBER": ["1"],
        }
        mock_ogg = MagicMock()
        mock_ogg.tags = initial_tags

        with patch(
            "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", return_value=mock_ogg
        ):
            with patch("musicbrainzngs.search_releases", return_value=SAMPLE_RELEASE):
                with patch(
                    "musicbrainzngs.get_release_by_id",
                    return_value=SAMPLE_RELEASE_DETAIL,
                ):
                    release = tag_directory(tmp_path, [ogg])

        assert release.mbid == "abc-123"
        assert initial_tags["ARTIST"] == ["Cool Artist"]
        assert initial_tags["ALBUM"] == ["Great Album"]
        assert initial_tags["DATE"] == ["2020-04-01"]
        assert initial_tags["MUSICBRAINZ_ALBUMID"] == ["abc-123"]
        assert initial_tags["MUSICBRAINZ_RELEASEGROUPID"] == ["rg-456"]
        assert initial_tags["ORIGINALDATE"] == ["2020-04-01"]
        assert initial_tags["ORIGINALYEAR"] == ["2020"]
        assert initial_tags["TRACKNUMBER"] == ["1"]
        assert initial_tags["TOTALTRACKS"] == ["2"]
        assert initial_tags["DISCNUMBER"] == ["1"]
        assert initial_tags["TOTALDISCS"] == ["1"]
        mock_ogg.save.assert_called()

    def test_ogg_match_track_reads_tracknumber(self, tmp_path: Path) -> None:
        """_match_track correctly parses TRACKNUMBER from OGG Vorbis comments."""
        ogg = tmp_path / "01.ogg"
        ogg.write_bytes(b"OggS")

        mock_ogg = MagicMock()
        mock_ogg.tags = {
            "ARTIST": ["Artist"],
            "ALBUM": ["Album"],
            "TRACKNUMBER": ["2"],
            "DISCNUMBER": ["1"],
        }

        with patch(
            "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", return_value=mock_ogg
        ):
            with patch("musicbrainzngs.search_releases", return_value=SAMPLE_RELEASE):
                with patch(
                    "musicbrainzngs.get_release_by_id",
                    return_value=SAMPLE_RELEASE_DETAIL,
                ):
                    tag_directory(tmp_path, [ogg])

        # Track 2 is "Second Track" in SAMPLE_RELEASE_DETAIL
        assert mock_ogg.tags.get("TITLE") == ["Second Track"]

    def test_write_ogg_tags_writes_core_fields(self, tmp_path: Path) -> None:
        """_write_ogg_tags writes core Vorbis comment fields via _assign_vorbis_tags."""
        ogg = tmp_path / "01.ogg"
        ogg.write_bytes(b"OggS")

        tags: dict[str, Any] = {}
        mock_ogg = MagicMock()
        mock_ogg.tags = tags

        release = ReleaseInfo(
            mbid="abc-123",
            release_group_mbid="rg-456",
            title="Album",
            artist="Artist",
            album_artist="Artist",
            release_date="2020",
            tracks={},
        )

        with patch(
            "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", return_value=mock_ogg
        ):
            _write_ogg_tags(ogg, release, None)

        assert tags["ARTIST"] == ["Artist"]
        assert tags["ALBUM"] == ["Album"]
        assert tags["MUSICBRAINZ_ALBUMID"] == ["abc-123"]
        mock_ogg.save.assert_called_once()


# ---------------------------------------------------------------------------
# Per-track lookup fixtures and tests
# ---------------------------------------------------------------------------

SAMPLE_RECORDING_RESULT: dict[str, Any] = {
    "recording-list": [
        {
            "id": "rec-abc",
            "title": "First Track",
            "release-list": [
                {"id": "abc-123"},
                {"id": "other-release"},
            ],
        }
    ]
}


class TestReadTrackMetadata:
    def test_mp3_reads_artist_title_album(self, tmp_path: Path) -> None:
        """_read_track_metadata returns (artist, title, album) from an MP3."""
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3, artist="De La Soul", album="Stakes Is High", title="Supa Emcees")

        artist, title, album = _read_track_metadata(mp3)

        assert artist == "De La Soul"
        assert title == "Supa Emcees"
        assert album == "Stakes Is High"

    def test_mp3_missing_title_returns_empty_title(self, tmp_path: Path) -> None:
        """_read_track_metadata returns empty title when TIT2 is absent."""
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3, artist="Artist", album="Album")  # no title

        artist, title, album = _read_track_metadata(mp3)

        assert artist == "Artist"
        assert title == ""
        assert album == "Album"

    def test_unreadable_file_returns_empty_tuple(self, tmp_path: Path) -> None:
        """_read_track_metadata returns ('', '', '') on any read error."""
        mp3 = tmp_path / "01.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)

        with patch("kamp_daemon.tagger.id3.ID3", side_effect=Exception("corrupt")):
            artist, title, album = _read_track_metadata(mp3)

        assert artist == ""
        assert title == ""
        assert album == ""


class TestLookupReleaseByRecordings:
    def test_majority_release_wins(self, tmp_path: Path) -> None:
        """The release MBID appearing most across per-track results is selected."""
        mp3_1 = tmp_path / "01.mp3"
        mp3_2 = tmp_path / "02.mp3"
        mp3_3 = tmp_path / "03.mp3"
        _make_mp3(mp3_1, title="Track One")
        _make_mp3(mp3_2, title="Track Two")
        _make_mp3(mp3_3, title="Track Three")

        # Tracks 1 and 2 vote only for "abc-123"; track 3 votes only for "other-release"
        recording_majority: dict[str, Any] = {
            "recording-list": [
                {"id": "rec-1", "title": "Track", "release-list": [{"id": "abc-123"}]}
            ]
        }
        recording_minority: dict[str, Any] = {
            "recording-list": [
                {
                    "id": "rec-3",
                    "title": "Track",
                    "release-list": [{"id": "other-release"}],
                }
            ]
        }

        call_count = 0

        def _mock_search(**kwargs: Any) -> dict[str, Any]:
            nonlocal call_count
            call_count += 1
            return recording_majority if call_count <= 2 else recording_minority

        with patch("musicbrainzngs.search_recordings", side_effect=_mock_search):
            with patch(
                "musicbrainzngs.get_release_by_id",
                return_value=SAMPLE_RELEASE_DETAIL,
            ) as mock_get:
                result = _lookup_release_by_recordings([mp3_1, mp3_2, mp3_3])

        mock_get.assert_called_once_with(
            "abc-123",
            # KAMP-866: credits too, so each track's own artist comes back.
            includes=tagger._RELEASE_INCLUDES,
        )
        assert result.mbid == "abc-123"

    def test_no_titles_raises_tagging_error(self, tmp_path: Path) -> None:
        """TaggingError is raised when no files have title tags."""
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3)  # no title

        with pytest.raises(TaggingError, match="no per-track"):
            _lookup_release_by_recordings([mp3])


class TestTagDirectoryPerTrackPath:
    def test_uses_per_track_path_when_titles_present(self, tmp_path: Path) -> None:
        """tag_directory calls search_recordings and skips search_releases when tracks have titles."""
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3, artist="De La Soul", album="Stakes Is High", title="Supa Emcees")

        with patch(
            "musicbrainzngs.search_recordings",
            return_value=SAMPLE_RECORDING_RESULT,
        ) as mock_rec:
            with patch(
                "musicbrainzngs.get_release_by_id",
                return_value=SAMPLE_RELEASE_DETAIL,
            ):
                with patch("musicbrainzngs.search_releases") as mock_search:
                    release = tag_directory(tmp_path, [mp3])

        mock_rec.assert_called_once()
        mock_search.assert_not_called()
        assert release.mbid == "abc-123"

    def test_falls_back_to_album_search_when_no_titles(self, tmp_path: Path) -> None:
        """tag_directory falls back to search_releases when no track has a title tag."""
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3)  # no title tag

        with patch(
            "musicbrainzngs.search_releases", return_value=SAMPLE_RELEASE
        ) as mock_search:
            with patch(
                "musicbrainzngs.get_release_by_id",
                return_value=SAMPLE_RELEASE_DETAIL,
            ):
                release = tag_directory(tmp_path, [mp3])

        mock_search.assert_called_once()
        assert release.mbid == "abc-123"


# AcoustID recording detail returned by get_recording_by_id
SAMPLE_RECORDING_DETAIL: dict[str, Any] = {
    "recording": {
        "id": "rec-aaa",
        "title": "First Track",
        "release-list": [{"id": "abc-123"}, {"id": "other-release"}],
    }
}


class TestLookupReleaseByAcoustid:
    def test_votes_on_releases_and_fetches_winner(self, tmp_path: Path) -> None:
        mp3_1 = tmp_path / "01.mp3"
        mp3_2 = tmp_path / "02.mp3"
        _make_mp3(mp3_1)
        _make_mp3(mp3_2)

        fp = (287.0, "AQADtEq")

        def _mock_mb_call(fn: Any, *args: Any, **kwargs: Any) -> Any:
            if fn is musicbrainzngs.get_recording_by_id:
                return SAMPLE_RECORDING_DETAIL
            if fn is musicbrainzngs.get_release_by_id:
                return SAMPLE_RELEASE_DETAIL
            raise AssertionError(f"Unexpected call: {fn}")

        with (
            patch("kamp_daemon.acoustid.fingerprint_file", return_value=fp),
            patch(
                "kamp_daemon.acoustid.lookup_matches",
                return_value=[("fp-uuid-1", ["rec-aaa"])],
            ),
            patch("kamp_daemon.tagger._mb_call", side_effect=_mock_mb_call),
        ):
            release, acoustid_ids = _lookup_release_by_acoustid([mp3_1, mp3_2])

        assert release.mbid == "abc-123"
        assert acoustid_ids[mp3_1] == "fp-uuid-1"
        assert acoustid_ids[mp3_2] == "fp-uuid-1"

    def test_raises_when_no_fingerprints(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3)
        with patch("kamp_daemon.acoustid.fingerprint_file", return_value=None):
            with pytest.raises(
                TaggingError, match="AcoustID found no matching releases"
            ):
                _lookup_release_by_acoustid([mp3])

    def test_raises_when_no_matches(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3)
        with (
            patch("kamp_daemon.acoustid.fingerprint_file", return_value=(180.0, "abc")),
            patch("kamp_daemon.acoustid.lookup_matches", return_value=[]),
        ):
            with pytest.raises(
                TaggingError, match="AcoustID found no matching releases"
            ):
                _lookup_release_by_acoustid([mp3])


class TestTagDirectoryAcoustidTier:
    def test_acoustid_attempted_first(self, tmp_path: Path) -> None:
        """Tier 0 (AcoustID) is tried before per-track recording search."""
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3, title="Some Track")
        fake_release = _parse_release(SAMPLE_RELEASE_DETAIL["release"])

        with (
            patch(
                "kamp_daemon.tagger._lookup_release_by_acoustid",
                return_value=(fake_release, {mp3: "fp-uuid-1"}),
            ) as mock_acoustid,
            patch("musicbrainzngs.search_recordings") as mock_search_rec,
        ):
            result = tag_directory(tmp_path, [mp3])

        mock_acoustid.assert_called_once_with([mp3])
        mock_search_rec.assert_not_called()
        assert result.mbid == "abc-123"

    def test_acoustid_writes_acoustid_id_tag(self, tmp_path: Path) -> None:
        """When AcoustID matches, the AcoustID ID is written as a tag."""
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3, title="Some Track")
        fake_release = _parse_release(SAMPLE_RELEASE_DETAIL["release"])

        with (
            patch(
                "kamp_daemon.tagger._lookup_release_by_acoustid",
                return_value=(fake_release, {mp3: "fp-uuid-1"}),
            ),
            patch("kamp_daemon.tagger._write_acoustid_id") as mock_write_aid,
        ):
            tag_directory(tmp_path, [mp3])

        mock_write_aid.assert_called_once_with(mp3, "fp-uuid-1")

    def test_acoustid_falls_back_to_tier1_on_failure(self, tmp_path: Path) -> None:
        """When AcoustID raises TaggingError, per-track recording search runs."""
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3, title="Some Track")

        with (
            patch(
                "kamp_daemon.tagger._lookup_release_by_acoustid",
                side_effect=TaggingError("no fingerprint"),
            ),
            patch(
                "musicbrainzngs.search_recordings",
                return_value=SAMPLE_RECORDING_RESULT,
            ) as mock_search_rec,
            patch(
                "musicbrainzngs.get_release_by_id",
                return_value=SAMPLE_RELEASE_DETAIL,
            ),
        ):
            result = tag_directory(tmp_path, [mp3])

        mock_search_rec.assert_called_once()
        assert result.mbid == "abc-123"


class TestWriteAcoustidId:
    def test_writes_txxx_to_mp3(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "track.mp3"
        _make_mp3(mp3)
        _write_acoustid_id(mp3, "fp-uuid-1")
        tags = id3.ID3(str(mp3))
        assert tags.get("TXXX:Acoustid Id") is not None
        assert str(tags["TXXX:Acoustid Id"]) == "fp-uuid-1"

    def test_writes_acoustid_id_to_flac(self, tmp_path: Path) -> None:
        flac = tmp_path / "track.flac"
        flac.write_bytes(b"fLaC")
        tags: dict[str, Any] = {}
        mock_flac = MagicMock()
        mock_flac.tags = tags
        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_flac):
            _write_acoustid_id(flac, "fp-uuid-2")
        assert tags["ACOUSTID_ID"] == ["fp-uuid-2"]
        mock_flac.save.assert_called_once()

    def test_writes_acoustid_id_to_ogg(self, tmp_path: Path) -> None:
        ogg = tmp_path / "track.ogg"
        ogg.write_bytes(b"OggS")
        tags: dict[str, Any] = {}
        mock_ogg = MagicMock()
        mock_ogg.tags = tags
        with patch(
            "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", return_value=mock_ogg
        ):
            _write_acoustid_id(ogg, "fp-uuid-3")
        assert tags["ACOUSTID_ID"] == ["fp-uuid-3"]
        mock_ogg.save.assert_called_once()

    def test_writes_acoustid_id_to_m4a(self, tmp_path: Path) -> None:
        m4a = tmp_path / "track.m4a"
        m4a.write_bytes(b"\x00" * 32)
        tags: dict[str, Any] = {}
        mock_mp4 = MagicMock()
        mock_mp4.tags = tags
        with patch("kamp_daemon.tagger.mutagen.mp4.MP4", return_value=mock_mp4):
            _write_acoustid_id(m4a, "fp-uuid-4")
        assert b"fp-uuid-4" in tags["----:com.apple.iTunes:Acoustid Id"][0]
        mock_mp4.save.assert_called_once()

    def test_skips_flac_with_no_tags(self, tmp_path: Path) -> None:
        flac = tmp_path / "track.flac"
        flac.write_bytes(b"fLaC")
        mock_flac = MagicMock()
        mock_flac.tags = None
        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_flac):
            _write_acoustid_id(flac, "fp-uuid-5")
        mock_flac.save.assert_not_called()

    def test_skips_ogg_with_no_tags(self, tmp_path: Path) -> None:
        ogg = tmp_path / "track.ogg"
        ogg.write_bytes(b"OggS")
        mock_ogg = MagicMock()
        mock_ogg.tags = None
        with patch(
            "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", return_value=mock_ogg
        ):
            _write_acoustid_id(ogg, "fp-uuid-6")
        mock_ogg.save.assert_not_called()

    def test_skips_m4a_with_no_tags(self, tmp_path: Path) -> None:
        m4a = tmp_path / "track.m4a"
        m4a.write_bytes(b"\x00" * 32)
        mock_mp4 = MagicMock()
        mock_mp4.tags = None
        with patch("kamp_daemon.tagger.mutagen.mp4.MP4", return_value=mock_mp4):
            _write_acoustid_id(m4a, "fp-uuid-7")
        mock_mp4.save.assert_not_called()


# ---------------------------------------------------------------------------
# read_track_metadata_from_file
# ---------------------------------------------------------------------------


class TestReadTrackMetadataFromFile:
    def test_reads_mp3_tags(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "01.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)
        tags = id3.ID3()
        tags["TPE1"] = id3.TPE1(encoding=3, text="Artist")
        tags["TPE2"] = id3.TPE2(encoding=3, text="Album Artist")
        tags["TALB"] = id3.TALB(encoding=3, text="Album")
        tags["TIT2"] = id3.TIT2(encoding=3, text="Track Title")
        tags["TDRC"] = id3.TDRC(encoding=3, text="2021")
        tags["TRCK"] = id3.TRCK(encoding=3, text="3/10")
        tags.save(str(mp3))

        tm = read_track_metadata_from_file(mp3)

        assert tm.artist == "Artist"
        assert tm.album_artist == "Album Artist"
        assert tm.album == "Album"
        assert tm.title == "Track Title"
        assert tm.release_date == "2021"
        assert tm.track_number == 3

    def test_mp3_missing_title_returns_empty(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "01.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)
        tags = id3.ID3()
        tags["TPE1"] = id3.TPE1(encoding=3, text="Artist")
        tags.save(str(mp3))

        tm = read_track_metadata_from_file(mp3)

        assert tm.title == ""

    def test_mp3_album_artist_falls_back_to_artist(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "02.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)
        tags = id3.ID3()
        tags["TPE1"] = id3.TPE1(encoding=3, text="Solo Artist")
        tags.save(str(mp3))

        tm = read_track_metadata_from_file(mp3)

        assert tm.album_artist == "Solo Artist"

    def test_m4a_reads_tags(self, tmp_path: Path) -> None:
        m4a = tmp_path / "track.m4a"
        m4a.write_bytes(b"\x00" * 32)
        mock_audio = MagicMock()
        mock_audio.tags = {
            "\xa9ART": ["M4A Artist"],
            "aART": ["M4A Album Artist"],
            "\xa9alb": ["M4A Album"],
            "\xa9nam": ["M4A Title"],
            "\xa9day": ["2022"],
            "trkn": [(2, 8)],
        }
        with patch("kamp_daemon.tagger.mutagen.mp4.MP4", return_value=mock_audio):
            tm = read_track_metadata_from_file(m4a)

        assert tm.artist == "M4A Artist"
        assert tm.album_artist == "M4A Album Artist"
        assert tm.album == "M4A Album"
        assert tm.title == "M4A Title"
        assert tm.release_date == "2022"
        assert tm.track_number == 2

    def test_m4a_no_tags_returns_empty(self, tmp_path: Path) -> None:
        m4a = tmp_path / "track.m4a"
        m4a.write_bytes(b"\x00" * 32)
        mock_audio = MagicMock()
        mock_audio.tags = None
        with patch("kamp_daemon.tagger.mutagen.mp4.MP4", return_value=mock_audio):
            tm = read_track_metadata_from_file(m4a)

        assert tm.title == ""
        assert tm.artist == ""

    def test_flac_reads_tags(self, tmp_path: Path) -> None:
        flac = tmp_path / "track.flac"
        flac.write_bytes(b"\x00" * 32)
        mock_audio = MagicMock()
        mock_audio.tags = {
            "ARTIST": ["FLAC Artist"],
            "ALBUMARTIST": ["FLAC Album Artist"],
            "ALBUM": ["FLAC Album"],
            "TITLE": ["FLAC Title"],
            "DATE": ["2019"],
            "TRACKNUMBER": ["4/12"],
        }
        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_audio):
            tm = read_track_metadata_from_file(flac)

        assert tm.artist == "FLAC Artist"
        assert tm.album == "FLAC Album"
        assert tm.title == "FLAC Title"
        assert tm.release_date == "2019"
        assert tm.track_number == 4

    def test_ogg_reads_tags(self, tmp_path: Path) -> None:
        ogg = tmp_path / "track.ogg"
        ogg.write_bytes(b"OggS")
        mock_audio = MagicMock()
        mock_audio.tags = {
            "ARTIST": ["OGG Artist"],
            "ALBUMARTIST": ["OGG Album Artist"],
            "ALBUM": ["OGG Album"],
            "TITLE": ["OGG Title"],
            "DATE": ["2018"],
            "TRACKNUMBER": ["5"],
        }
        with patch(
            "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", return_value=mock_audio
        ):
            tm = read_track_metadata_from_file(ogg)

        assert tm.title == "OGG Title"
        assert tm.track_number == 5

    def test_unreadable_file_returns_empty(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "bad.mp3"
        mp3.write_bytes(b"not an mp3")

        tm = read_track_metadata_from_file(mp3)

        assert tm.title == ""
        assert tm.artist == ""

    def test_m4a_no_trkn_tag_returns_zero(self, tmp_path: Path) -> None:
        """M4A without a trkn tag returns track_number=0."""
        m4a = tmp_path / "track.m4a"
        m4a.write_bytes(b"\x00" * 32)
        mock_audio = MagicMock()
        mock_audio.tags = {"\xa9ART": ["Artist"]}  # no "trkn" key
        with patch("kamp_daemon.tagger.mutagen.mp4.MP4", return_value=mock_audio):
            tm = read_track_metadata_from_file(m4a)

        assert tm.track_number == 0

    def test_flac_no_tags_returns_empty(self, tmp_path: Path) -> None:
        """FLAC with audio.tags=None returns all-empty TrackMetadata."""
        flac = tmp_path / "track.flac"
        flac.write_bytes(b"\x00" * 32)
        mock_audio = MagicMock()
        mock_audio.tags = None
        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_audio):
            tm = read_track_metadata_from_file(flac)

        assert tm.title == ""
        assert tm.artist == ""

    def test_flac_no_tracknumber_returns_zero(self, tmp_path: Path) -> None:
        """FLAC without a TRACKNUMBER tag returns track_number=0."""
        flac = tmp_path / "track.flac"
        flac.write_bytes(b"\x00" * 32)
        mock_audio = MagicMock()
        mock_audio.tags = {"ARTIST": ["Artist"], "TITLE": ["Title"]}  # no TRACKNUMBER
        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_audio):
            tm = read_track_metadata_from_file(flac)

        assert tm.track_number == 0

    def test_ogg_no_tags_returns_empty(self, tmp_path: Path) -> None:
        """OGG with audio.tags=None returns all-empty TrackMetadata."""
        ogg = tmp_path / "track.ogg"
        ogg.write_bytes(b"OggS")
        mock_audio = MagicMock()
        mock_audio.tags = None
        with patch(
            "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", return_value=mock_audio
        ):
            tm = read_track_metadata_from_file(ogg)

        assert tm.title == ""
        assert tm.artist == ""

    def test_ogg_no_tracknumber_returns_zero(self, tmp_path: Path) -> None:
        """OGG without a TRACKNUMBER tag returns track_number=0."""
        ogg = tmp_path / "track.ogg"
        ogg.write_bytes(b"OggS")
        mock_audio = MagicMock()
        mock_audio.tags = {"ARTIST": ["Artist"], "TITLE": ["Title"]}  # no TRACKNUMBER
        with patch(
            "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", return_value=mock_audio
        ):
            tm = read_track_metadata_from_file(ogg)

        assert tm.track_number == 0

    def test_unknown_extension_returns_empty(self, tmp_path: Path) -> None:
        """An unrecognized extension (e.g. .wav) returns all-empty TrackMetadata."""
        wav = tmp_path / "track.wav"
        wav.write_bytes(b"\x00" * 8)

        tm = read_track_metadata_from_file(wav)

        assert tm.title == ""
        assert tm.artist == ""


class TestReadDiscNumber:
    """KAMP-837: the hint reader carries the file's disc number (0 = none)."""

    def test_mp3_tpos(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "t.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)
        tags = id3.ID3()
        tags.add(id3.TPOS(encoding=3, text=["2/3"]))
        tags.save(str(mp3))
        assert read_track_metadata_from_file(mp3).disc_number == 2

    def test_mp3_without_tpos_is_unknown(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "t.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)
        id3.ID3().save(str(mp3))
        assert read_track_metadata_from_file(mp3).disc_number == 0

    @pytest.mark.parametrize(
        ("name", "target", "tags"),
        [
            ("t.m4a", "kamp_daemon.tagger.mutagen.mp4.MP4", {"disk": [(2, 2)]}),
            ("t.flac", "kamp_daemon.tagger.mutagen.flac.FLAC", {"DISCNUMBER": ["2"]}),
            (
                "t.ogg",
                "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis",
                {"DISCNUMBER": ["2/2"]},
            ),
        ],
    )
    def test_other_formats(
        self, tmp_path: Path, name: str, target: str, tags: dict[str, Any]
    ) -> None:
        f = tmp_path / name
        f.write_bytes(b"\x00" * 32)
        audio = MagicMock()
        audio.tags = tags
        with patch(target, return_value=audio):
            assert read_track_metadata_from_file(f).disc_number == 2


# ---------------------------------------------------------------------------
# write_tags_from_track_metadata
# ---------------------------------------------------------------------------


def _make_track(**kwargs: object) -> TrackMetadata:
    defaults: dict[str, object] = dict(
        title="Title",
        artist="Artist",
        album="Album",
        album_artist="Artist",
        release_date="2023",
        track_number=1,
        mbid="rec-mbid",
        release_mbid="rel-mbid",
        release_group_mbid="rg-mbid",
    )
    defaults.update(kwargs)
    return TrackMetadata(**defaults)  # type: ignore[arg-type]


class TestWriteTagsFromTrackMetadata:
    def test_writes_mp3(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "01.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)
        id3.ID3().save(str(mp3))

        write_tags_from_track_metadata(mp3, _make_track(), total_tracks=5)

        tags = id3.ID3(str(mp3))
        assert str(tags["TIT2"]) == "Title"
        assert str(tags["TPE1"]) == "Artist"
        assert str(tags["TALB"]) == "Album"
        assert str(tags["TRCK"]) == "1/5"
        assert "TXXX:MusicBrainz Album Id" in tags
        assert tags["UFID:http://musicbrainz.org"].data == b"rec-mbid"

    @pytest.mark.parametrize(
        ("name", "patch_target", "key"),
        [
            ("t.m4a", "kamp_daemon.tagger.mutagen.mp4.MP4", "\xa9day"),
            ("t.flac", "kamp_daemon.tagger.mutagen.flac.FLAC", "DATE"),
            ("t.ogg", "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", "DATE"),
        ],
    )
    def test_writes_full_release_date_verbatim(
        self, tmp_path: Path, name: str, patch_target: str, key: str
    ) -> None:
        # KAMP-759: a download's full date must not be shortened to a year by
        # any format writer.
        f = tmp_path / name
        f.write_bytes(b"\x00" * 32)
        mock_audio = MagicMock()
        mock_audio.tags = {}
        with patch(patch_target, return_value=mock_audio):
            write_tags_from_track_metadata(
                f, _make_track(release_date="2026-07-21"), total_tracks=1
            )
        assert mock_audio.tags[key] == ["2026-07-21"]

    def test_writes_mp3_full_release_date(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "01.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)
        id3.ID3().save(str(mp3))
        write_tags_from_track_metadata(
            mp3, _make_track(release_date="2026-07-21"), total_tracks=1
        )
        assert str(id3.ID3(str(mp3))["TDRC"]) == "2026-07-21"

    def test_writes_mp3_no_year(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "01.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)
        id3.ID3().save(str(mp3))
        write_tags_from_track_metadata(
            mp3, _make_track(release_date=""), total_tracks=1
        )
        tags = id3.ID3(str(mp3))
        assert "TDRC" not in tags

    def test_writes_m4a(self, tmp_path: Path) -> None:
        m4a = tmp_path / "track.m4a"
        m4a.write_bytes(b"\x00" * 32)
        mock_audio = MagicMock()
        mock_audio.tags = {}
        with patch("kamp_daemon.tagger.mutagen.mp4.MP4", return_value=mock_audio):
            write_tags_from_track_metadata(m4a, _make_track(), total_tracks=4)

        assert mock_audio.save.called
        assert mock_audio.tags["\xa9nam"] == ["Title"]
        assert mock_audio.tags["trkn"] == [(1, 4)]

    def test_writes_flac(self, tmp_path: Path) -> None:
        flac = tmp_path / "track.flac"
        flac.write_bytes(b"\x00" * 32)
        mock_audio = MagicMock()
        mock_audio.tags = {}
        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_audio):
            write_tags_from_track_metadata(flac, _make_track(), total_tracks=3)

        assert mock_audio.save.called
        assert mock_audio.tags["TITLE"] == ["Title"]
        assert mock_audio.tags["TRACKNUMBER"] == ["1/3"]

    def test_writes_flac_tags_is_none_calls_add_tags(self, tmp_path: Path) -> None:
        """When FLAC audio.tags is None, add_tags() is called before writing."""
        flac = tmp_path / "track.flac"
        flac.write_bytes(b"\x00" * 32)
        mock_audio = MagicMock()
        mock_audio.tags = None
        new_tags: dict[str, object] = {}

        def _add_tags() -> None:
            mock_audio.tags = new_tags

        mock_audio.add_tags.side_effect = _add_tags
        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_audio):
            write_tags_from_track_metadata(flac, _make_track(), total_tracks=1)

        mock_audio.add_tags.assert_called_once()
        assert mock_audio.save.called

    def test_writes_ogg(self, tmp_path: Path) -> None:
        ogg = tmp_path / "track.ogg"
        ogg.write_bytes(b"OggS")
        mock_audio = MagicMock()
        mock_audio.tags = {}
        with patch(
            "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", return_value=mock_audio
        ):
            write_tags_from_track_metadata(ogg, _make_track(), total_tracks=6)

        assert mock_audio.save.called
        assert mock_audio.tags["TITLE"] == ["Title"]
        assert mock_audio.tags["MUSICBRAINZ_ALBUMID"] == ["rel-mbid"]

    def test_writes_ogg_tags_is_none_calls_add_tags(self, tmp_path: Path) -> None:
        """When OGG audio.tags is None, add_tags() is called before writing."""
        ogg = tmp_path / "track.ogg"
        ogg.write_bytes(b"OggS")
        mock_audio = MagicMock()
        mock_audio.tags = None
        new_tags: dict[str, object] = {}

        def _add_tags() -> None:
            mock_audio.tags = new_tags

        mock_audio.add_tags.side_effect = _add_tags
        with patch(
            "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", return_value=mock_audio
        ):
            write_tags_from_track_metadata(ogg, _make_track(), total_tracks=1)

        mock_audio.add_tags.assert_called_once()
        assert mock_audio.save.called

    def test_unsupported_format_logs_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        wav = tmp_path / "track.wav"
        wav.write_bytes(b"\x00" * 8)
        import logging

        with caplog.at_level(logging.WARNING, logger="kamp_daemon.tagger"):
            write_tags_from_track_metadata(wav, _make_track())

        assert any("Unsupported format" in r.message for r in caplog.records)

    def test_writes_mp3_empty_mbids(self, tmp_path: Path) -> None:
        """When mbid fields are empty, the corresponding TXXX frames are not written."""
        mp3 = tmp_path / "01.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)
        id3.ID3().save(str(mp3))
        track = _make_track(mbid="", release_mbid="", release_group_mbid="")

        write_tags_from_track_metadata(mp3, track, total_tracks=1)

        tags = id3.ID3(str(mp3))
        assert "TXXX:MusicBrainz Album Id" not in tags
        assert "UFID:http://musicbrainz.org" not in tags

    def test_writes_mp3_multi_disc(self, tmp_path: Path) -> None:
        """Disc number is included in TPOS when total_discs > 1."""
        mp3 = tmp_path / "01.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)
        id3.ID3().save(str(mp3))

        write_tags_from_track_metadata(
            mp3, _make_track(), total_tracks=5, disc_number=2, total_discs=3
        )

        tags = id3.ID3(str(mp3))
        assert str(tags["TPOS"]) == "2/3"

    def test_writes_m4a_empty_mbids_and_no_year(self, tmp_path: Path) -> None:
        """Empty mbids are skipped; missing year tag is not written."""
        m4a = tmp_path / "track.m4a"
        m4a.write_bytes(b"\x00" * 32)
        mock_audio = MagicMock()
        mock_audio.tags = {}
        track = _make_track(
            mbid="", release_mbid="", release_group_mbid="", release_date=""
        )
        with patch("kamp_daemon.tagger.mutagen.mp4.MP4", return_value=mock_audio):
            write_tags_from_track_metadata(m4a, track, total_tracks=4)

        assert "\xa9day" not in mock_audio.tags

    def test_writes_m4a_tags_is_none_calls_add_tags(self, tmp_path: Path) -> None:
        """When audio.tags is None, add_tags() is called and tags dict is used after."""
        m4a = tmp_path / "track.m4a"
        m4a.write_bytes(b"\x00" * 32)
        mock_audio = MagicMock()
        # Simulate add_tags() populating tags
        mock_audio.tags = None
        new_tags: dict[str, object] = {}

        def _add_tags() -> None:
            mock_audio.tags = new_tags

        mock_audio.add_tags.side_effect = _add_tags
        with patch("kamp_daemon.tagger.mutagen.mp4.MP4", return_value=mock_audio):
            write_tags_from_track_metadata(m4a, _make_track(), total_tracks=1)

        mock_audio.add_tags.assert_called_once()
        assert mock_audio.save.called

    def test_writes_flac_empty_mbids_and_no_year(self, tmp_path: Path) -> None:
        """Empty mbids and missing year are not written for FLAC."""
        flac = tmp_path / "track.flac"
        flac.write_bytes(b"\x00" * 32)
        mock_audio = MagicMock()
        mock_audio.tags = {}
        track = _make_track(
            mbid="", release_mbid="", release_group_mbid="", release_date=""
        )
        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_audio):
            write_tags_from_track_metadata(flac, track, total_tracks=3)

        assert "DATE" not in mock_audio.tags
        assert "MUSICBRAINZ_ALBUMID" not in mock_audio.tags

    def test_writes_ogg_empty_mbids_and_no_year(self, tmp_path: Path) -> None:
        """Empty mbids and missing year are not written for OGG."""
        ogg = tmp_path / "track.ogg"
        ogg.write_bytes(b"OggS")
        mock_audio = MagicMock()
        mock_audio.tags = {}
        track = _make_track(
            mbid="", release_mbid="", release_group_mbid="", release_date=""
        )
        with patch(
            "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", return_value=mock_audio
        ):
            write_tags_from_track_metadata(ogg, track, total_tracks=6)

        assert "DATE" not in mock_audio.tags
        assert "MUSICBRAINZ_ALBUMID" not in mock_audio.tags


def _mp3_with(path: Path, **frames: str) -> Path:
    """A fake MP3 carrying the given ID3 frames (frame id -> text)."""
    path.write_bytes(b"\xff\xfb" * 64)
    tags = id3.ID3()
    for key, value in frames.items():
        tags.add(getattr(id3, key)(encoding=3, text=[value]))
    tags.save(str(path))
    return path


def _mocked(
    tmp_path: Path, name: str, tags: dict[str, Any], track: TrackMetadata, **kw: Any
) -> dict[str, Any]:
    """Write *track* through a mocked M4A/FLAC/Ogg file holding *tags*."""
    targets = {
        ".m4a": "kamp_daemon.tagger.mutagen.mp4.MP4",
        ".flac": "kamp_daemon.tagger.mutagen.flac.FLAC",
        ".ogg": "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis",
    }
    f = tmp_path / name
    f.write_bytes(b"\x00" * 32)
    audio = MagicMock()
    audio.tags = dict(tags)
    with patch(targets[f.suffix], return_value=audio):
        write_tags_from_track_metadata(f, track, **kw)
    assert audio.save.called
    result: dict[str, Any] = audio.tags
    return result


class TestWriterDiscsTotalsAndDates:
    """KAMP-837: numbers come from the track; 0 is unknown and kept."""

    def test_mp3_disc_and_totals_come_from_the_track(self, tmp_path: Path) -> None:
        # Red on main: TPOS was forced to "1" and TRCK had no total.
        mp3 = _mp3_with(tmp_path / "t.mp3")
        track = _make_track(disc_number=2, total_discs=2, total_tracks=3)
        write_tags_from_track_metadata(mp3, track)
        tags = id3.ID3(str(mp3))
        assert (str(tags["TRCK"]), str(tags["TPOS"])) == ("1/3", "2/2")

    def test_mp3_unknown_disc_keeps_the_files_disc(self, tmp_path: Path) -> None:
        # Red on main: a correct "2/2" was wiped to "1".
        mp3 = _mp3_with(tmp_path / "t.mp3", TPOS="2/2")
        write_tags_from_track_metadata(mp3, _make_track(), total_tracks=5)
        assert str(id3.ID3(str(mp3))["TPOS"]) == "2/2"

    def test_mp3_unknown_number_keeps_the_files_track(self, tmp_path: Path) -> None:
        # Red on main: "0/9" replaced KAMP-836's repaired "3/12".
        mp3 = _mp3_with(tmp_path / "t.mp3", TRCK="3/12")
        write_tags_from_track_metadata(mp3, _make_track(track_number=0))
        assert str(id3.ID3(str(mp3))["TRCK"]) == "3/12"

    def test_mp3_unknown_total_keeps_the_files_total(self, tmp_path: Path) -> None:
        # Red on main: a bare "4" wiped the repaired total.
        mp3 = _mp3_with(tmp_path / "t.mp3", TRCK="4/12", TPOS="2/3")
        track = _make_track(track_number=4, disc_number=2)
        write_tags_from_track_metadata(mp3, track)
        tags = id3.ID3(str(mp3))
        assert (str(tags["TRCK"]), str(tags["TPOS"])) == ("4/12", "2/3")

    def test_the_fallback_total_is_used_only_when_nothing_knows_one(
        self, tmp_path: Path
    ) -> None:
        # New argument (the pipeline's file count for a single-disc drop).
        kept = _mp3_with(tmp_path / "k.mp3", TRCK="4/12")
        write_tags_from_track_metadata(
            kept, _make_track(track_number=4), fallback_total_tracks=9
        )
        assert str(id3.ID3(str(kept))["TRCK"]) == "4/12"
        mp3 = _mp3_with(tmp_path / "t.mp3", TRCK="4")
        write_tags_from_track_metadata(
            mp3, _make_track(track_number=4), fallback_total_tracks=9
        )
        assert str(id3.ID3(str(mp3))["TRCK"]) == "4/9"

    def test_explicit_arguments_still_win(self, tmp_path: Path) -> None:
        # Guard (passes on main): the Bandcamp branch passes 1/1 explicitly.
        mp3 = _mp3_with(tmp_path / "t.mp3", TPOS="2/2")
        track = _make_track(disc_number=2, total_discs=2, total_tracks=7)
        write_tags_from_track_metadata(
            mp3, track, total_tracks=5, disc_number=1, total_discs=1
        )
        tags = id3.ID3(str(mp3))
        assert (str(tags["TRCK"]), str(tags["TPOS"])) == ("1/5", "1")

    def test_mp3_original_date_is_written(self, tmp_path: Path) -> None:
        # Red on main: TDOR was never written by the live pipeline.
        mp3 = _mp3_with(tmp_path / "t.mp3")
        write_tags_from_track_metadata(
            mp3, _make_track(release_date="2004-05-17", original_date="2003-11-02")
        )
        tags = id3.ID3(str(mp3))
        assert (str(tags["TDRC"]), str(tags["TDOR"])) == ("2004-05-17", "2003-11-02")

    def test_a_finer_file_date_of_the_same_date_is_kept(self, tmp_path: Path) -> None:
        # Red on main: a year-only MusicBrainz date flattened the file's
        # full date (KAMP-759). Another date still wins.
        mp3 = _mp3_with(tmp_path / "t.mp3", TDRC="2001-10-22", TDOR="1999-04-01")
        write_tags_from_track_metadata(
            mp3, _make_track(release_date="2001", original_date="1999")
        )
        tags = id3.ID3(str(mp3))
        assert (str(tags["TDRC"]), str(tags["TDOR"])) == ("2001-10-22", "1999-04-01")
        other = _mp3_with(tmp_path / "o.mp3", TDRC="2001-10-22")
        write_tags_from_track_metadata(other, _make_track(release_date="2005"))
        assert str(id3.ID3(str(other))["TDRC"]) == "2005"

    def test_m4a_numbers_and_original_date(self, tmp_path: Path) -> None:
        # Red on main: disk (1, 1) and no original date.
        track = _make_track(
            disc_number=2, total_discs=2, total_tracks=3, original_date="1999"
        )
        tags = _mocked(tmp_path, "t.m4a", {}, track)
        assert tags["trkn"] == [(1, 3)] and tags["disk"] == [(2, 2)]
        assert bytes(tags["----:com.apple.iTunes:ORIGINALDATE"][0]) == b"1999"
        assert bytes(tags["----:com.apple.iTunes:ORIGINALYEAR"][0]) == b"1999"

    def test_m4a_unknown_numbers_keep_the_files(self, tmp_path: Path) -> None:
        # Red on main: trkn became (0, 0) and disk (1, 1).
        before = {"trkn": [(3, 12)], "disk": [(2, 2)]}
        tags = _mocked(tmp_path, "t.m4a", before, _make_track(track_number=0))
        assert tags["trkn"] == [(3, 12)] and tags["disk"] == [(2, 2)]

    @pytest.mark.parametrize("name", ["t.flac", "t.ogg"])
    def test_vorbis_numbers_and_original_date(self, tmp_path: Path, name: str) -> None:
        # Red on main: DISCNUMBER "1" and no original date.
        track = _make_track(
            disc_number=2, total_discs=2, total_tracks=3, original_date="1999-04-01"
        )
        tags = _mocked(tmp_path, name, {"DISCTOTAL": ["1"]}, track)
        assert tags["TRACKNUMBER"] == ["1/3"] and tags["DISCNUMBER"] == ["2/2"]
        assert tags["DISCTOTAL"] == ["2"]  # kept in step with DISCNUMBER
        assert tags["ORIGINALDATE"] == ["1999-04-01"]
        assert tags["ORIGINALYEAR"] == ["1999"]

    @pytest.mark.parametrize("name", ["t.flac", "t.ogg"])
    def test_vorbis_unknown_numbers_keep_the_files(
        self, tmp_path: Path, name: str
    ) -> None:
        # Red on main: TRACKNUMBER "0" and DISCNUMBER "1".
        before = {"TRACKNUMBER": ["3"], "TRACKTOTAL": ["12"], "DISCNUMBER": ["2/2"]}
        tags = _mocked(tmp_path, name, before, _make_track(track_number=0))
        assert tags["TRACKNUMBER"] == ["3"] and tags["TRACKTOTAL"] == ["12"]
        assert tags["DISCNUMBER"] == ["2/2"]
        # A known number with an unknown total takes the separate key's.
        tags = _mocked(tmp_path, name, before, _make_track(track_number=3))
        assert tags["TRACKNUMBER"] == ["3/12"] and tags["TRACKTOTAL"] == ["12"]


# ---------------------------------------------------------------------------
# search_release_candidates / lookup_release_by_mbid (KAMP-584)
# ---------------------------------------------------------------------------

# Shaped like real ws/2 *search* results: medium-list carries counts, never
# track listings; label-info/date/release-group are per-release optional.
SEARCH_RESULT_SHALLOW: dict[str, Any] = {
    "release-list": [
        {
            "id": "new-100",
            "title": "Great Album",
            "date": "2021-05-01",
            "ext:score": "100",
            "artist-credit": [
                {
                    "name": "Cool Artist",
                    "artist": {
                        "id": "am-1",
                        "name": "Cool Artist",
                        "sort-name": "Artist, Cool",
                    },
                }
            ],
            "release-group": {"id": "rg-1", "primary-type": "Album"},
            "label-info-list": [
                {"label": {"name": "Reissue Label"}, "catalog-number": "RL-2"}
            ],
            "medium-list": [{"format": "CD", "track-count": 10}],
        },
        {
            "id": "old-100",
            "title": "Great Album",
            "date": "1999-01-01",
            "ext:score": "100",
            "artist-credit": [
                {"name": "Cool Artist", "artist": {"name": "Cool Artist"}}
            ],
            "release-group": {"id": "rg-1", "primary-type": "Album"},
            "medium-list": [{"format": "CD", "track-count": 10}],
        },
        {
            # Minimal entry: no date, artist-credit, release-group, or label-info.
            "id": "minimal-90",
            "title": "Great Album",
            "ext:score": "90",
        },
    ]
}


class TestSearchReleaseCandidates:
    def test_single_search_call_no_hydration(self) -> None:
        """One search_releases call; get_release_by_id is never invoked."""
        with patch(
            "musicbrainzngs.search_releases", return_value=SEARCH_RESULT_SHALLOW
        ) as mock_search:
            with patch("musicbrainzngs.get_release_by_id") as mock_get:
                candidates = search_release_candidates("Cool Artist", "Great Album")

        assert mock_search.call_count == 1
        mock_get.assert_not_called()
        assert len(candidates) == 3
        assert all(c.tracks == {} for c in candidates)

    def test_score_primary_date_tiebreak_ordering(self) -> None:
        """Relevance score wins; earliest date breaks ties among equal scores."""
        with patch(
            "musicbrainzngs.search_releases", return_value=SEARCH_RESULT_SHALLOW
        ):
            candidates = search_release_candidates("Cool Artist", "Great Album")

        assert [c.mbid for c in candidates] == ["old-100", "new-100", "minimal-90"]

    def test_default_limit_is_ten(self) -> None:
        with patch(
            "musicbrainzngs.search_releases", return_value=SEARCH_RESULT_SHALLOW
        ) as mock_search:
            search_release_candidates("Cool Artist", "Great Album")

        assert mock_search.call_args.kwargs["limit"] == 10

    def test_custom_limit_forwarded(self) -> None:
        with patch(
            "musicbrainzngs.search_releases", return_value=SEARCH_RESULT_SHALLOW
        ) as mock_search:
            search_release_candidates("Cool Artist", "Great Album", limit=3)

        assert mock_search.call_args.kwargs["limit"] == 3

    def test_optional_fields_default_empty(self) -> None:
        """Per-release optional MB search fields parse to empty defaults."""
        with patch(
            "musicbrainzngs.search_releases", return_value=SEARCH_RESULT_SHALLOW
        ):
            candidates = search_release_candidates("Cool Artist", "Great Album")

        minimal = candidates[-1]
        assert minimal.mbid == "minimal-90"
        assert minimal.release_date == ""
        assert minimal.label == ""
        assert minimal.release_type == ""
        assert minimal.album_artist == ""

    def test_parsed_shallow_fields(self) -> None:
        """Fields present in search results land on the candidate."""
        with patch(
            "musicbrainzngs.search_releases", return_value=SEARCH_RESULT_SHALLOW
        ):
            candidates = search_release_candidates("Cool Artist", "Great Album")

        newest = next(c for c in candidates if c.mbid == "new-100")
        assert newest.title == "Great Album"
        assert newest.album_artist == "Cool Artist"
        assert newest.release_date == "2021-05-01"
        assert newest.label == "Reissue Label"
        assert newest.release_type == "Album"

    def test_edition_suffix_retry(self) -> None:
        """Empty first search retries with the edition suffix stripped."""
        empty: dict[str, Any] = {"release-list": []}
        with patch(
            "musicbrainzngs.search_releases",
            side_effect=[empty, SEARCH_RESULT_SHALLOW],
        ) as mock_search:
            candidates = search_release_candidates(
                "Cool Artist", "Great Album (Super Deluxe Edition)"
            )

        assert len(candidates) == 3
        assert mock_search.call_count == 2
        assert mock_search.call_args.kwargs["release"] == "Great Album"

    def test_returns_empty_list_when_nothing_found(self) -> None:
        empty: dict[str, Any] = {"release-list": []}
        with patch("musicbrainzngs.search_releases", return_value=empty):
            assert search_release_candidates("Unknown", "???") == []

    def test_skips_unparseable_candidate(self) -> None:
        """A candidate the parser rejects is skipped, not fatal."""
        broken: dict[str, Any] = {
            "release-list": [
                {"title": "No Id Here", "ext:score": "100"},  # missing "id"
                dict(SEARCH_RESULT_SHALLOW["release-list"][2]),
            ]
        }
        with patch("musicbrainzngs.search_releases", return_value=broken):
            candidates = search_release_candidates("Cool Artist", "Great Album")

        assert [c.mbid for c in candidates] == ["minimal-90"]


class TestLookupReleaseByMbid:
    def test_returns_parsed_release_with_tracks(self) -> None:
        with patch(
            "musicbrainzngs.get_release_by_id", return_value=SAMPLE_RELEASE_DETAIL
        ):
            release = lookup_release_by_mbid("abc-123")

        assert release.mbid == "abc-123"
        assert len(release.tracks) == 2

    def test_merged_mbid_returns_canonical_id(self) -> None:
        """A merged MBID resolves to the merge target; callers get the new id."""
        with patch(
            "musicbrainzngs.get_release_by_id", return_value=SAMPLE_RELEASE_DETAIL
        ):
            release = lookup_release_by_mbid("merged-away-mbid")

        assert release.mbid == "abc-123"

    def test_fails_fast_on_404(self) -> None:
        """HTTP 404 raises ReleaseNotFoundError immediately — no retry backoff."""
        not_found = musicbrainzngs.ResponseError(cause=MagicMock(code=404))
        with patch(
            "musicbrainzngs.get_release_by_id", side_effect=not_found
        ) as mock_get:
            with patch("kamp_daemon.tagger.time.sleep") as mock_sleep:
                with pytest.raises(ReleaseNotFoundError):
                    lookup_release_by_mbid("gone-mbid")

        assert mock_get.call_count == 1
        mock_sleep.assert_not_called()

    def test_release_not_found_is_a_tagging_error(self) -> None:
        """Existing except TaggingError handlers keep working."""
        assert issubclass(ReleaseNotFoundError, TaggingError)

    def test_retries_on_transient_error(self) -> None:
        """Non-404 web service errors still ride the retry backoff."""
        call_count = 0

        def flaky(*args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise musicbrainzngs.WebServiceError("503")
            return SAMPLE_RELEASE_DETAIL

        with patch("musicbrainzngs.get_release_by_id", side_effect=flaky):
            with patch("kamp_daemon.tagger.time.sleep"):
                release = lookup_release_by_mbid("abc-123")

        assert call_count == 3
        assert release.mbid == "abc-123"


# ---------------------------------------------------------------------------
# KAMP-523: provenance tag (write_sale_item_id)
# ---------------------------------------------------------------------------


class TestBandcampPathWritersNeverCreateFiles:
    """KAMP-836 closes the KAMP-789 hole on the Bandcamp tagging path."""

    def test_write_tags_from_track_metadata_refuses_a_missing_mp3(
        self, tmp_path: Path
    ) -> None:
        gone = tmp_path / "gone.mp3"
        with pytest.raises(FileNotFoundError):
            write_tags_from_track_metadata(gone, _make_track())
        assert not gone.exists()

    def test_write_sale_item_id_refuses_a_missing_mp3(self, tmp_path: Path) -> None:
        gone = tmp_path / "gone.mp3"
        with pytest.raises(FileNotFoundError):
            write_sale_item_id(gone, "123")
        assert not gone.exists()


class TestWriteSaleItemId:
    def test_mp3_roundtrip_through_scanner(self, tmp_path: Path) -> None:
        # End-to-end proof: what the tagger stamps is what the scanner reads back
        # into Track.sale_item_id and uses to link by identity.
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3)
        write_sale_item_id(mp3, "389857692")
        assert _read_mp3_tags(mp3).sale_item_id == "389857692"

    def test_empty_id_is_noop(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "01.mp3"
        _make_mp3(mp3)
        write_sale_item_id(mp3, "")
        assert _read_mp3_tags(mp3).sale_item_id == ""

    def test_m4a_sets_freeform_key(self, tmp_path: Path) -> None:
        m4a = tmp_path / "01.m4a"
        _make_m4a(m4a)
        mock_mp4 = MagicMock()
        mock_mp4.tags = {}
        with patch("kamp_daemon.tagger.mutagen.mp4.MP4", return_value=mock_mp4):
            write_sale_item_id(m4a, "S1")
        stored = mock_mp4.tags["----:com.apple.iTunes:KAMP_SALE_ITEM_ID"][0]
        assert bytes(stored) == b"S1"
        mock_mp4.save.assert_called_once()

    def test_flac_sets_vorbis_key(self, tmp_path: Path) -> None:
        flac = tmp_path / "01.flac"
        flac.write_bytes(b"fLaC")
        mock_audio = MagicMock()
        mock_audio.tags = {}
        with patch("kamp_daemon.tagger.mutagen.flac.FLAC", return_value=mock_audio):
            write_sale_item_id(flac, "S2")
        assert mock_audio.tags["KAMP_SALE_ITEM_ID"] == ["S2"]
        mock_audio.save.assert_called_once()

    def test_ogg_sets_vorbis_key(self, tmp_path: Path) -> None:
        ogg = tmp_path / "01.ogg"
        ogg.write_bytes(b"OggS")
        mock_audio = MagicMock()
        mock_audio.tags = None  # exercise the add_tags() branch

        def _add_tags() -> None:
            mock_audio.tags = {}

        mock_audio.add_tags.side_effect = _add_tags
        with patch(
            "kamp_daemon.tagger.mutagen.oggvorbis.OggVorbis", return_value=mock_audio
        ):
            write_sale_item_id(ogg, "S3")
        assert mock_audio.tags["KAMP_SALE_ITEM_ID"] == ["S3"]
        mock_audio.add_tags.assert_called_once()

    def test_unsupported_format_warns(self, tmp_path: Path) -> None:
        wav = tmp_path / "01.wav"
        wav.write_bytes(b"RIFF")
        # Should not raise — just logs a warning.
        write_sale_item_id(wav, "S4")
