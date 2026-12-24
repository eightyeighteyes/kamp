"""The review store in the library DB (KAMP-841): tables, v68, CRUD, identity."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from kamp_core import curation_review as cr
from kamp_core.library import (
    _SCHEMA_VERSION,
    LibraryIndex,
    ReviewConflict,
    ReviewStoreUnavailable,
    Track,
)

CURATION_TABLES = {
    "curation_reviews",
    "curation_review_tracks",
    "curation_review_changes",
}


# ---------------------------------------------------------------- helpers
# Shared by the other test_curation_review_* files.


def make_track(path: str | Path, **kw: Any) -> Track:
    defaults: dict[str, Any] = dict(
        title="Song",
        artist="Artist",
        album_artist="Artist",
        album="Album",
        release_date="2001-01-01",
        track_number=1,
        disc_number=1,
        ext="mp3",
        embedded_art=False,
        mb_release_id="",
        mb_recording_id="",
        file_mtime=1.0,
    )
    defaults.update(kw)
    return Track(file_path=Path(path), **defaults)


def album_tracks(tmp_path: Path, n: int = 3, **kw: Any) -> list[Track]:
    return [
        make_track(tmp_path / f"{i}.mp3", title=f"Song {i}", track_number=i, **kw)
        for i in range(1, n + 1)
    ]


def track_ids(index: LibraryIndex) -> list[int]:
    return [r[0] for r in index._conn.execute("SELECT id FROM tracks ORDER BY id")]


def version(index: LibraryIndex) -> int:
    return int(index._conn.execute("SELECT version FROM schema_version").fetchone()[0])


def tables(index: LibraryIndex) -> set[str]:
    return {
        r[0]
        for r in index._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }


def backups(tmp_path: Path) -> list[Path]:
    return sorted(tmp_path.glob("library.db.bak-*"))


def save(index: LibraryIndex, ids: list[int], **kw: Any) -> int:
    """A review of *ids* with a stand-in decision of KAMP-839's shape."""
    kw.setdefault(
        "decision",
        {
            "outcome": "fix_and_flag",
            "reasons": ["year_conflict"],
            "mb_values": [],
            "local_patches": [],
            "kept_user_fields": [],
            "exempt": None,
        },
    )
    return index.save_review(ids, **kw)


def roll_back_to(db: Path, target: int) -> None:
    """Take a current-schema DB back to *target* (67 or 66).

    The view goes first (CI's older SQLite refuses some DDL while a view
    names a column; root CLAUDE.md), then the tables that version lacks.
    """
    conn = sqlite3.connect(str(db))
    conn.execute("DROP VIEW IF EXISTS tracks_with_stats")
    for name in sorted(CURATION_TABLES):
        conn.execute(f"DROP TABLE IF EXISTS {name}")
    if target <= 66:
        conn.execute("DROP TABLE IF EXISTS track_tag_sources")
        conn.execute("DROP TABLE IF EXISTS pending_tag_sources")
    conn.execute("UPDATE schema_version SET version = ?", (target,))
    conn.commit()
    conn.close()


def make_old(db: Path, tracks: list[Track], target: int) -> list[int]:
    index = LibraryIndex(db)
    index.upsert_many(tracks)
    ids = track_ids(index)
    index.close()
    roll_back_to(db, target)
    return ids


# ---------------------------------------------------------------- schema


class TestSchema:
    def test_a_fresh_db_has_the_three_tables_and_the_index_at_v68(
        self, tmp_path: Path
    ) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        try:
            assert version(index) == _SCHEMA_VERSION == 68
            assert CURATION_TABLES <= tables(index)
            indexes = {
                r[0]
                for r in index._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                )
            }
            assert "idx_curation_review_tracks_track" in indexes
        finally:
            index.close()
        assert backups(tmp_path) == []

    def test_the_view_never_names_a_review_table(self, tmp_path: Path) -> None:
        # KAMP-804: an older build rebuilds the view from its own code, so a
        # surface must never depend on these tables through it.
        index = LibraryIndex(tmp_path / "library.db")
        try:
            sql = index._conn.execute(
                "SELECT sql FROM sqlite_master WHERE name = 'tracks_with_stats'"
            ).fetchone()[0]
            assert "curation_" not in sql
        finally:
            index.close()


