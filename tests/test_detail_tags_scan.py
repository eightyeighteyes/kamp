"""KAMP-850: the detail fields through the scanner, merges and the backfill.

A tag column is right only if it survives a second read of the file, so these
scan, move the mtime and scan again (KAMP-759).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from kamp_core import curation_review as cr
from kamp_core.library import LibraryIndex, LibraryScanner, Track
from kamp_core.tag_provenance import DETAIL_BLANKS, DETAIL_FIELDS
from kamp_core.tag_writer import write_detail_fields, write_track_fields
from tests.test_curation_review_db import save
from tests.test_detail_tags import VALUES

MakeAudio = Callable[[Path], Path]
TOTALS = {"track_total": 12, "disc_total": 2, "compilation": True}
ALL = {**TOTALS, **VALUES}


@pytest.fixture
def index(tmp_path: Path) -> Iterator[LibraryIndex]:
    idx = LibraryIndex(tmp_path / "library.db")
    yield idx
    idx.close()


@pytest.fixture
def lib(tmp_path: Path) -> Path:
    return tmp_path / "lib"


def tagged(make_audio: MakeAudio, path: Path, number: int = 1, **more: Any) -> Path:
    make_audio(path)
    write_track_fields(
        path,
        {
            "album": "A",
            "album_artist": "B",
            "track_number": number,
            "disc_number": 1,
            **more,
        },
    )
    return path


def bump(path: Path) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


def scan(index: LibraryIndex, lib: Path) -> None:
    LibraryScanner(index).scan(lib)


def get(index: LibraryIndex, path: Path) -> Track:
    track = index.get_track_by_path(path)
    assert track is not None
    return track


def details(track: Track) -> dict[str, Any]:
    return {name: getattr(track, name) for name in DETAIL_FIELDS}


def detail_rows(index: LibraryIndex) -> dict[str, str]:
    return {
        r[0]: r[1]
        for r in index._conn.execute("SELECT field, source FROM track_tag_sources")
        if r[0] in DETAIL_FIELDS
    }


def nulls(index: LibraryIndex) -> int:
    where = " OR ".join(f"{n} IS NULL" for n in DETAIL_FIELDS)
    return int(
        index._conn.execute(f"SELECT COUNT(*) FROM tracks WHERE {where}").fetchone()[0]
    )


def forget_details(index: LibraryIndex) -> None:
    """What an upgraded library looks like: the columns, never read."""
    index._conn.execute(
        f"UPDATE tracks SET {', '.join(f'{n} = NULL' for n in DETAIL_FIELDS)}"
    )
    index._conn.commit()


# ------------------------------------------------------------------ scan


@pytest.mark.parametrize("suffix", [".mp3", ".flac", ".ogg", ".m4a"])
def test_a_scan_and_a_rescan_read_every_field(
    index: LibraryIndex, lib: Path, make_audio: MakeAudio, suffix: str
) -> None:
    path = tagged(make_audio, lib / f"1{suffix}", **TOTALS)
    write_detail_fields(path, VALUES)
    scan(index, lib)
    assert details(get(index, path)) == ALL
    assert detail_rows(index) == {}  # import, which no row says

    edited = {**VALUES, "composer": "New", "isrc": ""}
    write_detail_fields(path, edited)
    write_track_fields(path, {"track_total": 13, "compilation": False})
    bump(path)
    scan(index, lib)

    expected = {**ALL, **edited, "track_total": 13, "compilation": False}
    assert details(get(index, path)) == expected
    assert nulls(index) == 0


def test_an_outside_edit_makes_kamps_value_import_and_keeps_the_users(
    index: LibraryIndex, lib: Path, make_audio: MakeAudio
) -> None:
    path = tagged(make_audio, lib / "1.flac")
    write_detail_fields(path, VALUES)
    scan(index, lib)
    tid = get(index, path).id
    index._record_tag_sources(
        {tid: {"composer": "mb", "isrc": "heuristic", "sort_title": "user"}}
    )
    index._conn.commit()

    write_detail_fields(path, {"composer": "X", "isrc": "Y", "sort_title": "Z"})
    bump(path)
    scan(index, lib)

    assert detail_rows(index) == {
        "composer": "import",
        "isrc": "import",
        "sort_title": "user",
    }


def test_an_unreadable_detail_does_not_lose_the_track(
    index: LibraryIndex,
    lib: Path,
    make_audio: MakeAudio,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kamp_core import detail_tags

    def broken(tags: Any) -> Any:
        raise IndexError("odd tag")

    path = tagged(make_audio, lib / "1.flac")
    monkeypatch.setattr(detail_tags, "read_vorbis", broken)
    scan(index, lib)
    assert get(index, path).album == "A"


# ------------------------------------------------------------------ streams


def stream_album(index: LibraryIndex, **kw: Any) -> None:
    index.upsert_collection_item("7", mode="remote", band_name="B", item_title="A")
    base: dict[str, Any] = {
        "title": "Song",
        "artist": "B",
        "album_artist": "B",
        "album": "A",
        "release_date": "2001-02-03",
        "track_number": 1,
        "disc_number": 1,
        "ext": "",
        "embedded_art": False,
        "mb_release_id": "",
        "mb_recording_id": "",
        "source": "bandcamp",
        "sale_item_id": "7",
    }
    index.upsert_many([Track(file_path=Path("bandcamp://7/1"), **{**base, **kw})])


def only_track(index: LibraryIndex) -> Track:
    ids = [r[0] for r in index._conn.execute("SELECT id FROM tracks")]
    assert len(ids) == 1  # the download joined the stream's row
    track = index.get_track_by_id(ids[0])
    assert track is not None
    return track


def test_the_first_download_onto_a_stream_brings_its_details(
    index: LibraryIndex, lib: Path, make_audio: MakeAudio
) -> None:
    stream_album(index)
    assert details(only_track(index)) == dict(DETAIL_BLANKS)
    path = tagged(make_audio, lib / "1.flac", **TOTALS)
    write_detail_fields(path, VALUES)
    index.add_pending_tag_sources([(path, "composer", "mb")])

    scan(index, lib)

    assert details(only_track(index)) == ALL
    assert detail_rows(index) == {"composer": "mb"}


def test_a_stream_resync_leaves_the_files_details(
    index: LibraryIndex, lib: Path, make_audio: MakeAudio
) -> None:
    stream_album(index)
    path = tagged(make_audio, lib / "1.flac", **TOTALS)
    write_detail_fields(path, VALUES)
    scan(index, lib)

    stream_album(index, title="Song (remaster)")

    assert details(only_track(index)) == ALL


def test_a_merge_keeps_the_survivors_own_value(index: LibraryIndex) -> None:
    for n in (1, 2):
        index.upsert_many(
            [
                Track(
                    file_path=Path(f"/m/{n}.mp3"),
                    title=f"T{n}",
                    artist="B",
                    album_artist="B",
                    album="A",
                    release_date="",
                    track_number=n,
                    disc_number=1,
                    ext="mp3",
                    embedded_art=False,
                    mb_release_id="",
                    mb_recording_id="",
                    composer="one" if n == 1 else "two",
                    isrc="" if n == 1 else "X",
                    track_total=0 if n == 1 else 9,
                )
            ]
        )
    keep, lose = (get(index, Path(f"/m/{n}.mp3")).id for n in (1, 2))
    index._record_tag_sources({lose: {"composer": "user", "isrc": "user"}})

    index._merge_track_into(keep, lose)
    index._conn.commit()

    merged = index.get_track_by_id(keep)
    assert merged is not None
    assert (merged.composer, merged.isrc, merged.track_total) == ("one", "X", 9)
    assert detail_rows(index) == {"isrc": "user"}


def test_a_date_from_bandcamp_reaches_the_album_row(index: LibraryIndex) -> None:
    stream_album(index, release_date="2001")
    index.patch_release_date_for_remote_album("7", "2001-02-03")
    assert only_track(index).release_date == "2001-02-03"
    row = index._conn.execute("SELECT release_date FROM albums").fetchone()
    assert row[0] == "2001-02-03"


# ------------------------------------------------------------------ backfill


def test_an_upgraded_library_is_filled_without_a_file_changing(
    index: LibraryIndex, lib: Path, make_audio: MakeAudio
) -> None:
    path = tagged(make_audio, lib / "1.mp3", **TOTALS)
    write_detail_fields(path, VALUES)
    scan(index, lib)
    forget_details(index)

    scan(index, lib)

    assert details(get(index, path)) == ALL
    assert nulls(index) == 0
    assert detail_rows(index) == {}


def test_the_backfill_keeps_an_edit_still_waiting_for_its_file(
    index: LibraryIndex, lib: Path, make_audio: MakeAudio
) -> None:
    """A playing track's edit is in the library before it is in the file."""
    path = tagged(make_audio, lib / "1.flac")
    write_detail_fields(path, VALUES)
    scan(index, lib)
    forget_details(index)
    index._conn.execute("UPDATE tracks SET composer = 'Queued', title = 'Queued'")
    index._conn.commit()

    scan(index, lib)

    track = get(index, path)
    assert (track.composer, track.title) == ("Queued", "Queued")
    assert track.isrc == VALUES["isrc"]


