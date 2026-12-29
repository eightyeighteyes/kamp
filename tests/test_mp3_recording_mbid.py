"""KAMP-860: one MP3 frame for the recording MBID, agreed by every writer/reader.

The tagger wrote ``TXXX:MusicBrainz Recording Id`` while the scanner read only
``TXXX:MusicBrainz Track Id``, so ``mb_recording_id`` stayed empty for every MP3
Kamp had tagged itself. The canonical frame is now Picard's
``UFID:http://musicbrainz.org``; both TXXX spellings stay readable.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator

import mutagen.flac
import mutagen.id3 as id3
import mutagen.mp4
import pytest

from kamp_core.library import (
    LibraryIndex,
    LibraryScanner,
    write_track_mbid_to_file,
)
from kamp_core.mp3_recording_mbid import read_recording_mbid, set_recording_mbid
from kamp_core.tag_reader import read_track_tags
from kamp_daemon.ext.types import TrackMetadata
from kamp_daemon.tagger import write_tags_from_track_metadata

UFID_KEY = "UFID:http://musicbrainz.org"
REC = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def index(tmp_path: Path) -> Iterator[LibraryIndex]:
    idx = LibraryIndex(tmp_path / "db.sqlite")
    yield idx
    idx.close()


def _blank_mp3(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfb" * 64)
    t = id3.ID3()
    t["TALB"] = id3.TALB(encoding=3, text="Album")
    t["TPE1"] = id3.TPE1(encoding=3, text="Artist")
    t["TIT2"] = id3.TIT2(encoding=3, text="Song")
    t.save(str(path))


def _legacy(path: Path, desc: str, value: str) -> None:
    tags = id3.ID3(str(path))
    tags.add(id3.TXXX(encoding=3, desc=desc, text=value))
    tags.save(str(path))


def _scan(index: LibraryIndex, lib: Path) -> str:
    LibraryScanner(index).scan(lib)
    track = index.get_track_by_path(next(lib.glob("*.mp3")))
    assert track is not None
    return track.mb_recording_id


def _meta(mbid: str = REC) -> TrackMetadata:
    return TrackMetadata(
        title="Song",
        artist="Artist",
        album="Album",
        album_artist="Artist",
        release_date="2023",
        track_number=1,
        mbid=mbid,
        release_mbid="rel",
        release_group_mbid="rg",
    )


class TestHelper:
    def test_set_writes_the_picard_ufid_frame(self) -> None:
        tags = id3.ID3()
        set_recording_mbid(tags, REC)
        assert tags[UFID_KEY].data == REC.encode()
        assert read_recording_mbid(tags) == REC

    def test_set_removes_both_legacy_frames(self) -> None:
        tags = id3.ID3()
        tags.add(id3.TXXX(encoding=3, desc="MusicBrainz Recording Id", text="old"))
        tags.add(id3.TXXX(encoding=3, desc="MusicBrainz Track Id", text="old2"))
        set_recording_mbid(tags, REC)
        assert "TXXX:MusicBrainz Recording Id" not in tags
        assert "TXXX:MusicBrainz Track Id" not in tags
        assert read_recording_mbid(tags) == REC

    def test_set_replaces_a_previous_ufid(self) -> None:
        tags = id3.ID3()
        set_recording_mbid(tags, "first")
        set_recording_mbid(tags, REC)
        assert read_recording_mbid(tags) == REC

    def test_set_leaves_a_foreign_ufid_alone(self) -> None:
        tags = id3.ID3()
        tags.add(id3.UFID(owner="http://example.com", data=b"other"))
        set_recording_mbid(tags, REC)
        assert tags["UFID:http://example.com"].data == b"other"

    def test_ufid_wins_over_legacy_frames(self) -> None:
        tags = id3.ID3()
        tags.add(id3.TXXX(encoding=3, desc="MusicBrainz Recording Id", text="legacy"))
        tags.add(id3.UFID(owner="http://musicbrainz.org", data=REC.encode()))
        assert read_recording_mbid(tags) == REC

    def test_recording_id_frame_wins_over_track_id_frame(self) -> None:
        tags = id3.ID3()
        tags.add(id3.TXXX(encoding=3, desc="MusicBrainz Track Id", text="track"))
        tags.add(id3.TXXX(encoding=3, desc="MusicBrainz Recording Id", text="rec"))
        assert read_recording_mbid(tags) == "rec"

    def test_a_ufid_of_another_owner_is_not_a_recording_id(self) -> None:
        tags = id3.ID3()
        tags.add(id3.UFID(owner="http://example.com", data=b"other"))
        assert read_recording_mbid(tags) == ""

    def test_nothing_reads_as_empty(self) -> None:
        assert read_recording_mbid(id3.ID3()) == ""


class TestRoundTrip:
    def test_a_tagger_written_recording_id_is_scanned(
        self, tmp_path: Path, index: LibraryIndex
    ) -> None:
        lib = tmp_path / "lib"
        mp3 = lib / "01.mp3"
        _blank_mp3(mp3)
        write_tags_from_track_metadata(mp3, _meta(), total_tracks=1)
        assert _scan(index, lib) == REC

    def test_the_release_tagger_write_site_is_scanned(
        self, tmp_path: Path, index: LibraryIndex
    ) -> None:
        from kamp_daemon.tagger import ReleaseInfo, TrackInfo, _write_mp3_tags

        lib = tmp_path / "lib"
        mp3 = lib / "01.mp3"
        _blank_mp3(mp3)
        release = ReleaseInfo(
            mbid="rel",
            release_group_mbid="rg",
            title="Album",
            artist="Artist",
            album_artist="Artist",
            release_date="2020",
            tracks={},
        )
        track = TrackInfo(
            number=1,
            disc=1,
            title="Song",
            recording_mbid=REC,
            total_tracks=1,
        )
        _write_mp3_tags(mp3, release, track)
        assert _scan(index, lib) == REC

    def test_write_track_mbid_to_file_is_scanned(
        self, tmp_path: Path, index: LibraryIndex
    ) -> None:
        lib = tmp_path / "lib"
        mp3 = lib / "01.mp3"
        _blank_mp3(mp3)
        write_track_mbid_to_file(mp3, mb_recording_id=REC)
        assert _scan(index, lib) == REC

    def test_write_track_mbid_replaces_a_legacy_value(
        self, tmp_path: Path, index: LibraryIndex
    ) -> None:
        lib = tmp_path / "lib"
        mp3 = lib / "01.mp3"
        _blank_mp3(mp3)
        _legacy(mp3, "MusicBrainz Track Id", "stale")
        write_track_mbid_to_file(mp3, mb_recording_id=REC)
        tags = id3.ID3(str(mp3))
        assert "TXXX:MusicBrainz Track Id" not in tags
        assert _scan(index, lib) == REC

    @pytest.mark.parametrize(
        "desc", ["MusicBrainz Recording Id", "MusicBrainz Track Id"]
    )
    def test_a_legacy_tagged_file_is_still_read(
        self, tmp_path: Path, index: LibraryIndex, desc: str
    ) -> None:
        lib = tmp_path / "lib"
        mp3 = lib / "01.mp3"
        _blank_mp3(mp3)
        _legacy(mp3, desc, "legacy-id")
        assert _scan(index, lib) == "legacy-id"

    def test_the_value_survives_a_second_scan(
        self, tmp_path: Path, index: LibraryIndex
    ) -> None:
        lib = tmp_path / "lib"
        mp3 = lib / "01.mp3"
        _blank_mp3(mp3)
        write_track_mbid_to_file(mp3, mb_recording_id=REC)
        assert _scan(index, lib) == REC
        st = mp3.stat()
        os.utime(mp3, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        assert _scan(index, lib) == REC

    def test_the_scanner_records_mb_provenance_for_the_write(
        self, tmp_path: Path, index: LibraryIndex
    ) -> None:
        lib = tmp_path / "lib"
        mp3 = lib / "01.mp3"
        _blank_mp3(mp3)
        index.add_pending_tag_sources([(mp3, "mb_recording_id", "mb")])
        write_track_mbid_to_file(mp3, mb_recording_id=REC)
        _scan(index, lib)
        track = index.get_track_by_path(mp3)
        assert track is not None
        assert index.tag_sources(track.id)["mb_recording_id"] == "mb"

    def test_the_tag_reader_agrees_with_the_scanner(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "01.mp3"
        _blank_mp3(mp3)
        write_tags_from_track_metadata(mp3, _meta(), total_tracks=1)
        assert read_track_tags(mp3, "01.mp3").recording_mbid == REC

    def test_no_mbid_writes_no_frame(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "01.mp3"
        _blank_mp3(mp3)
        write_tags_from_track_metadata(mp3, _meta(mbid=""), total_tracks=1)
        tags = id3.ID3(str(mp3))
        assert UFID_KEY not in tags
        assert "TXXX:MusicBrainz Recording Id" not in tags


class TestOtherFormatsUnchanged:
    def test_m4a_keeps_its_freeform_atom(self, tmp_path: Path) -> None:
        from unittest.mock import MagicMock, patch

        # A real container is not needed: only the atom name and payload matter.
        fake = MagicMock()
        fake.tags = {}
        path = tmp_path / "a.m4a"
        path.write_bytes(b"\x00" * 32)
        with patch.object(mutagen.mp4, "MP4", return_value=fake):
            write_track_mbid_to_file(path, mb_recording_id=REC)
        atom = fake.tags["----:com.apple.iTunes:MusicBrainz Track Id"]
        assert bytes(atom[0]) == REC.encode()

    def test_flac_keeps_its_vorbis_comment(self, tmp_path: Path) -> None:
        from unittest.mock import MagicMock, patch

        fake = MagicMock()
        fake.tags = {}
        path = tmp_path / "a.flac"
        path.write_bytes(b"\x00" * 32)
        with patch.object(mutagen.flac, "FLAC", return_value=fake):
            write_track_mbid_to_file(path, mb_recording_id=REC)
        assert fake.tags["MUSICBRAINZ_TRACKID"] == [REC]
