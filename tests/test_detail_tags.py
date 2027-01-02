"""KAMP-850: the detail fields, written and read back in real files."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import mutagen.flac
import mutagen.id3 as id3
import mutagen.mp4
import mutagen.oggvorbis
import pytest

from kamp_core import detail_tags
from kamp_core.tag_provenance import DETAIL_FIELDS
from kamp_core.tag_reader import read_track_tags
from kamp_core.tag_writer import (
    TagWriteRefused,
    read_file_details,
    write_detail_fields,
    write_track_fields,
)

MakeAudio = Callable[[Path], Path]
SUFFIXES = (".mp3", ".flac", ".ogg", ".m4a")
ID_A = "11111111-1111-4111-8111-111111111111"
ID_B = "22222222-2222-4222-8222-222222222222"

VALUES: dict[str, str] = {
    "original_date": "1969-09-26",
    "mb_release_group_id": ID_A,
    "mb_artist_ids": f"{ID_A}; {ID_B}",
    "composer": "Lennon; McCartney",
    "sort_artist": "Beatles, The",
    "sort_album_artist": "Beatles, The",
    "sort_album": "Abbey Road",
    "sort_title": "Sun; Here Comes the",
    "isrc": "GBAYE0601690; GBAYE0601691",
    "catalog_number": "PCS 7088; SO-383",
}


@pytest.fixture(params=SUFFIXES)
def audio(
    request: pytest.FixtureRequest, tmp_path: Path, make_audio: MakeAudio
) -> Path:
    return make_audio(tmp_path / f"a{request.param}")


def raw(path: Path) -> dict[str, Any]:
    """Every tag as plain mutagen holds it, without Kamp's reader."""
    if path.suffix == ".mp3":
        return {
            k: [str(t) for t in getattr(f, "text", [])]
            for k, f in id3.ID3(str(path)).items()
        }
    if path.suffix == ".m4a":
        return {
            k: [bytes(x).decode() if isinstance(x, bytes) else x for x in v]
            for k, v in (mutagen.mp4.MP4(str(path)).tags or {}).items()
            if isinstance(v, list)
        }
    return {k.upper(): v for k, v in dict(_vorbis(path).tags or {}).items()}


def _vorbis(path: Path) -> Any:
    if path.suffix == ".flac":
        return mutagen.flac.FLAC(str(path))
    return mutagen.oggvorbis.OggVorbis(str(path))


def put_raw(path: Path, mp3: Any, vorbis: dict[str, Any], m4a: dict[str, Any]) -> None:
    """Tag *path* as another program would."""
    if path.suffix == ".mp3":
        tags = id3.ID3(str(path))
        for frame in mp3:
            tags.add(frame)
        tags.save(str(path))
        return
    audio: Any = mutagen.mp4.MP4(str(path)) if path.suffix == ".m4a" else _vorbis(path)
    if audio.tags is None:
        audio.add_tags()
    for key, value in (m4a if path.suffix == ".m4a" else vorbis).items():
        audio.tags[key] = value
    audio.save()


def free(*values: str) -> list[Any]:
    return [mutagen.mp4.MP4FreeForm(v.encode()) for v in values]


def test_the_table_names_every_detail_field() -> None:
    totals_and_flag = ("track_total", "disc_total", "compilation")
    assert (*totals_and_flag, *detail_tags.TEXT_TAGS) == DETAIL_FIELDS


def test_every_field_round_trips(audio: Path) -> None:
    written = write_detail_fields(audio, VALUES)

    assert set(written) == set(VALUES)
    assert read_file_details(audio).texts == VALUES


@pytest.mark.parametrize("name", sorted(VALUES))
def test_one_field_writes_clears_and_disturbs_nothing(audio: Path, name: str) -> None:
    write_track_fields(audio, {"album": "Kept", "track_number": 3, "track_total": 9})
    bare = raw(audio)

    write_detail_fields(audio, {name: VALUES[name]})
    texts = read_file_details(audio).texts
    assert {n: v for n, v in texts.items() if v} == {name: VALUES[name]}

    write_detail_fields(audio, {name: ""})
    assert raw(audio) == bare


def test_a_second_write_leaves_the_bytes_alone(audio: Path) -> None:
    write_detail_fields(audio, VALUES)
    before = (audio.read_bytes(), audio.stat().st_mtime_ns)

    assert write_detail_fields(audio, VALUES) == ()

    assert (audio.read_bytes(), audio.stat().st_mtime_ns) == before


