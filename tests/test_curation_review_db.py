"""The review store in the library DB (KAMP-841): tables, v68, CRUD, identity."""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from kamp_core import album_evidence as ae
from kamp_core import curation_review as cr
from kamp_core.library import (
    _SCHEMA_VERSION,
    LibraryIndex,
    LibraryScanner,
    ReviewConflict,
    ReviewStoreUnavailable,
    Track,
    write_album_tags_to_file,
    write_meta_tags_to_file,
    write_title_to_file,
)
from kamp_core.tag_writer import write_track_fields

MakeAudio = Callable[[Path], Path]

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


def tagged_album(
    root: Path,
    make_audio: MakeAudio,
    *,
    n: int = 3,
    ext: str = "mp3",
    album: str = "Album",
    album_artist: str = "Artist",
) -> list[Path]:
    """*n* real, tagged files of one album under *root*."""
    paths = []
    for i in range(1, n + 1):
        p = make_audio(root / album_artist / album / f"{i:02d}.{ext}")
        write_album_tags_to_file(p, album, album_artist, artist="Artist")
        write_title_to_file(p, f"Song {i}")
        write_track_fields(p, {"track_number": i, "date": "2001"})
        write_meta_tags_to_file(p, label="Label")
        paths.append(p)
    return paths


def scan(index: LibraryIndex, root: Path) -> None:
    LibraryScanner(index).scan(root)


def bump(path: Path) -> None:
    """Move *path*'s mtime, so the next scan re-reads it (KAMP-759)."""
    st = path.stat()
    os.utime(path, (st.st_atime, st.st_mtime + 5))


def ids_by_path(index: LibraryIndex, paths: list[Path]) -> list[int]:
    out = []
    for p in paths:
        t = index.get_track_by_path(p)
        assert t is not None and t.id is not None
        out.append(t.id)
    return out


def status_of(index: LibraryIndex, rid: int) -> str:
    review = index.get_review(rid)
    assert review is not None
    return review.status


def make_old(db: Path, tracks: list[Track], target: int) -> list[int]:
    index = LibraryIndex(db)
    index.upsert_many(tracks)
    ids = track_ids(index)
    index.close()
    roll_back_to(db, target)
    return ids


# ---------------------------------------------------------------- schema


class TestSchema:
    def test_a_fresh_db_has_the_three_tables_and_the_index_at_the_current_version(
        self, tmp_path: Path
    ) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        try:
            assert version(index) == _SCHEMA_VERSION == 69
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
            assert version(index) == _SCHEMA_VERSION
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
                assert version(index) == _SCHEMA_VERSION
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
            assert version(index) == _SCHEMA_VERSION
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
            assert version(index) == _SCHEMA_VERSION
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
            assert opened and version(opened[0]) == _SCHEMA_VERSION
            assert version(index) == _SCHEMA_VERSION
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
            assert version(b) == _SCHEMA_VERSION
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
            assert version(index) == _SCHEMA_VERSION
        finally:
            index.close()


# ---------------------------------------------------------------- CRUD


@pytest.fixture
def index(tmp_path: Path) -> Any:
    idx = LibraryIndex(tmp_path / "library.db")
    idx.upsert_many(album_tracks(tmp_path))
    yield idx
    idx.close()