class TestV68Migration:
    def test_v67_gets_the_tables_and_one_backup(self, tmp_path: Path) -> None:
        db = tmp_path / "library.db"
        make_old(db, album_tracks(tmp_path), 67)
        index = LibraryIndex(db)
        try:
            assert version(index) == 68
            assert CURATION_TABLES <= tables(index)
        finally:
            index.close()
        assert len(backups(tmp_path)) == 1
        # The backup is the v67 library, without the tables.
        conn = sqlite3.connect(str(backups(tmp_path)[0]))
        try:
            assert (
                conn.execute("SELECT version FROM schema_version").fetchone()[0] == 67
            )
            names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
            assert not (CURATION_TABLES & names)
        finally:
            conn.close()

    def test_reopening_takes_no_second_backup(self, tmp_path: Path) -> None:
        db = tmp_path / "library.db"
        make_old(db, album_tracks(tmp_path), 67)
        LibraryIndex(db).close()
        LibraryIndex(db).close()
        assert len(backups(tmp_path)) == 1

    def test_v66_to_v68_in_one_second_keeps_one_backup_of_the_v66_library(
        self, tmp_path: Path
    ) -> None:
        # 840's backfill and 841's tables run in the same open. With the
        # clock frozen they would share a backup name, and the second would
        # overwrite the pre-840 snapshot. v68 takes no second backup.
        db = tmp_path / "library.db"
        make_old(db, album_tracks(tmp_path), 66)
        with patch("kamp_core.library._time.strftime", return_value="20260101-000000"):
            index = LibraryIndex(db)
            try:
                assert version(index) == 68
            finally:
                index.close()
        assert len(backups(tmp_path)) == 1
        conn = sqlite3.connect(str(backups(tmp_path)[0]))
        try:
            assert (
                conn.execute("SELECT version FROM schema_version").fetchone()[0] == 66
            )
            # _DDL creates the table on open; the backfill had not run yet.
            assert (
                conn.execute("SELECT COUNT(*) FROM track_tag_sources").fetchone()[0]
                == 0
            )
        finally:
            conn.close()

    def test_two_backups_in_one_second_get_two_files(self, tmp_path: Path) -> None:
        # The general fix behind the one above: a name collision never
        # overwrites an earlier restore point (other heals share an open).
        index = LibraryIndex(tmp_path / "library.db")
        try:
            with patch(
                "kamp_core.library._time.strftime", return_value="20260101-000000"
            ):
                assert index._backup_db("first")
                assert index._backup_db("second")
        finally:
            index.close()
        assert len(backups(tmp_path)) == 2

    def test_no_backup_stays_at_v67_and_scans_still_work(self, tmp_path: Path) -> None:
        db = tmp_path / "library.db"
        tracks = album_tracks(tmp_path)
        make_old(db, tracks, 67)
        with patch.object(LibraryIndex, "_backup_db", return_value=False):
            index = LibraryIndex(db)
            try:
                assert version(index) == 67
                assert not (CURATION_TABLES & tables(index))
                # A rescan with changed tags reaches every hook; none may
                # touch the missing tables.
                index.upsert_many(
                    [
                        make_track(
                            t.file_path, title="Changed", track_number=t.track_number
                        )
                        for t in tracks
                    ]
                )
                assert {t.title for t in index.tracks_for_album("Artist", "Album")} == {
                    "Changed"
                }
                with pytest.raises(ReviewStoreUnavailable):
                    index.list_reviews()
            finally:
                index.close()
        index = LibraryIndex(db)
        try:
            assert version(index) == 68
            assert index.list_reviews() == []
        finally:
            index.close()

    def test_a_failure_mid_ddl_leaves_v67_and_no_tables(self, tmp_path: Path) -> None:
        # The DDL runs statement by statement inside BEGIN IMMEDIATE.
        # executescript would COMMIT first, leaving the first table behind.
        db = tmp_path / "library.db"
        make_old(db, album_tracks(tmp_path), 67)
        import kamp_core.library as library

        broken = (
            library._CURATION_REVIEW_DDL[0],
            "CREATE TABLE this is not sql",
            *library._CURATION_REVIEW_DDL[1:],
        )
        with patch.object(library, "_CURATION_REVIEW_DDL", broken):
            index = LibraryIndex(db)
            try:
                assert version(index) == 67
                assert not (CURATION_TABLES & tables(index))
            finally:
                index.close()
        index = LibraryIndex(db)
        try:
            assert version(index) == 68
            assert CURATION_TABLES <= tables(index)
        finally:
            index.close()

    def test_a_peer_that_migrates_first_is_seen_inside_the_transaction(
        self, tmp_path: Path
    ) -> None:
        # Two processes open a v67 library at once. The peer migrates while
        # this one is taking its backup; this one must re-read the version
        # inside BEGIN IMMEDIATE and find nothing left to do.
        db = tmp_path / "library.db"
        make_old(db, album_tracks(tmp_path), 67)
        real = LibraryIndex._backup_db
        opened: list[LibraryIndex] = []
        started: list[bool] = []

        def peer_first(self: LibraryIndex, label: str) -> bool:
            ok = real(self, label)
            if not started:
                started.append(True)  # the peer's own backup must not recurse
                opened.append(LibraryIndex(db))
            return ok

        with patch.object(LibraryIndex, "_backup_db", peer_first):
            index = LibraryIndex(db)
        try:
            assert opened and version(opened[0]) == 68
            assert version(index) == 68
            assert index.list_reviews() == []
        finally:
            index.close()
            opened[0].close()

    def test_a_process_left_without_the_store_finds_it_once_a_peer_migrates(
        self, tmp_path: Path
    ) -> None:
        # A loses the race (its backup fails) and opens at v67 without the
        # tables. B then migrates. A must not stay disabled for its life:
        # its next store call and its edit hook find the tables.
        db = tmp_path / "library.db"
        make_old(db, album_tracks(tmp_path), 67)
        with patch.object(LibraryIndex, "_backup_db", return_value=False):
            a = LibraryIndex(db)
        b = LibraryIndex(db)
        try:
            assert version(b) == 68
            ids = track_ids(a)
            rid = save(a, ids)
            assert a.get_review(rid) is not None
            a.update_track_artist(ids[0], "Someone Else")
            assert a.get_review(rid).status == cr.STALE  # type: ignore[union-attr]
        finally:
            a.close()
            b.close()

    def test_a_store_call_migrates_lazily_when_the_tables_are_still_missing(
        self, tmp_path: Path
    ) -> None:
        db = tmp_path / "library.db"
        make_old(db, album_tracks(tmp_path), 67)
        with patch.object(LibraryIndex, "_backup_db", return_value=False):
            index = LibraryIndex(db)
        try:
            assert version(index) == 67
            assert index.list_reviews() == []
            assert version(index) == 68
        finally:
            index.close()
