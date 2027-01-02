"""The one field writer behind every in-app tag edit (KAMP-848).

``write_fields_to_file`` takes ``tracks`` column names and dispatches to the
per-field writers. Real containers throughout: a mocked mutagen object can't
show a write round-trips.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import mutagen
import mutagen.id3 as id3
import mutagen.mp4
import pytest

from kamp_core.detail_tags import TEXT_TAGS
from kamp_core.library import (
    FILE_FIELDS,
    read_indexable_track,
    write_album_tags_to_file,
    write_fields_to_file,
)
from kamp_core.tag_provenance import DETAIL_FIELDS
from kamp_core.tag_reader import read_track_tags
from kamp_core.tag_writer import TagWriteRefused, write_track_fields

SUFFIXES = (".mp3", ".flac", ".ogg", ".m4a")

ALL_FIELDS: dict[str, Any] = {
    "title": "New Title",
    "artist": "New Artist",
    "album": "New Album",
    "album_artist": "New Album Artist",
    "release_date": "2021-03-04",
    "label": "New Label",
    "genres": ["Ambient", "Dub Techno"],
    "mb_release_id": "rel-new",
    "mb_recording_id": "rec-new",
    "track_number": 7,
    "disc_number": 2,
    # KAMP-850
    "track_total": 12,
    "disc_total": 3,
    "compilation": True,
    "original_date": "1969-09",
    "mb_release_group_id": "11111111-1111-4111-8111-111111111111",
    "mb_artist_ids": "22222222-2222-4222-8222-222222222222;"
    " 33333333-3333-4333-8333-333333333333",
    "composer": "One; Two",
    "sort_artist": "Artist, New",
    "sort_album_artist": "Album Artist, New",
    "sort_album": "Album, New",
    "sort_title": "Title, New",
    "isrc": "GBAYE0601690",
    "catalog_number": "CAT 1",
}


def test_every_detail_field_has_a_writer() -> None:
    assert set(DETAIL_FIELDS) <= set(ALL_FIELDS) == set(FILE_FIELDS)


@pytest.fixture(params=SUFFIXES)
def audio(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    make_audio: Callable[[Path], Path],
) -> Path:
    """An untagged file of each format (its container has no tag block yet)."""
    return make_audio(tmp_path / f"track{request.param}")


def _damaged_mp3(path: Path) -> bytes:
    """An MP3 whose ID3 header claims a version mutagen refuses to parse."""
    data = b"ID3\x09\x00\x00\x00\x00\x00\x10" + b"\x00" * 16 + b"\xff\xfb" * 64
    path.write_bytes(data)
    return data


class TestWriteNumberTags:
    def test_untagged_file_gets_both_numbers(self, audio: Path) -> None:
        write_fields_to_file(audio, {"track_number": 5, "disc_number": 2})

        tags = read_track_tags(audio)
        assert (tags.track_number, tags.disc_number) == (5, 2)

    def test_totals_survive_a_number_change(self, audio: Path) -> None:
        write_track_fields(
            audio,
            {"track_number": 1, "track_total": 12, "disc_number": 1, "disc_total": 2},
        )

        write_fields_to_file(audio, {"track_number": 9, "disc_number": 2})

        tags = read_track_tags(audio)
        assert (tags.track_number, tags.track_total) == (9, 12)
        assert (tags.disc_number, tags.disc_total) == (2, 2)

    def test_an_omitted_number_is_left_alone(self, audio: Path) -> None:
        write_fields_to_file(audio, {"track_number": 5, "disc_number": 2})

        write_fields_to_file(audio, {"track_number": 6})

        tags = read_track_tags(audio)
        assert (tags.track_number, tags.disc_number) == (6, 2)

    def test_the_scanner_reads_the_number_back(self, audio: Path) -> None:
        write_fields_to_file(audio, {"track_number": 5, "disc_number": 2})

        track = read_indexable_track(audio)
        assert track is not None
        assert (track.track_number, track.disc_number) == (5, 2)


class TestWriteFields:
    def test_every_field_round_trips(self, audio: Path) -> None:
        write_fields_to_file(audio, ALL_FIELDS)

        track = read_indexable_track(audio)
        assert track is not None
        for name, value in ALL_FIELDS.items():
            assert getattr(track, name) == value, name

    def test_only_the_named_field_changes(self, audio: Path) -> None:
        write_fields_to_file(audio, ALL_FIELDS)

        write_fields_to_file(audio, {"album_artist": "Someone Else"})

        track = read_indexable_track(audio)
        assert track is not None
        assert track.album_artist == "Someone Else"
        for name in ALL_FIELDS.keys() - {"album_artist"}:
            assert getattr(track, name) == ALL_FIELDS[name], name

    @pytest.mark.parametrize(
        "name,empty",
        [
            ("release_date", ""),
            ("label", ""),
            ("genres", []),
            ("mb_release_id", ""),
            ("mb_recording_id", ""),
            ("compilation", False),
            *((name, "") for name in TEXT_TAGS),
        ],
    )
    def test_an_empty_value_clears(self, audio: Path, name: str, empty: Any) -> None:
        write_fields_to_file(audio, ALL_FIELDS)

        write_fields_to_file(audio, {name: empty})

        track = read_indexable_track(audio)
        assert track is not None
        assert getattr(track, name) == empty

    def test_a_cleared_mbid_leaves_no_tag_behind(self, audio: Path) -> None:
        """Older spellings are read when the first is missing, so clearing only
        that one would bring the old id back."""
        old = "44444444-4444-4444-8444-444444444444"
        if audio.suffix == ".mp3":
            tags = id3.ID3(str(audio))
            for desc in ("Release Id", "Recording Id", "Track Id"):
                tags.add(id3.TXXX(encoding=3, desc=f"MusicBrainz {desc}", text=[old]))
            tags.save(str(audio))
        elif audio.suffix == ".m4a":
            mp4: Any = mutagen.mp4.MP4(str(audio))
            mp4["----:com.apple.iTunes:MusicBrainz Release Id"] = [
                mutagen.mp4.MP4FreeForm(old.encode())
            ]
            mp4.save()
        else:
            vorbis: Any = mutagen.File(str(audio))
            vorbis["MUSICBRAINZ_RECORDINGID"] = [old]
            vorbis.save()

        write_fields_to_file(audio, {"mb_release_id": "", "mb_recording_id": ""})

        track, raw = read_indexable_track(audio), read_track_tags(audio)
        assert track is not None
        assert (track.mb_release_id, track.mb_recording_id) == ("", "")
        assert (raw.release_mbid, raw.recording_mbid) == ("", "")
        assert b"MusicBrainz" not in audio.read_bytes()
        assert b"musicbrainz_" not in audio.read_bytes().lower()

    def test_a_total_and_its_number_land_in_one_write(self, audio: Path) -> None:
        """In two, the total would be written before there is a number."""
        write_fields_to_file(audio, {"track_total": 9, "track_number": 4})
        tags = read_track_tags(audio)
        assert (tags.track_number, tags.track_total) == (4, 9)

    def test_a_total_with_no_number_is_logged_not_invented(
        self, audio: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        write_fields_to_file(audio, {"disc_total": 2})
        tags = read_track_tags(audio)
        assert (tags.disc_number, tags.disc_total) == (None, None)
        assert "disc_total" in caplog.text

    def test_none_leaves_a_field_alone(self, audio: Path) -> None:
        write_fields_to_file(audio, ALL_FIELDS)

        write_fields_to_file(audio, {"label": None, "title": "Only This"})

        track = read_indexable_track(audio)
        assert track is not None
        assert (track.label, track.title) == ("New Label", "Only This")

    def test_an_unknown_field_writes_nothing(self, audio: Path) -> None:
        before = audio.read_bytes()

        with pytest.raises(ValueError, match="bpm"):
            write_fields_to_file(audio, {"title": "New", "bpm": 120})

        assert audio.read_bytes() == before

    def test_a_missing_file_is_not_created(self, tmp_path: Path) -> None:
        # KAMP-789: a tag writer must never mint a tag-only stub.
        gone = tmp_path / "gone.mp3"
        for fields in ({"track_number": 1}, {"title": "x"}, {"album": "x"}):
            with pytest.raises(FileNotFoundError):
                write_fields_to_file(gone, fields)
        assert not gone.exists()

    def test_a_damaged_header_stops_the_write_before_any_other_field(
        self, tmp_path: Path
    ) -> None:
        """Numbers go first: their strict load refuses what the others start over."""
        mp3 = tmp_path / "damaged.mp3"
        before = _damaged_mp3(mp3)

        with pytest.raises(TagWriteRefused):
            write_fields_to_file(mp3, {"title": "New", "track_number": 3})

        assert mp3.read_bytes() == before

    def test_a_queued_detail_never_starts_a_damaged_block_over(
        self, tmp_path: Path
    ) -> None:
        """What a deferred drain writes, with a lenient field beside it."""
        mp3 = tmp_path / "damaged.mp3"
        before = _damaged_mp3(mp3)

        with pytest.raises(TagWriteRefused):
            write_fields_to_file(mp3, {"label": "New", "composer": "New"})

        assert mp3.read_bytes() == before

    def test_it_calls_the_writers_by_their_module_names(self, tmp_path: Path) -> None:
        """Endpoint tests patch kamp_core.library.write_*; the patch must land."""
        with (
            patch("kamp_core.library.write_title_to_file") as title,
            patch("kamp_core.library.write_artist_to_file") as artist,
            patch("kamp_core.library.write_meta_tags_to_file") as meta,
        ):
            write_fields_to_file(
                tmp_path / "x.mp3", {"title": "T", "artist": "A", "label": "L"}
            )
        title.assert_called_once_with(tmp_path / "x.mp3", "T")
        artist.assert_called_once_with(tmp_path / "x.mp3", "A")
        assert meta.call_args.kwargs["label"] == "L"


class TestAlbumTagsWriterOptionalFields:
    def test_album_alone_keeps_the_album_artist(self, audio: Path) -> None:
        write_album_tags_to_file(audio, "Album", "Band")

        write_album_tags_to_file(audio, "Renamed", None)

        track = read_indexable_track(audio)
        assert track is not None
        assert (track.album, track.album_artist) == ("Renamed", "Band")

    def test_the_raw_frame_is_absent_not_empty(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "t.mp3"
        mp3.write_bytes(b"\xff\xfb" * 64)
        id3.ID3().save(str(mp3))

        write_album_tags_to_file(mp3, None, "Band")

        assert "TALB" not in id3.ID3(str(mp3))
