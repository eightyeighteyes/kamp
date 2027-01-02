"""Tag provenance in the library DB (KAMP-840): table, migration, merge, scanner."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from kamp_core.library import _SCHEMA_VERSION, LibraryIndex, Track
from kamp_core.tag_provenance import CORE_TAG_FIELDS


def _track(path: str | Path, **kw: Any) -> Track:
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


def _version(index: LibraryIndex) -> int:
    return int(index._conn.execute("SELECT version FROM schema_version").fetchone()[0])


def _rows(index: LibraryIndex) -> list[tuple[int, str, str]]:
    return [
        (r[0], r[1], r[2])
        for r in index._conn.execute(
            "SELECT track_id, field, source FROM track_tag_sources"
            " ORDER BY track_id, field"
        )
    ]


def _backups(tmp_path: Path) -> list[Path]:
    return sorted(tmp_path.glob("library.db.bak-*"))


def _make_v66(db: Path, tracks: list[Track]) -> list[int]:
    """A v66 library: the shape an older build leaves, with *tracks* in it.

    Built from the current schema, then rolled back to v66 the way the root
    CLAUDE.md asks: the view goes first (CI's older SQLite), then the two
    tables this ticket adds, then the version.
    """
    index = LibraryIndex(db)
    index.upsert_many(tracks)
    ids = [r[0] for r in index._conn.execute("SELECT id FROM tracks ORDER BY id")]
    index._conn.executescript(
        "DROP VIEW IF EXISTS tracks_with_stats;"
        "DROP TABLE IF EXISTS track_tag_sources;"
        "DROP TABLE IF EXISTS pending_tag_sources;"
        "UPDATE schema_version SET version = 66;"
    )
    index._conn.commit()
    index.close()
    return ids


class TestSchema:
    def test_fresh_db_has_both_tables_at_the_current_version(
        self, tmp_path: Path
    ) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        try:
            names = {
                r[0]
                for r in index._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            assert {"track_tag_sources", "pending_tag_sources"} <= names
            assert _version(index) == _SCHEMA_VERSION
        finally:
            index.close()

    def test_a_new_track_reads_import_for_every_field(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        try:
            index.upsert_many([_track(tmp_path / "a.mp3")])
            tid = index.get_track_by_path(tmp_path / "a.mp3").id  # type: ignore[union-attr]
            assert index.tag_sources(tid) == {f: "import" for f in CORE_TAG_FIELDS}
        finally:
            index.close()

    def test_a_track_with_no_rows_reads_import(self, tmp_path: Path) -> None:
        # What an older build leaves: it adds tracks but knows nothing of the
        # table, so missing must read as import, not as an error or None.
        index = LibraryIndex(tmp_path / "library.db")
        try:
            index.upsert_many([_track(tmp_path / "a.mp3")])
            tid = index.get_track_by_path(tmp_path / "a.mp3").id  # type: ignore[union-attr]
            index._conn.execute("DELETE FROM track_tag_sources")
            index._conn.commit()
            assert index.tag_sources(tid) == {f: "import" for f in CORE_TAG_FIELDS}
            assert index.tag_sources_for([tid, 999]) == {
                tid: {f: "import" for f in CORE_TAG_FIELDS},
                999: {f: "import" for f in CORE_TAG_FIELDS},
            }
        finally:
            index.close()

    def test_removing_a_track_cascades_its_rows(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        try:
            index.upsert_many([_track(tmp_path / "a.mp3"), _track(tmp_path / "b.mp3")])
            keep = index.get_track_by_path(tmp_path / "b.mp3").id  # type: ignore[union-attr]
            index.remove_track(tmp_path / "a.mp3")
            assert {r[0] for r in _rows(index)} == {keep}
        finally:
            index.close()

    def test_record_ignores_a_track_that_is_gone(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        try:
            index._record_tag_sources({12345: {"title": "user"}})
            index._conn.commit()
            assert _rows(index) == []
        finally:
            index.close()


class TestV67Migration:
    def test_v66_backfills_every_track_and_field_as_import(
        self, tmp_path: Path
    ) -> None:
        db = tmp_path / "library.db"
        ids = _make_v66(db, [_track(tmp_path / f"{n}.mp3") for n in range(3)])
        assert _backups(tmp_path) == []

        index = LibraryIndex(db)
        try:
            assert _version(index) == _SCHEMA_VERSION
            assert _rows(index) == sorted(
                (tid, f, "import") for tid in ids for f in CORE_TAG_FIELDS
            )
        finally:
            index.close()
        assert len(_backups(tmp_path)) == 1

    def test_reopening_at_v67_takes_no_second_backup(self, tmp_path: Path) -> None:
        db = tmp_path / "library.db"
        _make_v66(db, [_track(tmp_path / "a.mp3")])
        LibraryIndex(db).close()
        before = _rows_count(db)
        LibraryIndex(db).close()
        assert len(_backups(tmp_path)) == 1
        assert _rows_count(db) == before == len(CORE_TAG_FIELDS)

    def test_an_empty_v66_library_needs_no_backup(self, tmp_path: Path) -> None:
        db = tmp_path / "library.db"
        _make_v66(db, [])
        index = LibraryIndex(db)
        try:
            assert _version(index) == _SCHEMA_VERSION
            assert _rows(index) == []
        finally:
            index.close()
        assert _backups(tmp_path) == []

    def test_no_backup_means_no_backfill_and_a_retry_on_the_next_open(
        self, tmp_path: Path
    ) -> None:
        db = tmp_path / "library.db"
        ids = _make_v66(db, [_track(tmp_path / "a.mp3")])
        with patch.object(LibraryIndex, "_backup_db", return_value=False):
            index = LibraryIndex(db)
            try:
                assert _version(index) == 66
                assert _rows(index) == []
                # Missing is import, so an un-backfilled library still reads.
                assert index.tag_sources(ids[0])["title"] == "import"
            finally:
                index.close()
        index = LibraryIndex(db)
        try:
            assert _version(index) == _SCHEMA_VERSION
            assert len(_rows(index)) == len(CORE_TAG_FIELDS)
        finally:
            index.close()

    def test_a_failure_mid_backfill_rolls_back_and_stays_at_v66(
        self, tmp_path: Path
    ) -> None:
        db = tmp_path / "library.db"
        _make_v66(db, [_track(tmp_path / "a.mp3"), _track(tmp_path / "b.mp3")])
        real = LibraryIndex._insert_import_sources
        calls: list[str] = []

        def flaky(self: LibraryIndex, name: str) -> None:
            calls.append(name)
            if len(calls) == 3:
                raise sqlite3.OperationalError("disk I/O error")
            real(self, name)

        with patch.object(LibraryIndex, "_insert_import_sources", flaky):
            index = LibraryIndex(db)
            try:
                assert _version(index) == 66
                assert _rows(index) == []
            finally:
                index.close()
        # The positive control: the failure really was mid-way.
        assert len(calls) == 3
        index = LibraryIndex(db)
        try:
            assert _version(index) == _SCHEMA_VERSION
            assert len(_rows(index)) == 2 * len(CORE_TAG_FIELDS)
        finally:
            index.close()


def _rows_count(db: Path) -> int:
    conn = sqlite3.connect(str(db))
    try:
        return int(conn.execute("SELECT COUNT(*) FROM track_tag_sources").fetchone()[0])
    finally:
        conn.close()


class TestMerge:
    """The source follows the value the merge keeps (amendment 4)."""

    def _pair(
        self,
        index: LibraryIndex,
        tmp_path: Path,
        survivor: dict[str, Any],
        loser: dict[str, Any],
    ) -> tuple[int, int]:
        index.upsert_many(
            [
                _track(tmp_path / "s.mp3", **survivor),
                _track(tmp_path / "l.mp3", **loser),
            ]
        )
        s = index.get_track_by_path(tmp_path / "s.mp3").id  # type: ignore[union-attr]
        lo = index.get_track_by_path(tmp_path / "l.mp3").id  # type: ignore[union-attr]
        return s, lo

    def _merge(self, index: LibraryIndex, survivor: int, loser: int) -> None:
        index._merge_track_into(survivor, loser)
        index._conn.commit()

    def test_a_blank_survivor_field_takes_the_losers_value_and_source(
        self, tmp_path: Path
    ) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        try:
            s, lo = self._pair(index, tmp_path, {"genre": ""}, {"genre": "Rock"})
            index._record_tag_sources({lo: {"genre": "user"}, s: {"genre": "mb"}})
            self._merge(index, s, lo)
            assert index.get_track_by_id(s).genre == "Rock"  # type: ignore[union-attr]
            assert index.tag_sources(s)["genre"] == "user"
        finally:
            index.close()

    def test_a_kept_survivor_value_keeps_the_survivors_source(
        self, tmp_path: Path
    ) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        try:
            s, lo = self._pair(
                index,
                tmp_path,
                {"genre": "Jazz", "title": "Kept"},
                {"genre": "Rock", "title": "Dropped"},
            )
            index._record_tag_sources(
                {lo: {"genre": "user", "title": "user"}, s: {"genre": "mb"}}
            )
            self._merge(index, s, lo)
            sources = index.tag_sources(s)
            # The loser's user values were discarded with their values.
            assert sources["genre"] == "mb"
            assert sources["title"] == "import"
            assert index.get_track_by_id(s).title == "Kept"  # type: ignore[union-attr]
        finally:
            index.close()

    def test_a_losers_display_title_carries_its_title_source(
        self, tmp_path: Path
    ) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        try:
            s, lo = self._pair(index, tmp_path, {}, {})
            index._conn.execute(
                "UPDATE tracks SET display_title = 'Mine' WHERE id = ?", (lo,)
            )
            index._record_tag_sources({lo: {"title": "user"}})
            self._merge(index, s, lo)
            assert index.get_track_by_id(s).title == "Mine"  # type: ignore[union-attr]
            assert index.tag_sources(s)["title"] == "user"
        finally:
            index.close()

    def test_a_survivor_with_no_rows_takes_the_losers_source_for_equal_values(
        self, tmp_path: Path
    ) -> None:
        # The KAMP-812 heal copies the owned row's values onto a wishlist row
        # (which has no rows) and then merges: the values are the loser's.
        index = LibraryIndex(tmp_path / "library.db")
        try:
            s, lo = self._pair(index, tmp_path, {"title": "Same"}, {"title": "Same"})
            index._conn.execute(
                "DELETE FROM track_tag_sources WHERE track_id = ?", (s,)
            )
            index._record_tag_sources({lo: {"title": "mb", "album": "user"}})
            self._merge(index, s, lo)
            sources = index.tag_sources(s)
            assert sources["title"] == "mb"
            assert sources["album"] == "user"
        finally:
            index.close()

    def test_the_losers_rows_go_with_it(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        try:
            s, lo = self._pair(index, tmp_path, {}, {})
            self._merge(index, s, lo)
            assert {r[0] for r in _rows(index)} == {s}
        finally:
            index.close()