def test_the_backfill_reads_no_file_twice(
    index: LibraryIndex,
    lib: Path,
    make_audio: MakeAudio,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kamp_core import library

    monkeypatch.setattr(library, "_DETAIL_BACKFILL_BATCH", 2)
    for n in range(1, 6):
        tagged(make_audio, lib / f"{n}.ogg", n, track_total=5)
    scan(index, lib)
    forget_details(index)
    reads: list[Path] = []
    real = library.read_indexable_track

    def counted(path: Path) -> Track | None:
        reads.append(path)
        return real(path)

    monkeypatch.setattr(library, "read_indexable_track", counted)
    scan(index, lib)
    assert len(reads) == 5
    scan(index, lib)
    assert len(reads) == 5
    assert nulls(index) == 0


def test_an_unreadable_file_is_tried_again_by_the_next_scan(
    index: LibraryIndex,
    lib: Path,
    make_audio: MakeAudio,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kamp_core import library

    path = tagged(make_audio, lib / "1.ogg", track_total=5)
    scan(index, lib)
    forget_details(index)
    with monkeypatch.context() as m:
        m.setattr(library, "read_indexable_track", lambda p: None)
        scan(index, lib)
        assert nulls(index) == 1
    scan(index, lib)
    assert get(index, path).track_total == 5


def test_the_backfill_leaves_an_open_review_open(
    index: LibraryIndex, lib: Path, make_audio: MakeAudio
) -> None:
    paths = [tagged(make_audio, lib / f"{n}.flac", n, track_total=2) for n in (1, 2)]
    for path in paths:
        write_detail_fields(path, VALUES)
    scan(index, lib)
    forget_details(index)
    rid = save(index, [get(index, p).id for p in paths])

    scan(index, lib)

    review = index.get_review(rid)
    assert review is not None and review.status == cr.OPEN
    assert nulls(index) == 0