def test_the_tag_names_are_picards(audio: Path) -> None:
    write_detail_fields(audio, VALUES)
    tags = raw(audio)
    tags.pop("ENCODER", None)  # the Ogg fixture's own
    itunes = "----:com.apple.iTunes:"
    names = {
        ".mp3": {
            "TDOR": [VALUES["original_date"]],
            "TXXX:MusicBrainz Release Group Id": [ID_A],
            "TXXX:MusicBrainz Artist Id": [ID_A, ID_B],
            "TCOM": ["Lennon", "McCartney"],
            "TSOP": ["Beatles, The"],
            "TSO2": ["Beatles, The"],
            "TSOA": ["Abbey Road"],
            "TSOT": ["Sun; Here Comes the"],
            "TSRC": ["GBAYE0601690", "GBAYE0601691"],
            "TXXX:CATALOGNUMBER": ["PCS 7088", "SO-383"],
        },
        ".m4a": {
            f"{itunes}ORIGINALDATE": [VALUES["original_date"]],
            f"{itunes}ORIGINALYEAR": ["1969"],
            f"{itunes}MusicBrainz Release Group Id": [ID_A],
            f"{itunes}MusicBrainz Artist Id": [ID_A, ID_B],
            "\xa9wrt": ["Lennon", "McCartney"],
            "soar": ["Beatles, The"],
            "soaa": ["Beatles, The"],
            "soal": ["Abbey Road"],
            "sonm": ["Sun; Here Comes the"],
            f"{itunes}ISRC": ["GBAYE0601690", "GBAYE0601691"],
            f"{itunes}CATALOGNUMBER": ["PCS 7088", "SO-383"],
        },
    }
    vorbis = {
        "ORIGINALDATE": [VALUES["original_date"]],
        "ORIGINALYEAR": ["1969"],
        "MUSICBRAINZ_RELEASEGROUPID": [ID_A],
        "MUSICBRAINZ_ARTISTID": [ID_A, ID_B],
        "COMPOSER": ["Lennon", "McCartney"],
        "ARTISTSORT": ["Beatles, The"],
        "ALBUMARTISTSORT": ["Beatles, The"],
        "ALBUMSORT": ["Abbey Road"],
        "TITLESORT": ["Sun; Here Comes the"],
        "ISRC": ["GBAYE0601690", "GBAYE0601691"],
        "CATALOGNUMBER": ["PCS 7088", "SO-383"],
    }
    assert tags == names.get(audio.suffix, vorbis)


def test_repeated_values_are_all_kept_by_a_read_and_an_edit(audio: Path) -> None:
    put_raw(
        audio,
        [id3.TCOM(encoding=3, text=["A", "B"]), id3.TSRC(encoding=3, text=["X", "Y"])],
        {"COMPOSER": ["A", "B"], "ISRC": ["X", "Y"]},
        {"\xa9wrt": ["A", "B"], "----:com.apple.iTunes:ISRC": free("X", "Y")},
    )
    texts = read_file_details(audio).texts
    assert (texts["composer"], texts["isrc"]) == ("A; B", "X; Y")

    write_detail_fields(audio, {"composer": "A; C", "isrc": "X; Y"})

    values = [v for v in raw(audio).values() if len(v) == 2]
    assert sorted(values) == [["A", "C"], ["X", "Y"]]


def test_artist_ids_kamp_once_joined_in_one_value_read_the_same(audio: Path) -> None:
    joined = f"{ID_A}; {ID_B}"
    put_raw(
        audio,
        [id3.TXXX(encoding=3, desc="MusicBrainz Artist Id", text=[joined])],
        {"MUSICBRAINZ_ARTISTID": [joined]},
        {"----:com.apple.iTunes:MusicBrainz Artist Id": free(joined)},
    )
    before = audio.read_bytes()
    assert read_file_details(audio).texts["mb_artist_ids"] == joined
    assert write_detail_fields(audio, {"mb_artist_ids": joined}) == ()
    assert audio.read_bytes() == before