class TestStore:
    def test_a_review_round_trips(self, index: LibraryIndex) -> None:
        ids = track_ids(index)
        change = cr.ReviewChange(ids[0], "release_date", "2001-01-01", "2002", "user")
        rid = save(
            index,
            ids,
            evidence={"note": ("a", "b"), "fields": frozenset({"y", "x"})},
            candidate_mbid="mbid-1",
            changes=[change],
        )
        review = index.get_review(rid)
        assert review is not None
        assert review.status == cr.OPEN
        assert review.outcome == "fix_and_flag"
        assert review.reasons == ("year_conflict",)
        assert review.candidate_mbid == "mbid-1"
        assert review.track_ids == tuple(ids)
        assert review.track_count == 3
        assert review.evidence_version == cr.EVIDENCE_VERSION
        assert review.evidence["evidence"] == {"note": ["a", "b"], "fields": ["x", "y"]}
        assert review.changes == (change,)
        assert (review.album_artist_label, review.album_label) == ("Artist", "Album")
        assert review.resolution is None
        assert [r.id for r in index.list_reviews()] == [rid]
        assert index.list_reviews(cr.DISMISSED) == []

    def test_the_whole_839_decision_is_kept_and_reads_back(
        self, index: LibraryIndex
    ) -> None:
        # Review F19 / amendment 19: every field 839 produces, not only the
        # outcome. A real decide() result, including an internal code.
        from tests.test_album_evidence import _album, _unreadable

        # KAMP-874 retired unranked_match; an unreadable file is the
        # internal code now (unknown_tracks_present).
        tracks = _album(4) + [_unreadable("05 - Echo.mp3")]
        decision = ae.decide(ae.build_album_evidence(tracks, None))
        assert decision.outcome == "hold"
        assert ae.Reason.UNREADABLE_TRACKS in decision.reasons
        rid = index.save_review(track_ids(index), decision=decision)
        review = index.get_review(rid)
        assert review is not None
        assert review.outcome == "hold"
        assert review.reasons == tuple(r.value for r in decision.reasons)
        assert set(review.decision) == {
            "outcome",
            "reasons",
            "mb_values",
            "local_patches",
            "kept_user_fields",
            "exempt",
        }
        assert ae.AlbumDecision.from_json(review.decision) == decision

    def test_a_decision_with_musicbrainz_values_and_kept_fields_reads_back(
        self, index: LibraryIndex
    ) -> None:
        decision = ae.AlbumDecision(
            outcome="fix_and_flag",
            reasons=(ae.Reason.USER_EDIT_KEPT, ae.Reason.UNREADABLE_TRACKS),
            mb_values={("01.mp3", "title"): "Real", ("01.mp3", "track_number"): 1},
            kept_user_fields=frozenset({("02.mp3", "album")}),
        )
        rid = index.save_review(track_ids(index), decision=decision)
        review = index.get_review(rid)
        assert review is not None
        assert review.reasons == ("user_edit_kept", "unknown_tracks_present")
        assert ae.AlbumDecision.from_json(review.decision) == decision

    def test_a_decision_that_is_not_a_mapping_is_refused(
        self, index: LibraryIndex
    ) -> None:
        with pytest.raises(TypeError):
            index.save_review(track_ids(index), decision=["hold"])

    @pytest.mark.parametrize("field", ["genre", "track_total", "compilation"])
    def test_a_change_undo_cannot_restore_is_refused(
        self, index: LibraryIndex, field: str
    ) -> None:
        ids = track_ids(index)
        with pytest.raises(ValueError):
            save(index, ids, changes=[cr.ReviewChange(ids[0], field, "a", "b")])
        assert index.list_reviews() == []

    def test_an_unknown_track_or_a_change_outside_the_review_is_refused(
        self, index: LibraryIndex
    ) -> None:
        ids = track_ids(index)
        with pytest.raises(ValueError):
            save(index, ids + [9999])
        with pytest.raises(ValueError):
            save(index, ids[:1], changes=[cr.ReviewChange(ids[1], "album", "a", "b")])
        with pytest.raises(ValueError):
            save(index, [])
        assert index.list_reviews() == []

    def test_a_change_given_as_a_mapping_is_read(self, index: LibraryIndex) -> None:
        ids = track_ids(index)
        rid = save(
            index,
            ids,
            changes=[
                {"track_id": ids[0], "field": "album", "previous": "A", "new": "B"}
            ],
        )
        review = index.get_review(rid)
        assert review is not None
        assert review.changes == (cr.ReviewChange(ids[0], "album", "A", "B"),)

    def test_a_track_in_another_active_review_is_a_conflict(
        self, index: LibraryIndex
    ) -> None:
        ids = track_ids(index)
        first = save(index, ids[:2])
        with pytest.raises(ReviewConflict):
            save(index, ids[1:])
        assert [r.id for r in index.list_reviews()] == [first]
        # A dismissed or stale review still holds its tracks.
        index.dismiss_review(first)
        with pytest.raises(ReviewConflict):
            save(index, ids[1:])

    def test_a_replaced_review_is_superseded_and_keeps_its_changes(
        self, index: LibraryIndex
    ) -> None:
        ids = track_ids(index)
        old = cr.ReviewChange(ids[0], "album", "Orig", "Album", "user")
        other = cr.ReviewChange(ids[1], "title", "Old Title", "Song 2", "mb")
        first = save(index, ids, changes=[old, other])
        again = cr.ReviewChange(ids[0], "album", "Album", "Album II", "heuristic")
        second = save(index, ids, changes=[again], replaces=first)
        replaced = index.get_review(first)
        assert replaced is not None
        assert (replaced.status, replaced.resolution) == (cr.RESOLVED, cr.SUPERSEDED)
        assert replaced.changes == (old, other)  # history kept (review F11)
        current = index.get_review(second)
        assert current is not None and current.status == cr.OPEN
        # Carried forward: undoing the new review restores the pre-fix value.
        assert set(current.changes) == {
            cr.ReviewChange(ids[0], "album", "Orig", "Album II", "user"),
            other,
        }
        # A resolved row no longer holds the tracks.
        assert index.active_review_for_tracks(ids) == current

    def test_dismiss_then_restore(self, index: LibraryIndex) -> None:
        rid = save(index, track_ids(index))
        assert index.dismiss_review(rid)
        assert not index.dismiss_review(rid)  # no-op
        assert [r.id for r in index.list_reviews(cr.DISMISSED)] == [rid]
        assert index.restore_review(rid) == cr.OPEN
        assert status_of(index, rid) == cr.OPEN
        assert index.restore_review(rid) == cr.OPEN  # not dismissed: unchanged

    def test_restore_after_the_tags_moved_is_stale(self, index: LibraryIndex) -> None:
        rid = save(index, track_ids(index))
        index.dismiss_review(rid)
        # A writer with no hook (an older build, a raw tool): only restore's
        # own comparison can see it.
        index._conn.execute("UPDATE tracks SET album = 'Elsewhere'")
        index._conn.commit()
        assert index.restore_review(rid) == cr.STALE
        assert status_of(index, rid) == cr.STALE

    def test_an_unknown_status_reads_stale_and_still_holds_its_tracks(
        self, index: LibraryIndex
    ) -> None:
        ids = track_ids(index)
        rid = save(index, ids)
        index._conn.execute("UPDATE curation_reviews SET status = 'archived'")
        index._conn.commit()
        assert status_of(index, rid) == cr.STALE
        with pytest.raises(ReviewConflict):
            save(index, ids)

    def test_a_missing_review_raises(self, index: LibraryIndex) -> None:
        assert index.get_review(42) is None
        with pytest.raises(KeyError):
            index.dismiss_review(42)
        with pytest.raises(KeyError):
            index.restore_review(42)

    def test_another_thread_reads_what_this_one_saved(
        self, index: LibraryIndex
    ) -> None:
        rid = save(index, track_ids(index))
        seen: list[Any] = []
        t = threading.Thread(target=lambda: seen.append(index.get_review(rid)))
        t.start()
        t.join()
        assert seen and seen[0] is not None and seen[0].id == rid


