"""KAMP-834: the tag-compare reader, its writer and the harness stamp."""

from __future__ import annotations

import struct
from pathlib import Path

import mutagen.flac
import mutagen.id3 as id3
import pytest

from kamp_core.album_tags import TrackTags
from scripts.harness.tagcompare.reader import (
    read_tags,
    write_fake_mp3,
    write_mp3_tags,
    write_silent_mp3,
)
from scripts.harness.tagcompare.stamp import read_stamp, write_stamp


def _fake_flac(path: Path) -> None:
    """A FLAC header with only a STREAMINFO block (as test_harness_media)."""
    packed = (44100 << 44) | (1 << 41) | (15 << 36) | 44100
    info = struct.pack(">HH", 4096, 4096) + b"\x00" * 6 + struct.pack(">Q", packed)
    info += b"\x00" * 16
    path.write_bytes(b"fLaC" + bytes([0x80]) + len(info).to_bytes(3, "big") + info)


def test_mp3_totals_disc_and_ufid_are_read(tmp_path: Path) -> None:
    path = tmp_path / "a.mp3"
    write_fake_mp3(path)
    tags = id3.ID3(str(path))
    tags.add(id3.TALB(encoding=3, text=["Druqs"]))
    tags.add(id3.TPE1(encoding=3, text=["Aphex Twin"]))
    tags.add(id3.TRCK(encoding=3, text=["5/15"]))
    tags.add(id3.TPOS(encoding=3, text=["2/2"]))
    tags.add(id3.TDRC(encoding=3, text=["2001-10-22"]))
    tags.add(id3.UFID(owner="http://musicbrainz.org", data=b"rec-1"))
    tags.add(id3.TXXX(encoding=3, desc="MusicBrainz Album Id", text=["rel-1"]))
    tags.save(str(path))

    t = read_tags(path, "x/a.mp3", "h1")
    assert (t.track_number, t.track_total, t.disc_number, t.disc_total) == (
        5,
        15,
        2,
        2,
    )
    assert (t.album, t.artist, t.date) == ("Druqs", "Aphex Twin", "2001-10-22")
    assert t.recording_mbid == "rec-1" and t.release_mbid == "rel-1"
    assert t.shown_album_artist == "Aphex Twin"
    assert (t.rel_path, t.harness_id, t.filename_stem, t.read_ok) == (
        "x/a.mp3",
        "h1",
        "a",
        True,
    )


def test_kamps_txxx_recording_id_is_read_too(tmp_path: Path) -> None:
    path = tmp_path / "a.mp3"
    write_fake_mp3(path)
    tags = id3.ID3(str(path))
    tags.add(id3.TXXX(encoding=3, desc="MusicBrainz Recording Id", text=["rec-k"]))
    tags.save(str(path))
    assert read_tags(path, "a.mp3").recording_mbid == "rec-k"


def test_an_mp3_without_a_tag_is_readable_and_blank(tmp_path: Path) -> None:
    path = tmp_path / "bare.mp3"
    path.write_bytes(b"\xff\xfb" * 64)
    t = read_tags(path, "bare.mp3")
    assert t.read_ok and t.album == "" and t.track_number is None


def test_flac_vorbis_totals_are_read(tmp_path: Path) -> None:
    path = tmp_path / "a.flac"
    _fake_flac(path)
    audio = mutagen.flac.FLAC(str(path))
    audio.add_tags()
    assert audio.tags is not None
    audio.tags["ALBUM"] = ["Foundation Ska"]
    audio.tags["TRACKNUMBER"] = ["3"]
    audio.tags["TRACKTOTAL"] = ["20"]
    audio.tags["DISCNUMBER"] = ["1"]
    audio.tags["TOTALDISCS"] = ["2"]
    audio.tags["MUSICBRAINZ_TRACKID"] = ["rec-f"]
    audio.save()
    t = read_tags(path, "a.flac")
    assert (t.album, t.track_number, t.track_total) == ("Foundation Ska", 3, 20)
    assert (t.disc_number, t.disc_total, t.recording_mbid) == (1, 2, "rec-f")


