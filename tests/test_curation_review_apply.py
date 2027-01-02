"""Accepting a review's proposal (KAMP-845): the store's three phases.

Real files (``make_audio``), the real scanner and a real ``LibraryIndex``.
The proposal comes from ``curation_proposal.propose`` over the store's own
member read, as the API builds it.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

import pytest

from kamp_core import album_evidence as ae
from kamp_core import curation_proposal as cp
from kamp_core import curation_review as cr
from kamp_core import curation_undo
from kamp_core.library import (
    _SCHEMA_VERSION,
    LibraryIndex,
    ReviewStoreUnavailable,
    _read_tags,
)
from tests.test_curation_review_db import (
    MakeAudio,
    backups,
    bump,
    ids_by_path,
    save,
    scan,
    status_of,
    tagged_album,
    version,
)
from tests.test_curation_review_undo import apply_fix

MBID = "22222222-2222-2222-2222-222222222222"
OTHER = "33333333-3333-3333-3333-333333333333"

HOLD = {
    "outcome": "hold",
    "reasons": ["low_confidence_match"],
    "mb_values": [],
    "local_patches": [],
    "kept_user_fields": [],
    "exempt": None,
}


def release(
    mbid: str = MBID, title: str = "Real Album", n: int = 3
) -> ae.ReleaseValues:
    return ae.ReleaseValues(
        mbid=mbid,
        title=title,
        album_artist="Real Artist",
        date="2010-06-01",
        original_date="",
        label="Real Label",
        release_group_mbid="",
        media=(
            ae.ReleaseMedium(
                position=1,
                format="CD",
                track_count=n,
                tracks=tuple(
                    ae.ReleaseTrack(
                        disc=1,
                        position=i,
                        title=f"{title} Song {i}",
                        artist="Real Artist",
                        recording_mbid=f"4444444{i}-4444-4444-4444-444444444444",
                        length=0.0,
                    )
                    for i in range(1, n + 1)
                ),
            ),
        ),
    )


Album = tuple[LibraryIndex, Path, list[Path], list[int]]


@pytest.fixture
def album(tmp_path: Path, make_audio: MakeAudio) -> Iterator[Album]:
    root = tmp_path / "music"
    paths = tagged_album(root, make_audio)
    index = LibraryIndex(tmp_path / "library.db")
    scan(index, root)
    yield index, root, paths, ids_by_path(index, paths)
    index.close()


def held(album: Album) -> int:
    index, _root, _paths, ids = album
    return save(index, ids, decision=HOLD)


def proposal(index: LibraryIndex, rid: int, rel: ae.ReleaseValues) -> cp.Proposal:
    return cp.propose(rid, rel, index.review_member_tracks(rid))


def accept(
    index: LibraryIndex, rid: int, rel: ae.ReleaseValues, **kw: Any
) -> "tuple[list[cr.AcceptTrackResult], str] | cr.ProposalCheck":
    p = proposal(index, rid, rel)
    return index.accept_review(
        rid, release_mbid=p.release_mbid, hashes=p.hashes, writes=p.writes, **kw
    )


def disk(path: Path) -> dict[str, Any]:
    t = _read_tags(path)
    assert t is not None
    return {
        "title": t.title,
        "album": t.album,
        "album_artist": t.album_artist,
        "release_date": t.release_date,
        "label": t.label,
        "mb_release_id": t.mb_release_id,
    }


def set_user(index: LibraryIndex, tid: int, field: str) -> None:
    index._conn.execute(
        "INSERT OR REPLACE INTO track_tag_sources (track_id, field, source)"
        " VALUES (?, ?, 'user')",
        (tid, field),
    )
    index._conn.commit()


class TestAccept:
    def test_accept_writes_files_db_and_provenance_and_resolves(
        self, album: Album
    ) -> None:
        index, _root, paths, ids = album
        rid = held(album)
        out = accept(index, rid, release())
        assert not isinstance(out, cr.ProposalCheck)
        results, status = out
        assert status == cr.RESOLVED
        assert {r.status for r in results} == {cr.ACCEPT_WRITTEN}
        for i, (p, tid) in enumerate(zip(paths, ids), start=1):
            assert disk(p) == {
                "title": f"Real Album Song {i}",
                "album": "Real Album",
                "album_artist": "Real Artist",
                "release_date": "2010-06-01",
                "label": "Real Label",
                "mb_release_id": MBID,
            }
            track = index.get_track_by_id(tid)
            assert track is not None and track.album == "Real Album"
            assert index.tag_sources(tid)["album"] == "mb"
        review = index.get_review(rid)
        assert review is not None
        assert (review.resolution, review.candidate_mbid) == (cr.ACCEPTED, MBID)
        changes = {(c.track_id, c.field): c for c in review.changes}
        assert changes[(ids[0], "album")].previous == "Album"
        assert changes[(ids[0], "album")].new == "Real Album"
        assert {c.field for c in review.changes} <= set(cr.UNDOABLE_FIELDS)
        assert [r["status"] for r in review.last_apply] == [cr.ACCEPT_WRITTEN] * 3
        assert review.last_apply[0]["written"]

    def test_a_user_field_is_never_written(self, album: Album) -> None:
        index, _root, paths, ids = album
        rid = held(album)
        set_user(index, ids[0], "title")
        out = accept(index, rid, release())
        assert not isinstance(out, cr.ProposalCheck)
        assert out[1] == cr.RESOLVED
        assert disk(paths[0])["title"] == "Song 1"
        assert disk(paths[0])["album"] == "Real Album"
        assert disk(paths[1])["title"] == "Real Album Song 2"
        assert index.tag_sources(ids[0])["title"] == "user"

    def test_a_write_naming_a_user_field_is_refused_inside_the_lock(
        self, album: Album
    ) -> None:
        index, _root, paths, ids = album
        rid = held(album)
        p = proposal(index, rid, release())
        set_user(index, ids[0], "title")  # after the proposal was computed
        check = index.plan_apply(
            rid, release_mbid=MBID, hashes=p.hashes, writes=p.writes
        )
        assert isinstance(check, cr.ProposalCheck)
        assert check.code == cr.PROPOSAL_CHANGED
        assert disk(paths[0])["title"] == "Song 1"

    def test_hashes_other_than_the_members_are_refused(self, album: Album) -> None:
        index, _root, _paths, _ids = album
        rid = held(album)
        p = proposal(index, rid, release())
        bad = {tid: "0" * 64 for tid in p.hashes}
        check = index.plan_apply(rid, release_mbid=MBID, hashes=bad, writes=p.writes)
        assert isinstance(check, cr.ProposalCheck)
        assert check.code == cr.PROPOSAL_CHANGED

    def test_retagged_files_are_refused_stale_then_reopened(self, album: Album) -> None:
        index, root, paths, _ids = album
        rid = held(album)
        p = proposal(index, rid, release())
        curation_undo.write_files(paths[1], {"title": "Edited Elsewhere"})
        bump(paths[1])
        scan(index, root)
        check = index.plan_apply(
            rid, release_mbid=MBID, hashes=p.hashes, writes=p.writes
        )
        assert isinstance(check, cr.ProposalCheck)
        assert check.code in (cr.TAGS_CHANGED, cr.REVIEW_STALE)
        assert status_of(index, rid) == cr.STALE
        assert index.reopen_review(rid) == (cr.OPEN, None)
        out = accept(index, rid, release())
        assert not isinstance(out, cr.ProposalCheck) and out[1] == cr.RESOLVED

    def test_a_file_changed_since_the_scan_is_refused_and_releases_the_claim(
        self, album: Album
    ) -> None:
        index, root, paths, _ids = album
        rid = held(album)
        bump(paths[0])
        check = accept(index, rid, release())
        assert isinstance(check, cr.ProposalCheck)
        assert check.code == cr.FILES_CHANGED
        scan(index, root)
        out = accept(index, rid, release())
        assert not isinstance(out, cr.ProposalCheck) and out[1] == cr.RESOLVED

    def test_an_empty_proposal_writes_nothing(self, album: Album) -> None:
        index, _root, paths, _ids = album
        rid = held(album)
        assert accept(index, rid, release()) != ()
        before = [p.stat().st_mtime_ns for p in paths]
        rid2 = save(index, album[3], decision=HOLD)
        assert proposal(index, rid2, release()).empty
        assert [p.stat().st_mtime_ns for p in paths] == before

    def test_a_scan_between_the_write_and_finish_does_not_stale_the_review(
        self, album: Album
    ) -> None:
        index, root, _paths, _ids = album
        rid = held(album)

        def write_then_scan(plan: cr.ApplyPlan) -> list[cr.AcceptTrackResult]:
            results = curation_undo.write_accept(plan)
            scan(index, root)  # the watcher's scan, before finish_apply
            assert status_of(index, rid) == cr.OPEN
            return results

        out = accept(index, rid, release(), write=write_then_scan)
        assert not isinstance(out, cr.ProposalCheck) and out[1] == cr.RESOLVED

    def test_a_writer_that_raises_releases_the_claim_and_pending_rows(
        self, album: Album
    ) -> None:
        index, _root, _paths, _ids = album
        rid = held(album)

        def boom(plan: cr.ApplyPlan) -> list[cr.AcceptTrackResult]:
            raise RuntimeError("child died")

        with pytest.raises(RuntimeError):
            accept(index, rid, release(), write=boom)
        assert (
            index._conn.execute("SELECT COUNT(*) FROM pending_tag_sources").fetchone()[
                0
            ]
            == 0
        )
        out = accept(index, rid, release())
        assert not isinstance(out, cr.ProposalCheck) and out[1] == cr.RESOLVED


@pytest.mark.skipif(sys.platform == "win32", reason="chmod is POSIX here (KAMP-281)")
class TestPartialFailure:
    def test_a_failed_track_keeps_the_review_open_and_a_retry_writes_only_it(
        self, album: Album
    ) -> None:
        index, _root, paths, ids = album
        rid = held(album)
        os.chmod(paths[1], 0o444)
        try:
            out = accept(index, rid, release())
        finally:
            os.chmod(paths[1], 0o644)
        assert not isinstance(out, cr.ProposalCheck)
        results, status = out
        assert status == cr.OPEN
        failed = [r for r in results if r.status == cr.ACCEPT_FAILED]
        assert [r.track_id for r in failed] == [ids[1]]
        assert failed[0].code == cr.WRITE_FAILED
        review = index.get_review(rid)
        assert review is not None and review.resolution is None
        assert sum(r["status"] == cr.ACCEPT_FAILED for r in review.last_apply) == 1
        assert {c.track_id for c in review.changes} == {ids[0], ids[2]}
        assert disk(paths[1])["album"] == "Album"

        # The retry's proposal holds only the failed track.
        p = proposal(index, rid, release())
        assert set(p.writes) == {ids[1]}
        mtimes = {p_: p_.stat().st_mtime_ns for p_ in (paths[0], paths[2])}
        out = accept(index, rid, release())
        assert not isinstance(out, cr.ProposalCheck) and out[1] == cr.RESOLVED
        assert {p_: p_.stat().st_mtime_ns for p_ in (paths[0], paths[2])} == mtimes
        assert disk(paths[1])["album"] == "Real Album"


class TestUndoAfterAccept:
    def test_a_picked_release_on_a_fix_and_flag_row_undoes_to_pre_import(
        self, album: Album
    ) -> None:
        index, root, paths, ids = album
        # The import's fix (fix and flag): recorded with pre-import values.
        fix = {"album": "Album (Fixed)", "release_date": "2001-05-06"}
        changes = apply_fix(index, root, paths, ids, {t: dict(fix) for t in ids})
        rid = save(index, ids, changes=changes)
        # The user picks another release and accepts it.
        out = accept(index, rid, release(mbid=OTHER, title="Picked"))
        assert not isinstance(out, cr.ProposalCheck) and out[1] == cr.RESOLVED
        review = index.get_review(rid)
        assert review is not None
        album_change = next(
            c for c in review.changes if (c.track_id, c.field) == (ids[0], "album")
        )
        # The original previous is kept; new is the accepted value, so undo
        # classifies it as planned, not a conflict.
        assert (album_change.previous, album_change.new) == ("Album", "Picked")
        results = index.undo_review(rid)
        assert isinstance(results, list)
        assert {r.status for r in results} == {cr.UNDO_RESTORED}, [
            (r.status, r.conflicts) for r in results
        ]
        for i, p in enumerate(paths, start=1):
            got = disk(p)
            assert (got["album"], got["release_date"], got["title"]) == (
                "Album",
                "2001",
                f"Song {i}",
            )
            assert got["mb_release_id"] == ""
        review = index.get_review(rid)
        assert review is not None
        assert (review.status, review.resolution) == (cr.RESOLVED, cr.UNDONE)


class TestClaim:
    def test_accept_and_undo_share_one_claim_with_their_own_words(
        self, album: Album
    ) -> None:
        index, root, paths, ids = album
        changes = apply_fix(index, root, paths, ids, {ids[0]: {"album": "Fixed"}})
        rid = save(index, ids, changes=changes)
        p = proposal(index, rid, release())
        plan = index.plan_apply(
            rid, release_mbid=MBID, hashes=p.hashes, writes=p.writes
        )
        assert isinstance(plan, cr.ApplyPlan)
        undo = index.plan_undo(rid)
        assert isinstance(undo, cr.ProposalCheck)
        assert undo.code == cr.ACCEPT_IN_PROGRESS
        again = index.plan_apply(
            rid, release_mbid=MBID, hashes=p.hashes, writes=p.writes
        )
        assert isinstance(again, cr.ProposalCheck)
        assert again.code == cr.ACCEPT_IN_PROGRESS
        index.release_apply(rid, plan)
        undo_plan = index.plan_undo(rid)
        assert isinstance(undo_plan, cr.UndoPlan)
        blocked = index.plan_apply(
            rid, release_mbid=MBID, hashes=p.hashes, writes=p.writes
        )
        assert isinstance(blocked, cr.ProposalCheck)
        assert blocked.code == cr.UNDO_IN_PROGRESS
        index.release_undo(rid, undo_plan)


class TestReopen:
    def test_a_resolved_review_is_refused(self, album: Album) -> None:
        index, _root, _paths, _ids = album
        rid = held(album)
        assert index.resolve_review(rid).ok
        assert index.reopen_review(rid) == (cr.RESOLVED, cr.REVIEW_NOT_OPEN)

    def test_a_dismissed_review_is_left_dismissed(self, album: Album) -> None:
        index, _root, _paths, _ids = album
        rid = held(album)
        index.dismiss_review(rid)
        assert index.reopen_review(rid) == (cr.DISMISSED, None)
        assert status_of(index, rid) == cr.DISMISSED

    def test_a_deleted_track_drops_the_review(self, album: Album) -> None:
        index, root, paths, _ids = album
        rid = held(album)
        paths[2].unlink()
        scan(index, root)
        assert index.reopen_review(rid) == (cr.STALE, cr.TRACKS_MISSING)
        assert index.dropped_reason(rid) == cr.TRACKS_MISSING
        assert status_of(index, rid) == cr.STALE


class TestReads:
    def test_counts_and_summaries_read_in_constant_queries(self, album: Album) -> None:
        index, root, paths, ids = album
        a = save(index, ids[:1], decision=HOLD)
        b = save(index, ids[1:2], decision=HOLD)
        save(index, ids[2:], decision=HOLD)
        index.dismiss_review(b)
        statements: list[str] = []
        index._conn.set_trace_callback(statements.append)
        try:
            counts = index.review_counts()
            summaries = index.review_summaries(cr.OPEN)
        finally:
            index._conn.set_trace_callback(None)
        assert counts == {cr.OPEN: 2, cr.DISMISSED: 1, cr.STALE: 0}
        assert {s.id for s in summaries} == {a, a + 2}
        assert len(statements) <= 4
        assert index.dropped_reason(a) is None

    def test_revalidate_takes_the_write_lock_only_when_something_moved(
        self, album: Album
    ) -> None:
        index, root, paths, _ids = album
        rid = held(album)
        with patch.object(index, "check_proposal", side_effect=AssertionError):
            assert index.revalidate_review(rid).ok
        curation_undo.write_files(paths[0], {"title": "Outside"})
        bump(paths[0])
        # The scan hook marks it; an unhooked change is caught here instead.
        index._conn.execute(
            "UPDATE curation_review_tracks SET state_hash = 'x' WHERE review_id = ?",
            (rid,),
        )
        index._conn.commit()
        check = index.revalidate_review(rid)
        assert check.code in (cr.FILES_CHANGED, cr.TAGS_CHANGED)
        scan(index, root)
        index._conn.execute(
            "UPDATE curation_reviews SET status = 'open' WHERE id = ?", (rid,)
        )
        index._conn.execute(
            "UPDATE curation_review_tracks SET state_hash = 'x' WHERE review_id = ?",
            (rid,),
        )
        index._conn.commit()
        assert index.revalidate_review(rid).code == cr.TAGS_CHANGED
        assert status_of(index, rid) == cr.STALE

    def test_a_version_1_row_still_reads(self, album: Album) -> None:
        index, _root, _paths, ids = album
        rid = save(index, ids, decision=HOLD, evidence={"album": {"match": {}}})
        index._conn.execute(
            "UPDATE curation_reviews SET evidence_version = 1 WHERE id = ?", (rid,)
        )
        index._conn.commit()
        review = index.get_review(rid)
        assert review is not None and review.evidence_version == 1
        assert cp.stored_candidates(review.evidence) == []
        assert review.last_apply is None


# ---------------------------------------------------------------- v69


def make_v68(db: Path) -> None:
    """A current DB taken back to v68: the two v69 columns dropped."""
    index = LibraryIndex(db)
    index.close()
    conn = sqlite3.connect(str(db))
    conn.execute("DROP VIEW IF EXISTS tracks_with_stats")
    for name in ("last_apply_json", "write_claim"):
        conn.execute(f"ALTER TABLE curation_reviews DROP COLUMN {name}")
    conn.execute("UPDATE schema_version SET version = 68")
    conn.commit()
    conn.close()


class TestV69Migration:
    def test_v68_gets_the_columns_and_one_backup(self, tmp_path: Path) -> None:
        db = tmp_path / "library.db"
        make_v68(db)
        index = LibraryIndex(db)
        try:
            assert version(index) == _SCHEMA_VERSION
            assert index.list_reviews() == []
            assert len(backups(tmp_path)) == 1
        finally:
            index.close()
        LibraryIndex(db).close()
        assert len(backups(tmp_path)) == 1

    def test_no_backup_stays_at_v68_and_the_store_reads_unavailable(
        self, tmp_path: Path
    ) -> None:
        db = tmp_path / "library.db"
        make_v68(db)
        with patch.object(LibraryIndex, "_backup_db", return_value=False):
            index = LibraryIndex(db)
            try:
                assert version(index) == 68
                with pytest.raises(ReviewStoreUnavailable):
                    index.review_counts()
            finally:
                index.close()
        index = LibraryIndex(db)
        try:
            assert version(index) == _SCHEMA_VERSION
            assert index.review_counts()[cr.OPEN] == 0
        finally:
            index.close()

    def test_a_store_call_runs_v69_lazily(self, tmp_path: Path) -> None:
        db = tmp_path / "library.db"
        make_v68(db)
        with patch.object(LibraryIndex, "_backup_db", return_value=False):
            index = LibraryIndex(db)
        try:
            assert version(index) == 68
            assert index.review_counts()[cr.OPEN] == 0
            assert version(index) == _SCHEMA_VERSION
        finally:
            index.close()


def test_last_apply_json_holds_no_reread(album: Album) -> None:
    index, _root, _paths, _ids = album
    rid = held(album)
    accept(index, rid, release())
    raw = index._conn.execute(
        "SELECT last_apply_json FROM curation_reviews WHERE id = ?", (rid,)
    ).fetchone()[0]
    assert all("reread" not in r for r in json.loads(raw))
