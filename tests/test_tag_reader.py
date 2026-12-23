"""KAMP-836: the one tag reader behind import repair and the tag-compare harness."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

import mutagen.flac
import mutagen.id3 as id3
import mutagen.mp4
import mutagen.oggvorbis
import pytest

from kamp_core.tag_reader import read_album_tags, read_track_tags
from scripts.harness.tagcompare.reader import read_tags

MakeAudio = Callable[[Path], Path]


def _vorbis_tag(path: Path, values: dict[str, str]) -> None:
    audio: mutagen.flac.FLAC | mutagen.oggvorbis.OggVorbis = (
        mutagen.flac.FLAC(str(path))
        if path.suffix == ".flac"
        else mutagen.oggvorbis.OggVorbis(str(path))
    )
    if audio.tags is None:
        audio.add_tags()
    assert audio.tags is not None
    for key, value in values.items():
        audio.tags[key] = [value]
    audio.save()


@pytest.mark.parametrize("suffix", [".flac", ".ogg"])
def test_vorbis_totals_disc_album_artist_compilation_and_sale_id(
    tmp_path: Path, make_audio: MakeAudio, suffix: str
) -> None:
    path = make_audio(tmp_path / f"01 One{suffix}")
    _vorbis_tag(
        path,
        {
            "ALBUM": "Album",
            "ALBUMARTIST": "Band",
            "ARTIST": "Band feat. Guest",
            "TRACKNUMBER": "1/9",
            "DISCNUMBER": "1",
            "DISCTOTAL": "2",
            "COMPILATION": "1",
            "KAMP_SALE_ITEM_ID": "s-1",
            "KAMP_TEST_ID": "x-1",
        },
    )
    t = read_track_tags(path, "d/01 One" + suffix, id_tag="KAMP_TEST_ID")
    assert t.read_ok
    assert (t.track_number, t.track_total, t.disc_number, t.disc_total) == (1, 9, 1, 2)
    assert (t.album_artist, t.artist, t.compilation) == (
        "Band",
        "Band feat. Guest",
        True,
    )
    assert (t.sale_item_id, t.harness_id, t.filename_stem) == ("s-1", "x-1", "01 One")


def test_m4a_tuples_compilation_and_freeform(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    path = make_audio(tmp_path / "a.m4a")
    mp4 = mutagen.mp4.MP4(str(path))
    if mp4.tags is None:
        mp4.add_tags()
    assert mp4.tags is not None
    mp4.tags["\xa9alb"] = ["Album"]
    mp4.tags["aART"] = ["Band"]
    mp4.tags["trkn"] = [(3, 10)]
    mp4.tags["disk"] = [(2, 2)]
    mp4.tags["cpil"] = True
    mp4.tags["----:com.apple.iTunes:KAMP_SALE_ITEM_ID"] = [
        mutagen.mp4.MP4FreeForm(b"s-2")
    ]
    mp4.save()
    t = read_track_tags(path, "a.m4a")
    assert (t.track_number, t.track_total, t.disc_number, t.disc_total) == (3, 10, 2, 2)
    assert (t.album, t.album_artist, t.compilation, t.sale_item_id) == (
        "Album",
        "Band",
        True,
        "s-2",
    )
    assert t.duration is not None and t.duration > 0


def test_mp3_raw_album_artist_and_tcmp(tmp_path: Path, make_audio: MakeAudio) -> None:
    path = make_audio(tmp_path / "a.mp3")
    tags = id3.ID3(str(path))
    tags.add(id3.TPE1(encoding=3, text=["Solo"]))
    tags.add(id3.TCMP(encoding=3, text=["1"]))
    tags.save(str(path))
    t = read_track_tags(path, "a.mp3")
    # The raw TPE2, not the scanner's fallback to the track artist.
    assert (t.album_artist, t.artist, t.compilation) == ("", "Solo", True)
    assert t.duration is None  # fake MPEG data has no length


@pytest.mark.parametrize("suffix", [".mp3", ".flac", ".ogg", ".m4a"])
def test_a_zero_byte_file_is_unknown_not_blank(tmp_path: Path, suffix: str) -> None:
    # KAMP-798: a cloud placeholder has no header but is not "untagged".
    path = tmp_path / f"placeholder{suffix}"
    path.write_bytes(b"")
    assert read_track_tags(path, path.name).read_ok is False


def test_the_harness_reader_shares_the_zero_byte_rule(tmp_path: Path) -> None:
    path = tmp_path / "placeholder.mp3"
    path.write_bytes(b"")
    t = read_tags(path, "placeholder.mp3", "h1")
    assert t.read_ok is False and t.harness_id == "h1"


@pytest.mark.parametrize("name", ["missing.mp3", "broken.flac", "broken.ogg", "x.wav"])
def test_unreadable_files_are_unknown(tmp_path: Path, name: str) -> None:
    path = tmp_path / name
    if name.startswith("broken") or name.endswith(".wav"):
        path.write_bytes(b"not audio at all")
    assert read_track_tags(path, name).read_ok is False


def test_an_mp3_without_an_id3_header_is_readable_and_blank(tmp_path: Path) -> None:
    path = tmp_path / "bare.mp3"
    path.write_bytes(b"\xff\xfb" * 64)
    t = read_track_tags(path, "bare.mp3")
    assert t.read_ok and t.album == "" and t.track_number is None


def test_read_album_tags_keys_on_posix_paths_relative_to_the_item(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    item = tmp_path / "Album"
    files = [
        make_audio(item / "CD1" / "01 a.mp3"),
        make_audio(item / "CD2" / "01 b.flac"),
    ]
    tracks = read_album_tags(item, files)
    assert [t.rel_path for t in tracks] == ["CD1/01 a.mp3", "CD2/01 b.flac"]
    assert all(t.read_ok for t in tracks)
