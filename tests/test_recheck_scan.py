"""KAMP-838: a Re-check apply, as the library sees it after a rescan.

Real LibraryIndex and LibraryScanner on a scratch DB: the repair must land
in ``tracks`` and ``albums``, a merged year split must leave no empty album,
and a second scan after an mtime bump must change nothing (KAMP-759).
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, Callable

import pytest

from kamp_core.library import LibraryIndex, LibraryScanner
from kamp_core.recheck import (
    SKIP_DEFERRED,
    apply_unit,
    build_units,
    plan_unit,
    unit_for_album,
)
from kamp_core.tag_writer import write_track_fields

MakeAudio = Callable[[Path], Path]


@pytest.fixture
def index(tmp_path: Path) -> Any:
    idx = LibraryIndex(tmp_path / "library.db")
    yield idx
    idx.close()


def _track(make_audio: MakeAudio, path: Path, **fields: Any) -> Path:
    make_audio(path)
    write_track_fields(path, fields)
    return path


def _year_split(make_audio: MakeAudio, lib: Path) -> list[Path]:
    """What the pre-836 mover made of one album with a stray-year track."""
    main = [
        _track(
            make_audio,
            lib / "B" / "2001 - X" / f"0{i} - s.mp3",
            album="X",
            album_artist="B",
            date="2001",
            track_number=i,
        )
        for i in (1, 2, 4)
    ]
    stray = _track(
        make_audio,
        lib / "B" / "1987 - X" / "03 - s.mp3",
        album="X",
        album_artist="B",
        date="1987",
        track_number=3,
    )
    return main + [stray]


def _dump(index: LibraryIndex) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    conn = sqlite3.connect(index._db_path)  # type: ignore[attr-defined]
    try:
        tracks = conn.execute(
            "SELECT id, album_id, album, album_artist, release_date, track_number"
            " FROM tracks ORDER BY id"
        ).fetchall()
        albums = conn.execute(
            "SELECT id, album_artist, album, release_date, date_added"
            " FROM albums ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    return tracks, albums


def _recheck_all(index: LibraryIndex) -> int:
    writes = 0
    for unit in build_units(index.recheck_rows()):
        plan = plan_unit(unit)
        if plan.changes:
            writes += len(apply_unit(unit, expected_token=plan.token).written)
    return writes


def test_a_rechecked_year_split_is_one_album_and_a_double_scan_is_a_no_op(
    tmp_path: Path, make_audio: MakeAudio, index: LibraryIndex
) -> None:
    lib = tmp_path / "lib"
    files = _year_split(make_audio, lib)
    scanner = LibraryScanner(index)
    scanner.scan(lib)
    albums = index.albums()
    assert len(albums) == 1  # one DB album over two folders
    assert {t.release_date for t in index.tracks_for_album("B", "X")} == {
        "2001",
        "1987",
    }

    assert _recheck_all(index) == 1
    scanner.scan(lib)
    assert {t.release_date for t in index.tracks_for_album("B", "X")} == {"2001"}
    assert [a.album for a in index.albums()] == ["X"]

    first = _dump(index)
    for p in files:
        st = p.stat()
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    scanner.scan(lib)
    assert _dump(index) == first
    assert _recheck_all(index) == 0  # a second Re-check proposes nothing


def test_an_album_artist_split_merge_leaves_no_empty_album(
    tmp_path: Path, make_audio: MakeAudio, index: LibraryIndex
) -> None:
    lib = tmp_path / "lib"
    folder = lib / "B" / "2001 - X"
    for i in (1, 2, 3):
        _track(
            make_audio,
            folder / f"0{i}.mp3",
            album="X",
            album_artist="B",
            date="2001",
            track_number=i,
        )
    _track(
        make_audio,
        folder / "04.mp3",
        album="X",
        album_artist="B feat. C",
        date="2001",
        track_number=4,
    )
    scanner = LibraryScanner(index)
    scanner.scan(lib)
    assert len(index.albums()) == 2
    index.toggle_album_favorite("B feat. C", "X", True)

    assert _recheck_all(index) == 4  # the merge, plus file-count totals
    scanner.scan(lib)
    albums = index.albums()
    assert [(a.album_artist, a.album) for a in albums] == [("B", "X")]
    assert albums[0].favorite  # the emptied album's favorite moved over
    conn = sqlite3.connect(index._db_path)  # type: ignore[attr-defined]
    try:
        empty = conn.execute(
            "SELECT COUNT(*) FROM albums a WHERE NOT EXISTS"
            " (SELECT 1 FROM tracks t WHERE t.album_id = a.id)"
        ).fetchone()[0]
    finally:
        conn.close()
    assert empty == 0


def test_recheck_rows_carry_db_provenance_and_pending_edits(
    tmp_path: Path, make_audio: MakeAudio, index: LibraryIndex
) -> None:
    lib = tmp_path / "lib"
    _year_split(make_audio, lib)
    LibraryScanner(index).scan(lib)
    rows = index.recheck_rows()
    assert len(rows) == 4 and not any(r.bandcamp or r.deferred for r in rows)
    assert {(r.album_artist, r.album) for r in rows} == {("B", "X")}

    index.queue_deferred_op("album_retag", rows[0].track_id, "{}")
    unit = unit_for_album(build_units(index.recheck_rows()), "b", "x")
    assert unit is not None and unit.skip == SKIP_DEFERRED

    index._conn.execute(  # type: ignore[attr-defined]
        "UPDATE track_sources SET provider = 'bandcamp' WHERE uri = ?",
        (rows[1].path,),
    )
    flagged = {r.path: r.bandcamp for r in index.recheck_rows()}
    assert flagged[rows[1].path] and not flagged[rows[2].path]