def test_other_spellings_are_read_and_replaced(audio: Path) -> None:
    put_raw(
        audio,
        [
            id3.TXXX(encoding=3, desc="originaldate", text=["1999"]),
            id3.TXXX(encoding=3, desc="CatalogNumber", text=["OLD"]),
        ],
        {"ORIGINALYEAR": ["1999"], "catalognumber": ["OLD"]},
        {
            "----:com.apple.iTunes:originaldate": free("1999"),
            "----:com.apple.iTunes:CatalogNumber": free("OLD"),
        },
    )
    texts = read_file_details(audio).texts
    assert (texts["original_date"], texts["catalog_number"]) == ("1999", "OLD")

    write_detail_fields(audio, {"original_date": "2001-02", "catalog_number": "NEW"})

    flat = [v for values in raw(audio).values() for v in values]
    assert "1999" not in flat and "OLD" not in flat
    assert read_file_details(audio).texts["original_date"] == "2001-02"
    assert len([v for v in flat if v == "NEW"]) == 1


def test_totals_and_the_flag_come_from_the_same_read_as_the_repairs(
    audio: Path,
) -> None:
    """Two readers of one tag would disagree sooner or later."""
    write_track_fields(
        audio,
        {
            "track_number": 2,
            "track_total": 12,
            "disc_number": 1,
            "disc_total": 2,
            "compilation": True,
        },
    )
    write_detail_fields(audio, VALUES)
    details, tags = read_file_details(audio), read_track_tags(audio)
    for name in ("track_total", "disc_total", "compilation"):
        assert getattr(details, name) == getattr(tags, name)
    assert (details.track_total, details.disc_total, details.compilation) == (
        12,
        2,
        True,
    )
    assert details.texts["original_date"] == tags.original_date
    assert details.texts["mb_release_group_id"] == tags.release_group_mbid


def test_a_file_without_them_is_blank_not_unknown(audio: Path) -> None:
    details = read_file_details(audio)
    assert (details.track_total, details.compilation) == (None, None)
    blank = {n: "" for n in detail_tags.TEXT_TAGS}
    assert details.columns() == {
        "track_total": 0,
        "disc_total": 0,
        "compilation": False,
        **blank,
    }


def test_a_junk_total_is_not_stored() -> None:
    """SQLite can't hold it, and the error would roll the whole scan back."""
    details = detail_tags.read_vorbis({"TRACKNUMBER": ["1/" + "9" * 30]})
    assert details.columns()["track_total"] == 0


def test_damaged_pairs_do_not_break_a_read() -> None:
    assert detail_tags.read_mp4({"trkn": [(3,)], "disk": []}).track_total is None


@pytest.mark.parametrize("suffix", SUFFIXES)
def test_a_missing_file_is_never_created(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / f"gone{suffix}"
    with pytest.raises(FileNotFoundError):
        write_detail_fields(path, {"composer": "X"})
    assert not path.exists()


@pytest.mark.parametrize("suffix", SUFFIXES)
def test_an_empty_placeholder_is_refused(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / f"placeholder{suffix}"
    path.write_bytes(b"")
    with pytest.raises(TagWriteRefused):
        write_detail_fields(path, {"composer": "X"})
    assert path.read_bytes() == b""


@pytest.mark.parametrize("suffix", SUFFIXES)
def test_a_damaged_file_is_refused_and_left_alone(tmp_path: Path, suffix: str) -> None:
    """The deferred drain writes without checking the file first."""
    path = tmp_path / f"damaged{suffix}"
    path.write_bytes(b"ID3\x09\x00\x00\x00\x00\x00\x10" + b"\0" * 64)
    before = path.read_bytes()
    with pytest.raises(TagWriteRefused):
        write_detail_fields(path, {"composer": "X"})
    assert path.read_bytes() == before


def test_only_detail_texts_are_taken(audio: Path) -> None:
    with pytest.raises(ValueError, match="track_total"):
        write_detail_fields(audio, {"track_total": "3"})
    with pytest.raises(ValueError, match="composer"):
        write_detail_fields(audio, {"composer": 3})  # type: ignore[dict-item]


@pytest.mark.parametrize(
    "name,value,expected",
    [
        ("composer", "A;  B; ", "A; B"),
        ("composer", "A;B", "A;B"),
        ("sort_title", " Suite;  Part 2 ", "Suite;  Part 2"),
        ("isrc", " ", ""),
    ],
)
def test_as_written_is_what_reads_back(
    audio: Path, name: str, value: str, expected: str
) -> None:
    assert detail_tags.as_written(name, value) == expected
    write_detail_fields(audio, {name: value})
    assert read_file_details(audio).texts[name] == expected
