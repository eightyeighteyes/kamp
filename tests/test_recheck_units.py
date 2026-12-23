"""KAMP-838: grouping library albums and their folders into Re-check units.

A unit is a connected group of DB albums and the folders that hold their
files. Real folders (``tmp_path``) so the directory listing is the one the
daemon would see.
"""

from __future__ import annotations

import os
import unicodedata
from pathlib import Path

import pytest

from kamp_core.recheck import (
    MAX_UNIT_DIRS,
    SKIP_BANDCAMP,
    SKIP_DEFERRED,
    SKIP_TOO_BIG,
    SKIP_UNKNOWN_ALBUM,
    LibraryTrackRow,
    build_units,
    unit_for_album,
)


def _touch(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfb" * 8)
    return str(path)


def _row(
    path: str,
    album_id: int | None,
    album: str = "X",
    album_artist: str = "A",
    **kw: bool,
) -> LibraryTrackRow:
    return LibraryTrackRow(
        track_id=abs(hash(path)) % 10**6,
        album_id=album_id,
        album_artist=album_artist,
        album=album,
        path=path,
        **kw,
    )


def test_a_year_split_is_one_unit_rooted_at_the_artist_folder(tmp_path: Path) -> None:
    a = _touch(tmp_path / "A" / "2001 - X" / "01 - a.mp3")
    b = _touch(tmp_path / "A" / "2002 - X" / "02 - b.mp3")
    units = build_units([_row(a, 1), _row(b, 1)])
    assert len(units) == 1
    unit = units[0]
    assert unit.root == str(tmp_path / "A")
    assert unit.files == ("2001 - X/01 - a.mp3", "2002 - X/02 - b.mp3")
    assert unit.folders == 2 and unit.skip == ""


def test_an_album_artist_split_in_one_folder_is_one_unit(tmp_path: Path) -> None:
    a = _touch(tmp_path / "X" / "01.mp3")
    b = _touch(tmp_path / "X" / "02.mp3")
    units = build_units([_row(a, 1, album_artist="A"), _row(b, 2, album_artist="A B")])
    assert len(units) == 1
    assert units[0].albums == (("A", "X"), ("A B", "X"))
    assert unit_for_album(units, "a b", "x") is units[0]  # NOCASE lookup


def test_disc_folders_count_as_their_album_folder(tmp_path: Path) -> None:
    a = _touch(tmp_path / "X" / "Disc 1" / "01.mp3")
    b = _touch(tmp_path / "X" / "Disc 2" / "01.mp3")
    units = build_units([_row(a, 1), _row(b, 1)])
    assert len(units) == 1
    assert units[0].root == str(tmp_path / "X")
    assert units[0].files == ("Disc 1/01.mp3", "Disc 2/01.mp3")
    assert units[0].folders == 1


def test_separate_albums_are_separate_units(tmp_path: Path) -> None:
    a = _touch(tmp_path / "A" / "X" / "01.mp3")
    b = _touch(tmp_path / "A" / "Y" / "01.mp3")
    units = build_units([_row(a, 1, album="X"), _row(b, 2, album="Y")])
    assert [u.albums for u in units] == [(("A", "X"),), (("A", "Y"),)]


def test_a_loose_single_without_an_album_row_does_not_join_another_folder(
    tmp_path: Path,
) -> None:
    a = _touch(tmp_path / "A" / "X" / "01.mp3")
    loose = _touch(tmp_path / "A" / "loose.mp3")
    units = build_units([_row(a, 1), _row(loose, None, album="")])
    assert len(units) == 1
    assert units[0].files == ("01.mp3",)


def test_an_unindexed_audio_file_in_the_folder_joins_the_unit(tmp_path: Path) -> None:
    a = _touch(tmp_path / "X" / "01.mp3")
    _touch(tmp_path / "X" / "02.flac")  # never indexed (KAMP-798)
    (tmp_path / "X" / "cover.jpg").write_bytes(b"jpg")
    units = build_units([_row(a, 1)])
    assert units[0].files == ("01.mp3", "02.flac")


def test_macos_debris_never_joins(tmp_path: Path) -> None:
    a = _touch(tmp_path / "X" / "01.mp3")
    _touch(tmp_path / "X" / "._01.mp3")
    junk = _touch(tmp_path / "X" / "__MACOSX" / "01.mp3")
    units = build_units([_row(a, 1), _row(junk, 1)])
    assert len(units) == 1
    assert units[0].files == ("01.mp3",)


def test_an_nfd_db_path_and_its_nfc_listing_are_one_file(tmp_path: Path) -> None:
    # APFS keeps a name in the form it was created in; the DB may hold the
    # other form. Either way the file joins once, under its on-disk name.
    on_disk = _touch(tmp_path / "X" / unicodedata.normalize("NFC", "01 Café.mp3"))
    db_path = unicodedata.normalize("NFD", on_disk)
    units = build_units([_row(db_path, 1)], list_dir=lambda d: os.listdir(d))
    assert len(units[0].files) == 1


@pytest.mark.parametrize(
    ("flag", "skip"), [("bandcamp", SKIP_BANDCAMP), ("deferred", SKIP_DEFERRED)]
)
def test_provenance_and_pending_edits_skip_the_whole_unit(
    tmp_path: Path, flag: str, skip: str
) -> None:
    a = _touch(tmp_path / "X" / "01.mp3")
    b = _touch(tmp_path / "X" / "02.mp3")
    units = build_units([_row(a, 1), _row(b, 1, **{flag: True})])
    assert units[0].skip == skip


@pytest.mark.parametrize("name", ["", "Unknown Album", "unknown album "])
def test_an_unknown_album_is_skipped(tmp_path: Path, name: str) -> None:
    a = _touch(tmp_path / "A" / "0000 - Unknown Album" / "01.mp3")
    units = build_units([_row(a, 1, album=name)])
    assert units[0].skip == SKIP_UNKNOWN_ALBUM


def test_too_many_folders_is_skipped(tmp_path: Path) -> None:
    rows = [
        _row(_touch(tmp_path / "A" / f"{2000 + i} - X" / "01.mp3"), 1)
        for i in range(MAX_UNIT_DIRS + 1)
    ]
    assert build_units(rows)[0].skip == SKIP_TOO_BIG


def test_a_vanished_folder_does_not_raise(tmp_path: Path) -> None:
    path = str(tmp_path / "gone" / "01.mp3")
    units = build_units([_row(path, 1)])
    assert units[0].files == ("01.mp3",)
