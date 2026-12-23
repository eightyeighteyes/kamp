"""KAMP-836: field-level tag writes for the import-time local repair.

Every case round-trips through ``kamp_core.tag_reader``, the reader the
normaliser decides on, so "written" means "the next pass reads it back".
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable

import mutagen.flac
import mutagen.id3 as id3
import mutagen.mp4
import mutagen.oggvorbis
import pytest

from kamp_core.album_normalizer import TagPatch
from kamp_core.tag_reader import read_track_tags
from kamp_core.tag_writer import (
    TagWriteRefused,
    apply_patches_to_files,
    plan_track_fields,
    write_track_fields,
)

MakeAudio = Callable[[Path], Path]
FORMATS = [".mp3", ".flac", ".ogg", ".m4a"]

#: One value per writable field, chosen so none equals a blank file's.
_VALUES: dict[str, Any] = {
    "album": "Kid A",
    "album_artist": "Radiohead",
    "date": "2000-10-02",
    "track_number": 3,
    "track_total": 10,
    "disc_number": 2,  # KAMP-837: from a "Disc 2" folder
    "compilation": True,
}


def _bump_mtime_back(path: Path) -> int:
    """Move mtime one second into the past, so any rewrite shows (Windows)."""
    st = path.stat()
    old = st.st_mtime_ns - 1_000_000_000
    os.utime(path, ns=(st.st_atime_ns, old))
    return old


@pytest.mark.parametrize("suffix", FORMATS)
@pytest.mark.parametrize("name", sorted(_VALUES))
def test_each_field_round_trips_and_a_second_write_is_a_no_op(
    tmp_path: Path, make_audio: MakeAudio, suffix: str, name: str
) -> None:
    path = make_audio(tmp_path / f"01 Song{suffix}")
    fields: dict[str, Any] = {name: _VALUES[name]}
    if name == "track_total":
        fields["track_number"] = 3  # a total needs a number to sit beside
    first = write_track_fields(path, fields)
    assert name in first.written
    assert getattr(read_track_tags(path, path.name), name) == _VALUES[name]

    mtime = _bump_mtime_back(path)
    again = write_track_fields(path, fields)
    assert again.written == ()
    assert name in again.unchanged
    assert path.stat().st_mtime_ns == mtime


@pytest.mark.parametrize("suffix", FORMATS)
def test_disc_total_is_written_beside_an_existing_disc_number(
    tmp_path: Path, make_audio: MakeAudio, suffix: str
) -> None:
    path = make_audio(tmp_path / f"a{suffix}")
    _set_disc_number(path, 2)
    result = write_track_fields(path, {"disc_total": 2})
    assert result.written == ("disc_total",)
    t = read_track_tags(path, path.name)
    assert (t.disc_number, t.disc_total) == (2, 2)


@pytest.mark.parametrize("suffix", FORMATS)
def test_a_disc_number_and_its_total_are_written_together(
    tmp_path: Path, make_audio: MakeAudio, suffix: str
) -> None:
    # Red on main (disc_number was not a writable field). The total rides on
    # the disc number written in the same call.
    path = make_audio(tmp_path / f"a{suffix}")
    result = write_track_fields(path, {"disc_number": 2, "disc_total": 2})
    assert result.written == ("disc_number", "disc_total")
    t = read_track_tags(path, path.name)
    assert (t.disc_number, t.disc_total) == (2, 2)


@pytest.mark.parametrize("suffix", FORMATS)
def test_a_disc_number_keeps_an_existing_disc_total(
    tmp_path: Path, make_audio: MakeAudio, suffix: str
) -> None:
    path = make_audio(tmp_path / f"a{suffix}")
    write_track_fields(path, {"disc_number": 1, "disc_total": 2})
    write_track_fields(path, {"disc_number": 2})
    t = read_track_tags(path, path.name)
    assert (t.disc_number, t.disc_total) == (2, 2)


@pytest.mark.parametrize("suffix", FORMATS)
def test_disc_total_without_a_disc_number_is_never_invented(
    tmp_path: Path, make_audio: MakeAudio, suffix: str
) -> None:
    # Writing "disc 1" to supply the missing half would merge the discs of a
    # two-disc set whose disc tags are lost (KAMP-836 review G).
    path = make_audio(tmp_path / f"a{suffix}")
    before = path.read_bytes()
    result = write_track_fields(path, {"disc_total": 2})
    assert result.unsatisfiable == ("disc_total",) and result.written == ()
    assert path.read_bytes() == before


@pytest.mark.parametrize("suffix", FORMATS)
def test_track_total_without_a_track_number_is_unsatisfiable(
    tmp_path: Path, make_audio: MakeAudio, suffix: str
) -> None:
    path = make_audio(tmp_path / f"a{suffix}")
    before = path.read_bytes()
    result = write_track_fields(path, {"track_total": 4})
    assert result.unsatisfiable == ("track_total",)
    assert path.read_bytes() == before
    assert read_track_tags(path, path.name).track_total is None


@pytest.mark.parametrize("suffix", FORMATS)
def test_a_number_keeps_its_total_and_a_total_keeps_its_number(
    tmp_path: Path, make_audio: MakeAudio, suffix: str
) -> None:
    path = make_audio(tmp_path / f"a{suffix}")
    write_track_fields(path, {"track_number": 2, "track_total": 9})
    write_track_fields(path, {"track_number": 5})
    t = read_track_tags(path, path.name)
    assert (t.track_number, t.track_total) == (5, 9)
    write_track_fields(path, {"track_total": 12})
    t = read_track_tags(path, path.name)
    assert (t.track_number, t.track_total) == (5, 12)


def test_mp3_trck_holds_both_halves(tmp_path: Path, make_audio: MakeAudio) -> None:
    path = make_audio(tmp_path / "a.mp3")
    write_track_fields(path, {"track_number": 4, "track_total": 11})
    assert str(id3.ID3(str(path))["TRCK"]) == "4/11"


@pytest.mark.parametrize("suffix", [".flac", ".ogg"])
def test_vorbis_keeps_the_files_own_numbering_style(
    tmp_path: Path, make_audio: MakeAudio, suffix: str
) -> None:
    slash = make_audio(tmp_path / f"slash{suffix}")
    _vorbis(slash, {"TRACKNUMBER": "2/8", "TOTALTRACKS": "8"})
    write_track_fields(slash, {"track_total": 9})
    tags = _vorbis_tags(slash)
    # "n/N" stays "n/N", and every other total key present follows it.
    assert tags["tracknumber"] == ["2/9"] and tags["totaltracks"] == ["9"]

    plain = make_audio(tmp_path / f"plain{suffix}")
    _vorbis(plain, {"TRACKNUMBER": "2"})
    write_track_fields(plain, {"track_total": 9})
    tags = _vorbis_tags(plain)
    assert tags["tracknumber"] == ["2"] and tags["tracktotal"] == ["9"]


@pytest.mark.parametrize("suffix", FORMATS)
def test_compilation_false_and_none(
    tmp_path: Path, make_audio: MakeAudio, suffix: str
) -> None:
    path = make_audio(tmp_path / f"a{suffix}")
    write_track_fields(path, {"compilation": True})
    write_track_fields(path, {"compilation": False})
    assert read_track_tags(path, path.name).compilation is False
    write_track_fields(path, {"compilation": None})
    assert read_track_tags(path, path.name).compilation is None


@pytest.mark.parametrize("suffix", FORMATS)
def test_other_tags_survive_a_field_write(
    tmp_path: Path, make_audio: MakeAudio, suffix: str
) -> None:
    path = make_audio(tmp_path / f"a{suffix}")
    write_track_fields(path, {"album": "Old", "album_artist": "Band"})
    write_track_fields(path, {"album": "New"})
    t = read_track_tags(path, path.name)
    assert (t.album, t.album_artist) == ("New", "Band")


@pytest.mark.parametrize("suffix", FORMATS)
def test_a_missing_file_is_never_created(tmp_path: Path, suffix: str) -> None:
    # KAMP-789: ID3().save() on a missing path mints a tag-only ghost file.
    path = tmp_path / f"gone{suffix}"
    with pytest.raises(FileNotFoundError):
        write_track_fields(path, {"album": "X"})
    assert not path.exists()


@pytest.mark.parametrize("suffix", FORMATS)
def test_a_zero_byte_file_is_refused(tmp_path: Path, suffix: str) -> None:
    # A cloud placeholder: an ID3 header written into it destroys the file.
    path = tmp_path / f"placeholder{suffix}"
    path.write_bytes(b"")
    with pytest.raises(TagWriteRefused):
        write_track_fields(path, {"album": "X"})
    assert path.read_bytes() == b""


@pytest.mark.parametrize("suffix", [".mp3", ".flac", ".ogg"])
def test_an_unreadable_file_is_refused_untouched(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / f"garbage{suffix}"
    junk = (
        b"ID3\x04\x00\x00\xff\xff\xff\xff" + b"\x00" * 64
        if suffix == ".mp3"
        else b"x" * 64
    )
    path.write_bytes(junk)
    if read_track_tags(path, path.name).read_ok:
        pytest.skip("this mutagen reads the junk as a blank tag")
    with pytest.raises(TagWriteRefused):
        write_track_fields(path, {"album": "X"})
    assert path.read_bytes() == junk


def test_an_unknown_field_is_an_error(tmp_path: Path, make_audio: MakeAudio) -> None:
    path = make_audio(tmp_path / "a.mp3")
    with pytest.raises(ValueError):
        write_track_fields(path, {"title": "nope"})


# ---------------------------------------------------------------- batch


def _patch(rel: str, field: str, new: Any) -> TagPatch:
    return TagPatch(rel, field, None, new, "test", "consensus")  # type: ignore[arg-type]


def test_apply_patches_groups_by_file_and_reports(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    make_audio(tmp_path / "CD1" / "01 a.mp3")
    make_audio(tmp_path / "CD1" / "02 b.flac")
    report = apply_patches_to_files(
        tmp_path,
        [
            _patch("CD1/01 a.mp3", "album", "One"),
            _patch("CD1/01 a.mp3", "track_number", 1),
            _patch("CD1/02 b.flac", "track_total", 2),  # no number: unsatisfiable
        ],
    )
    assert report.results["CD1/01 a.mp3"].written == ("album", "track_number")
    assert report.results["CD1/02 b.flac"].unsatisfiable == ("track_total",)
    assert (report.changes, report.files_written, report.failed) == (2, 1, {})


def test_apply_patches_carries_on_past_a_vanished_file(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    make_audio(tmp_path / "02.mp3")
    report = apply_patches_to_files(
        tmp_path,
        [_patch("01.mp3", "album", "One"), _patch("02.mp3", "album", "One")],
    )
    assert "FileNotFoundError" in report.failed["01.mp3"]
    assert not (tmp_path / "01.mp3").exists()
    assert read_track_tags(tmp_path / "02.mp3", "02.mp3").album == "One"


# ---------------------------------------------------------------- helpers


def _vorbis_file(path: Path) -> mutagen.flac.FLAC | mutagen.oggvorbis.OggVorbis:
    return (
        mutagen.flac.FLAC(str(path))
        if path.suffix == ".flac"
        else mutagen.oggvorbis.OggVorbis(str(path))
    )


def _vorbis(path: Path, values: dict[str, str]) -> None:
    audio = _vorbis_file(path)
    if audio.tags is None:
        audio.add_tags()
    assert audio.tags is not None
    for key, value in values.items():
        audio.tags[key] = [value]
    audio.save()


def _vorbis_tags(path: Path) -> dict[str, list[str]]:
    audio = _vorbis_file(path)
    assert audio.tags is not None
    return {k.lower(): list(v) for k, v in dict(audio.tags).items()}


def _set_disc_number(path: Path, disc: int) -> None:
    suffix = path.suffix
    if suffix == ".mp3":
        tags = id3.ID3(str(path))
        tags.add(id3.TPOS(encoding=3, text=[str(disc)]))
        tags.save(str(path))
    elif suffix == ".m4a":
        mp4 = mutagen.mp4.MP4(str(path))
        if mp4.tags is None:
            mp4.add_tags()
        assert mp4.tags is not None
        mp4.tags["disk"] = [(disc, 0)]
        mp4.save()
    else:
        _vorbis(path, {"DISCNUMBER": str(disc)})


# ------------------------------------------------- KAMP-838: plan, then write

#: Field sets that exercise every branch of the writer's decision: written,
#: already right, and unsatisfiable totals.
_PLAN_CASES: list[dict[str, Any]] = [
    {"album": "Kid A", "date": "2000"},
    {"track_total": 9},
    {"disc_total": 2},
    {"track_number": 4, "track_total": 9},
    {"disc_number": 2, "disc_total": 2},
    {"album": "Same", "compilation": None},
]


@pytest.mark.parametrize("suffix", FORMATS)
@pytest.mark.parametrize("fields", _PLAN_CASES)
def test_plan_track_fields_predicts_exactly_what_the_write_does(
    tmp_path: Path, make_audio: MakeAudio, suffix: str, fields: dict[str, Any]
) -> None:
    # Re-check (KAMP-838) previews with plan_track_fields and applies with
    # write_track_fields, so "apply = preview" holds only if they agree.
    path = make_audio(tmp_path / f"a{suffix}")
    write_track_fields(path, {"album": "Same"})
    before = path.read_bytes()
    planned = plan_track_fields(read_track_tags(path, path.name), fields)
    assert path.read_bytes() == before  # planning writes nothing
    assert write_track_fields(path, fields) == planned


def test_plan_track_fields_validates_like_the_writer() -> None:
    from kamp_core.album_tags import TrackTags

    with pytest.raises(ValueError):
        plan_track_fields(TrackTags(rel_path="a.mp3"), {"title": "x"})


def test_an_id3v23_file_is_saved_as_v24_when_a_field_is_written(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    # Pinned for KAMP-838 (Re-check spreads this across a library): the
    # writer always saves ID3 v2.4, so a v2.3 file it touches is converted.
    # A file it does not need to write keeps its version (no save at all).
    path = make_audio(tmp_path / "a.mp3")
    tags = id3.ID3(str(path))
    tags.add(id3.TALB(encoding=1, text=["Old"]))
    tags.save(str(path), v2_version=3)
    assert id3.ID3(str(path)).version[:2] == (2, 3)
    write_track_fields(path, {"album": "Old"})
    assert id3.ID3(str(path)).version[:2] == (2, 3)
    write_track_fields(path, {"album": "New"})
    assert id3.ID3(str(path)).version[:2] == (2, 4)
