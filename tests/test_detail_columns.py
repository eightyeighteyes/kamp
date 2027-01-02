"""KAMP-850: the detail columns on ``tracks``, and getting them onto any library."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from kamp_core import library
from kamp_core.library import _SCHEMA_VERSION, LibraryIndex, LibraryUpgradeError, Track
from kamp_core.tag_provenance import DETAIL_BLANKS, DETAIL_FIELDS
from tests.test_library import _readd_legacy_track_columns


def make_track(path: Path, **kw: Any) -> Track:
    base: dict[str, Any] = {
        "title": "Song",
        "artist": "Artist",
        "album_artist": "Artist",
        "album": "Album",
        "release_date": "2001",
        "track_number": 1,
        "disc_number": 1,
        "ext": "mp3",
        "embedded_art": False,
        "mb_release_id": "",
        "mb_recording_id": "",
    }
    return Track(file_path=path, **{**base, **kw})


def drop_detail_columns(db: Path, version: int) -> None:
    """Make *db* the library an older build leaves: no detail columns.

    The view goes first: CI's older SQLite refuses to drop a column a view
    names (tests/CLAUDE.md).
    """
    conn = sqlite3.connect(str(db))
    conn.execute("DROP VIEW IF EXISTS tracks_with_stats")
    for name in DETAIL_FIELDS:
        conn.execute(f"ALTER TABLE tracks DROP COLUMN {name}")
    conn.execute("UPDATE schema_version SET version = ?", (version,))
    conn.commit()
    conn.close()


def old_library(tmp_path: Path, version: int = 69) -> Path:
    db = tmp_path / "library.db"
    index = LibraryIndex(db)
    index.upsert_many(
        [make_track(tmp_path / f"{n}.mp3", track_number=n) for n in (1, 2)]
    )
    tid = index._conn.execute("SELECT MIN(id) FROM tracks").fetchone()[0]
    index._record_tag_sources({tid: {"artist": "user"}})
    index.set_favorite(tmp_path / "1.mp3", True)
    index._conn.commit()
    index.close()
    drop_detail_columns(db, version)
    return db


def columns(db: Path) -> set[str]:
    conn = sqlite3.connect(str(db))
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(tracks)")}
    finally:
        conn.close()


def version_of(db: Path) -> int:
    conn = sqlite3.connect(str(db))
    try:
        return int(conn.execute("SELECT version FROM schema_version").fetchone()[0])
    finally:
        conn.close()


def dump(db: Path) -> dict[str, list[tuple[Any, ...]]]:
    """The track rows and everything that hangs off them, old columns only."""
    conn = sqlite3.connect(str(db))
    try:
        keep = [
            r[1]
            for r in conn.execute("PRAGMA table_info(tracks)")
            if r[1] not in DETAIL_FIELDS
        ]
        out = {
            name: sorted(conn.execute(f"SELECT * FROM {name}").fetchall(), key=repr)
            for name in ("track_sources", "track_stats", "track_tag_sources", "albums")
        }
        rows = conn.execute(f"SELECT {', '.join(keep)} FROM tracks").fetchall()
        return {**out, "tracks": sorted(rows, key=repr)}
    finally:
        conn.close()


def backups(tmp_path: Path) -> list[Path]:
    return sorted(tmp_path.glob("library.db.bak-*"))


def test_a_fresh_library_has_the_columns_and_takes_no_backup(tmp_path: Path) -> None:
    db = tmp_path / "library.db"
    LibraryIndex(db).close()
    assert set(DETAIL_FIELDS) <= columns(db)
    assert version_of(db) == _SCHEMA_VERSION
    assert backups(tmp_path) == []


def test_the_v69_upgrade_adds_columns_and_touches_nothing_else(tmp_path: Path) -> None:
    db = old_library(tmp_path)
    before = dump(db)
    assert all(before.values())  # the children really are there to lose

    index = LibraryIndex(db)
    track = index.get_track_by_path(tmp_path / "1.mp3")
    row = index._conn.execute(
        f"SELECT {', '.join(DETAIL_FIELDS)} FROM tracks"
    ).fetchone()
    index.close()

    assert dump(db) == before
    assert version_of(db) == _SCHEMA_VERSION
    # NULL is "never read from the file", which the next scan fills.
    assert set(tuple(row)) == {None}
    assert track is not None
    assert {n: getattr(track, n) for n in DETAIL_FIELDS} == dict(DETAIL_BLANKS)
    assert len(backups(tmp_path)) == 1
    assert version_of(backups(tmp_path)[0]) == 69


def test_opening_again_takes_no_second_backup(tmp_path: Path) -> None:
    db = old_library(tmp_path)
    LibraryIndex(db).close()
    LibraryIndex(db).close()
    assert len(backups(tmp_path)) == 1


def test_columns_already_there_need_no_backup(tmp_path: Path) -> None:
    db = tmp_path / "library.db"
    LibraryIndex(db).close()
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE schema_version SET version = 69")
    conn.commit()
    conn.close()

    LibraryIndex(db).close()

    assert version_of(db) == _SCHEMA_VERSION
    assert backups(tmp_path) == []


@pytest.mark.parametrize("stuck_at", [66, 67, 68])
def test_a_library_stuck_below_v69_still_gets_the_columns(
    tmp_path: Path, stuck_at: int
) -> None:
    """The ladder carries on past a step that failed; the code that reads the
    columns does not know that, so they can't wait for the version."""
    db = old_library(tmp_path, stuck_at)
    fail = {
        66: "_backfill_tag_sources_v67",
        67: "_migrate_curation_store",
        68: "_migrate_review_apply",
    }[stuck_at]
    with patch.object(LibraryIndex, fail, return_value=False):
        index = LibraryIndex(db)
        index.upsert_many([make_track(tmp_path / "3.mp3", composer="C")])
        added = index.get_track_by_path(tmp_path / "3.mp3")
        index.close()

    assert added is not None
    assert set(DETAIL_FIELDS) <= columns(db)
    # Not stamped: the step that failed must still be retried.
    assert version_of(db) == stuck_at

    LibraryIndex(db).close()
    assert version_of(db) == _SCHEMA_VERSION