class TestNotification:
    def test_each_change_notifies_once_after_its_commit(
        self, index: LibraryIndex, tmp_path: Path
    ) -> None:
        seen: list[str] = []

        def on_change() -> None:
            # Read through another connection: the change must be committed.
            conn = sqlite3.connect(str(tmp_path / "library.db"))
            row = conn.execute(
                "SELECT status FROM curation_reviews ORDER BY id DESC"
            ).fetchone()
            conn.close()
            seen.append(row[0] if row else "")

        index.on_review_changed = on_change
        rid = save(index, track_ids(index))
        assert seen == [cr.OPEN]
        index.dismiss_review(rid)
        assert seen == [cr.OPEN, cr.DISMISSED]
        index.dismiss_review(rid)  # no change, no notice
        index.restore_review(rid)
        assert seen == [cr.OPEN, cr.DISMISSED, cr.OPEN]
        index.check_proposal(rid)  # still ok: nothing changed
        assert len(seen) == 3

    def test_a_refused_save_does_not_notify(self, index: LibraryIndex) -> None:
        calls: list[int] = []
        index.on_review_changed = lambda: calls.append(1)
        ids = track_ids(index)
        save(index, ids)
        with pytest.raises(ReviewConflict):
            save(index, ids)
        assert calls == [1]


class TestIdentity:
    def test_a_renamed_album_keeps_its_review_by_track_ids(
        self, tmp_path: Path, make_audio: MakeAudio
    ) -> None:
        root = tmp_path / "music"
        paths = tagged_album(root, make_audio)
        index = LibraryIndex(tmp_path / "library.db")
        try:
            scan(index, root)
            ids = ids_by_path(index, paths)
            old_album = index._album_ids_of(ids)[ids[0]]
            rid = save(index, ids)
            for p in paths:
                write_album_tags_to_file(p, "Album (Fixed)", "Artist")
                bump(p)
            scan(index, root)
            scan(index, root)
            review = index.get_review(rid)
            assert review is not None
            assert review.track_ids == tuple(sorted(ids))
            assert index.active_review_for_tracks(ids) == review
            new_albums = set(index._album_ids_of(ids).values())
            assert old_album not in new_albums and len(new_albums) == 1
            # The positive control for keying by tracks: a review keyed by
            # albums.id would point at a row that no longer exists.
            assert (
                index._conn.execute(
                    "SELECT 1 FROM albums WHERE id = ?", (old_album,)
                ).fetchone()
                is None
            )
        finally:
            index.close()