@pytest.mark.parametrize("name", ["missing.mp3", "broken.flac", "notes.txt"])
def test_a_read_error_is_unknown_not_blank(tmp_path: Path, name: str) -> None:
    path = tmp_path / name
    if name == "broken.flac":
        path.write_bytes(b"not a flac")
    t = read_tags(path, name, "h9")
    assert t.read_ok is False
    assert t.harness_id == "h9"


def test_the_writer_and_reader_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "c.mp3"
    write_fake_mp3(path)
    want = TrackTags(
        rel_path="c.mp3",
        album="Clean",
        album_artist="Band",
        artist="Band",
        title="One",
        track_number=1,
        track_total=4,
        disc_number=1,
        disc_total=1,
        date="2004-05-17",
        original_date="2003",
        release_mbid="rel",
        release_group_mbid="rg",
        recording_mbid="rec",
    )
    write_mp3_tags(path, want)
    got = read_tags(path, "c.mp3")
    for name in ("album", "title", "track_total", "original_date", "recording_mbid"):
        assert getattr(got, name) == getattr(want, name)
    write_mp3_tags(path, want, drop=("track_number",))
    assert read_tags(path, "c.mp3").track_number is None


# ---------------------------------------------------------------- stamp


def test_the_stamp_round_trips_and_keeps_id3v23(tmp_path: Path) -> None:
    path = tmp_path / "v23.mp3"
    path.write_bytes(b"\xff\xfb" * 64)
    tags = id3.ID3()
    tags.add(id3.TALB(encoding=1, text=["Old Album"]))
    tags.save(str(path), v2_version=3)

    write_stamp(path, "007-03")

    assert read_stamp(path) == "007-03"
    reread = id3.ID3(str(path))
    assert reread.version[:2] == (2, 3)
    assert str(reread["TALB"]) == "Old Album"
    assert read_tags(path, "v23.mp3").harness_id == "007-03"


def test_flac_stamp_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "a.flac"
    _fake_flac(path)
    write_stamp(path, "001-01")
    assert read_stamp(path) == "001-01"


def test_an_unstamped_or_unreadable_file_has_no_stamp(tmp_path: Path) -> None:
    path = tmp_path / "a.mp3"
    write_fake_mp3(path)
    assert read_stamp(path) == ""
    assert read_stamp(tmp_path / "missing.mp3") == ""
    with pytest.raises(ValueError):
        write_stamp(tmp_path / "a.wav", "x")


# ------------------------------------------------- silent MP3 (KAMP-854)


@pytest.mark.parametrize("ms", [2_000, 3_500])
def test_a_silent_mp3_has_real_frames_of_the_asked_length(
    tmp_path: Path, ms: int
) -> None:
    # beets reads files through mediafile/mutagen.File, which parses the
    # MPEG stream and refuses the fake MP3s; this one has real frames.
    import mutagen.mp3

    path = tmp_path / "s.mp3"
    write_silent_mp3(path, ms)
    audio = mutagen.mp3.MP3(str(path))
    # Frame-quantised (1152 samples = 26 ms), far inside beets' 10 s grace.
    assert abs(audio.info.length * 1000 - ms) < 60
    assert audio.info.bitrate == 32000 and audio.info.sample_rate == 44100
    # And the harness can still tag, stamp and read it.
    write_mp3_tags(path, TrackTags(rel_path="", title="Quiet"))
    write_stamp(path, "C1-001")
    assert read_tags(path, "s.mp3").title == "Quiet"
    assert read_stamp(path) == "C1-001"


def test_mutagen_refuses_the_fake_mp3_the_silent_one_replaces(
    tmp_path: Path,
) -> None:
    # Positive control: why beets controls need write_silent_mp3.
    import mutagen.mp3

    path = tmp_path / "f.mp3"
    write_fake_mp3(path)
    with pytest.raises(Exception):
        mutagen.mp3.MP3(str(path))