def test_no_backup_means_the_library_does_not_open(tmp_path: Path) -> None:
    db = old_library(tmp_path)
    before = dump(db)
    with patch.object(LibraryIndex, "_backup_db", return_value=False):
        with pytest.raises(LibraryUpgradeError, match="back up"):
            LibraryIndex(db)
    assert not set(DETAIL_FIELDS) & columns(db)
    assert version_of(db) == 69
    assert dump(db) == before

    LibraryIndex(db).close()  # and the next open gets there
    assert version_of(db) == _SCHEMA_VERSION


def test_a_failed_alter_rolls_back_and_says_so(tmp_path: Path) -> None:
    db = old_library(tmp_path)
    broken = {**library._DETAIL_COLUMNS, DETAIL_FIELDS[-1]: "TEXT CHECK ("}
    with patch.object(library, "_DETAIL_COLUMNS", broken):
        with pytest.raises(LibraryUpgradeError, match="could not be upgraded"):
            LibraryIndex(db)
    assert not set(DETAIL_FIELDS) & columns(db)  # not even the twelve that worked
    assert version_of(db) == 69


def test_two_opens_at_once_both_succeed(tmp_path: Path) -> None:
    """A peer finishes the upgrade while this open is taking its backup."""
    db = old_library(tmp_path)
    real = LibraryIndex._backup_db
    peers: list[int] = []

    def slow(self: LibraryIndex, label: str) -> bool:
        if not peers:
            peers.append(1)
            LibraryIndex(db).close()
        return real(self, label)

    with patch.object(LibraryIndex, "_backup_db", slow):
        index = LibraryIndex(db)
    assert peers
    assert index.get_track_by_path(tmp_path / "1.mp3") is not None
    index.close()
    assert version_of(db) == _SCHEMA_VERSION


def test_an_older_forked_library_still_migrates(tmp_path: Path) -> None:
    """The v46 heal merges rows before the detail columns exist."""
    db = tmp_path / "library.db"
    index = LibraryIndex(db)
    _readd_legacy_track_columns(index)
    c = index._conn
    c.execute("INSERT INTO albums (album_artist, album) VALUES ('A','Alb')")
    alb = c.execute("SELECT id FROM albums").fetchone()[0]
    c.executemany(
        "INSERT INTO tracks (file_path, source, album_id, track_number, disc_number)"
        " VALUES (?, ?, ?, 1, 1)",
        [("bandcamp://y/1", "bandcamp", alb), ("/m/y.mp3", "local", alb)],
    )
    c.commit()
    index.close()
    drop_detail_columns(db, 45)

    healed = LibraryIndex(db)
    n = healed._conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
    healed.close()
    assert n == 1  # merged, so the heal really ran
    assert set(DETAIL_FIELDS) <= columns(db)
    assert version_of(db) == _SCHEMA_VERSION


def test_the_view_passes_the_columns_through(tmp_path: Path) -> None:
    db = old_library(tmp_path)
    index = LibraryIndex(db)
    index._conn.execute(
        "UPDATE tracks SET track_total = 9, compilation = 1, composer = 'C; D'"
    )
    index._conn.commit()
    track = index.get_track_by_path(tmp_path / "1.mp3")
    index.close()
    assert track is not None
    assert (track.track_total, track.compilation, track.composer) == (9, True, "C; D")
