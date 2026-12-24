"""Undo a review through the existing tag writers (KAMP-841).

Real containers for every format, the real scanner and a real index. A
"fix" is applied the way Kamp's own writers do it (pending tag sources,
then the write, then a scan), recorded with DB-visible values, and undone.
"""

from __future__ import annotations

import itertools
import os
import pickle
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

import pytest

from kamp_core import curation_review as cr
from kamp_core import curation_undo
from kamp_core.library import (
    PENDING_TAG_SOURCE_TTL,
    UNDO_CLAIM_TTL,
    LibraryIndex,
    _read_tags,
    write_album_tags_to_file,
    write_title_to_file,
)
from kamp_core.tag_provenance import TagSource
from tests.test_curation_review_db import (
    MakeAudio,
    bump,
    ids_by_path,
    save,
    scan,
    status_of,
    tagged_album,
)

FORMATS = ["mp3", "flac", "ogg", "m4a"]

FIX: dict[str, Any] = {"album": "Album (Fixed)", "release_date": "2001-05-06"}


def _values(index: LibraryIndex, tid: int, fields: list[str]) -> dict[str, Any]:
    track = index.get_track_by_id(tid)
    assert track is not None
    return {f: getattr(track, f) for f in fields}


def apply_fix(
    index: LibraryIndex,
    root: Path,
    paths: list[Path],
    ids: list[int],
    fix: dict[int, dict[str, Any]],
    source: TagSource = "heuristic",
) -> list[cr.ReviewChange]:
    """Write *fix* (track id -> {field: value}) the way Kamp does; the changes."""
    by_id = dict(zip(ids, paths))
    before = {tid: _values(index, tid, list(f)) for tid, f in fix.items()}
    prior = {tid: index.tag_sources(tid) for tid in fix}
    index.add_pending_tag_sources(
        [(by_id[tid], f, source) for tid, fields in fix.items() for f in fields]
    )
    for tid, fields in fix.items():
        curation_undo.write_files(by_id[tid], fields)
        bump(by_id[tid])
    scan(index, root)
    changes = []
    for tid, fields in fix.items():
        after = _values(index, tid, list(fields))
        for f in fields:
            assert after[f] != before[tid][f], f"the fix did not change {f}"
            changes.append(
                cr.ReviewChange(tid, f, before[tid][f], after[f], prior[tid][f])
            )
    return changes


@pytest.fixture(params=FORMATS)
def album(
    request: pytest.FixtureRequest, tmp_path: Path, make_audio: MakeAudio
) -> Iterator[tuple[LibraryIndex, Path, list[Path], list[int]]]:
    root = tmp_path / "music"
    paths = tagged_album(root, make_audio, ext=request.param)
    index = LibraryIndex(tmp_path / "library.db")
    scan(index, root)
    yield index, root, paths, ids_by_path(index, paths)
    index.close()


Album = tuple[LibraryIndex, Path, list[Path], list[int]]


def _fixed(album: Album, fix: dict[str, Any] | None = None) -> tuple[int, list[Any]]:
    index, root, paths, ids = album
    changes = apply_fix(index, root, paths, ids, {t: dict(fix or FIX) for t in ids})
    return save(index, ids, changes=changes), changes


def _disk(path: Path) -> dict[str, Any]:
    track = _read_tags(path)
    assert track is not None
    return {
        "album": track.album,
        "album_artist": track.album_artist,
        "release_date": track.release_date,
        "title": track.title,
        "label": track.label,
    }


class TestFullUndo:
    def test_undo_restores_disk_db_and_provenance(self, album: Album) -> None:
        index, root, paths, ids = album
        rid, _changes = _fixed(album)
        assert index.tag_sources(ids[0])["album"] == "heuristic"
        results = index.undo_review(rid)
        assert isinstance(results, list)
        assert {r.status for r in results} == {cr.UNDO_RESTORED}
        for p, tid in zip(paths, ids):
            assert _disk(p)["album"] == "Album"
            assert _disk(p)["release_date"] == "2001"
            assert _values(index, tid, ["album", "release_date"]) == {
                "album": "Album",
                "release_date": "2001",
            }
            assert index.tag_sources(tid)["album"] == "import"
            assert index.tag_sources(tid)["release_date"] == "import"
        review = index.get_review(rid)
        assert review is not None
        assert (review.status, review.resolution) == (cr.RESOLVED, cr.UNDONE)
        assert all(c.undone_at is not None for c in review.changes)
        assert [r["status"] for r in review.last_undo] == [cr.UNDO_RESTORED] * 3
        # The rescan that follows sees nothing new and changes nothing.
        scan(index, root)
        for p in paths:
            bump(p)
        scan(index, root)
        assert status_of(index, rid) == cr.RESOLVED
        assert isinstance(index.undo_review(rid), cr.ProposalCheck)

    def test_an_album_artist_date_and_label_restore_to_empty(
        self, tmp_path: Path, make_audio: MakeAudio, album: Album
    ) -> None:
        # Review F12: restoring "" must remove the tag, not leave an empty
        # one the reader falls back over. artist is empty too, because the
        # reader's album-artist fallback is the track artist.
        index, root, paths, ids = album
        ext = paths[0].suffix.lstrip(".")
        bare_root = tmp_path / "bare"
        bare = make_audio(bare_root / f"01.{ext}")
        write_title_to_file(bare, "Bare")
        scan(index, bare_root)
        [tid] = ids_by_path(index, [bare])
        assert _values(index, tid, ["album_artist", "release_date", "label"]) == {
            "album_artist": "",
            "release_date": "",
            "label": "",
        }
        changes = apply_fix(
            index,
            bare_root,
            [bare],
            [tid],
            {tid: {"album_artist": "X", "release_date": "1999", "label": "L"}},
        )
        rid = save(index, [tid], changes=changes)
        results = index.undo_review(rid)
        assert isinstance(results, list) and results[0].status == cr.UNDO_RESTORED
        assert _values(index, tid, ["album_artist", "release_date", "label"]) == {
            "album_artist": "",
            "release_date": "",
            "label": "",
        }
        on_disk = _disk(bare)
        assert (on_disk["album_artist"], on_disk["release_date"], on_disk["label"]) == (
            "",
            "",
            "",
        )
        assert status_of(index, rid) == cr.RESOLVED

    def test_an_album_only_undo_leaves_the_album_artist_alone(
        self, album: Album
    ) -> None:
        index, root, paths, ids = album
        rid, _ = _fixed(album, {"album": "Only Album"})
        index.undo_review(rid)
        for p in paths:
            assert _disk(p)["album"] == "Album"
            assert _disk(p)["album_artist"] == "Artist"

    def test_title_and_label_undo_through_the_library_writers(
        self, album: Album
    ) -> None:
        index, root, paths, ids = album
        rid, _ = _fixed(album, {"title": "Better", "label": "Other Label"})
        index.undo_review(rid)
        for i, p in enumerate(paths, start=1):
            assert _disk(p)["title"] == f"Song {i}"
            assert _disk(p)["label"] == "Label"
        assert status_of(index, rid) == cr.RESOLVED


@pytest.fixture
def mp3_album(tmp_path: Path, make_audio: MakeAudio) -> Iterator[Album]:
    root = tmp_path / "music"
    paths = tagged_album(root, make_audio)
    index = LibraryIndex(tmp_path / "library.db")
    scan(index, root)
    yield index, root, paths, ids_by_path(index, paths)
    index.close()


class TestProvenance:
    def test_undo_restores_the_previous_source_not_import(
        self, mp3_album: Album
    ) -> None:
        # The pending rows left before the write carry the previous source
        # (KAMP-840): an undone MusicBrainz value is mb again, not import.
        index, root, paths, ids = mp3_album
        index._record_tag_sources({t: {"album": "mb"} for t in ids})
        index._conn.commit()
        rid, changes = _fixed(mp3_album, {"album": "Fixed"})
        assert {c.previous_source for c in changes} == {"mb"}
        assert index.tag_sources(ids[0])["album"] == "heuristic"
        index.undo_review(rid)
        assert {index.tag_sources(t)["album"] for t in ids} == {"mb"}


class TestPartialUndo:
    def test_a_missing_and_an_empty_file_fail_alone_and_a_retry_resolves(
        self, mp3_album: Album
    ) -> None:
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album)
        kept = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths[:2]}
        paths[0].unlink()
        # A sync placeholder: emptied, with the mtime the scanner knows.
        paths[1].write_bytes(b"")
        os.utime(paths[1], ns=(kept[paths[1]][1], kept[paths[1]][1]))
        results = index.undo_review(rid)
        assert isinstance(results, list)
        by_id = {r.track_id: r for r in results}
        assert (by_id[ids[0]].status, by_id[ids[0]].code) == (
            cr.UNDO_FAILED,
            cr.FILE_MISSING,
        )
        assert (by_id[ids[1]].status, by_id[ids[1]].code) == (
            cr.UNDO_FAILED,
            cr.WRITE_REFUSED,
        )
        assert by_id[ids[1]].message == cr.UNDO_FAILURE_TEXT[cr.WRITE_REFUSED]
        assert by_id[ids[2]].status == cr.UNDO_RESTORED
        assert paths[1].read_bytes() == b""  # never written into
        assert _disk(paths[2])["album"] == "Album"
        review = index.get_review(rid)
        assert review is not None
        assert (review.status, review.resolution) == (cr.OPEN, None)
        failed = {r["track_id"]: r["code"] for r in review.last_undo if r["code"]}
        assert failed == {ids[0]: cr.FILE_MISSING, ids[1]: cr.WRITE_REFUSED}
        # The failures' pending rows were dropped: nothing waits to mislabel
        # the next change to those files.
        pending = index._conn.execute(
            "SELECT COUNT(*) FROM pending_tag_sources"
        ).fetchone()[0]
        assert pending == 0

        # Fix the files and retry: only what is left is planned.
        for p, (data, mtime_ns) in kept.items():
            p.write_bytes(data)
            os.utime(p, ns=(mtime_ns, mtime_ns))
        retry = index.undo_review(rid)
        assert isinstance(retry, list)
        assert {r.track_id for r in retry} == {ids[0], ids[1]}
        assert {r.status for r in retry} == {cr.UNDO_RESTORED}
        review = index.get_review(rid)
        assert review is not None
        assert (review.status, review.resolution) == (cr.RESOLVED, cr.UNDONE)

    def test_an_empty_file_gets_no_tag_block_from_a_title_undo(
        self, mp3_album: Album
    ) -> None:
        # The MP3 title writer is lenient (a blank tag set over a missing
        # header), so only undo's own guard keeps a placeholder empty.
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album, {"title": "Better"})
        mtime_ns = paths[0].stat().st_mtime_ns
        paths[0].write_bytes(b"")
        os.utime(paths[0], ns=(mtime_ns, mtime_ns))
        results = index.undo_review(rid)
        assert isinstance(results, list)
        by_id = {r.track_id: r for r in results}
        assert by_id[ids[0]].code == cr.WRITE_REFUSED
        assert paths[0].read_bytes() == b""

    def test_a_field_changed_after_the_fix_is_a_conflict_and_kept(
        self, mp3_album: Album
    ) -> None:
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album)
        # The user edits the album of one track after the fix (outside Kamp).
        write_album_tags_to_file(paths[0], "Theirs", "Artist")
        bump(paths[0])
        scan(index, root)
        assert status_of(index, rid) == cr.STALE  # and undo is still allowed
        results = index.undo_review(rid)
        assert isinstance(results, list)
        by_id = {r.track_id: r for r in results}
        assert by_id[ids[0]].status == cr.UNDO_CONFLICT
        assert by_id[ids[0]].conflicts == ("album",)
        assert by_id[ids[0]].restored == ("release_date",)
        assert _disk(paths[0])["album"] == "Theirs"  # never overwritten
        assert _disk(paths[0])["release_date"] == "2001"
        assert _disk(paths[1])["album"] == "Album"
        review = index.get_review(rid)
        assert review is not None
        assert review.status != cr.RESOLVED

    def test_a_stale_row_with_no_conflict_undoes_completely(
        self, mp3_album: Album
    ) -> None:
        # Review F1: a user edit to a field the fix did not touch makes the
        # row stale but must not make the fix un-undoable.
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album)
        index.update_track_artist(ids[0], "Someone")
        assert status_of(index, rid) == cr.STALE
        results = index.undo_review(rid)
        assert isinstance(results, list)
        assert {r.status for r in results} == {cr.UNDO_RESTORED}
        assert status_of(index, rid) == cr.RESOLVED

    def test_restoring_a_missing_number_fails_that_track(
        self, mp3_album: Album
    ) -> None:
        index, root, paths, ids = mp3_album
        change = cr.ReviewChange(ids[0], "track_number", 0, 1, "import")
        rid = save(index, ids, changes=[change])
        results = index.undo_review(rid)
        assert isinstance(results, list)
        assert (results[0].status, results[0].code) == (
            cr.UNDO_FAILED,
            cr.CANNOT_CLEAR_NUMBER,
        )
        assert status_of(index, rid) == cr.OPEN

    def test_a_removed_track_fails_alone(self, mp3_album: Album) -> None:
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album)
        index.remove_track(paths[2])
        results = index.undo_review(rid)
        assert isinstance(results, list)
        by_id = {r.track_id: r for r in results}
        assert by_id[ids[2]].code == cr.TRACK_MISSING
        assert by_id[ids[0]].status == cr.UNDO_RESTORED
        assert status_of(index, rid) == cr.STALE  # short of a member

    def test_no_mix_short_of_all_success_is_ever_resolved(
        self, mp3_album: Album
    ) -> None:
        # The property, through the real finish_undo, over every per-track
        # mix of the four statuses for a three-track album.
        index, root, paths, ids = mp3_album
        statuses = [cr.UNDO_RESTORED, cr.UNDO_ALREADY, cr.UNDO_CONFLICT, cr.UNDO_FAILED]
        for mix in itertools.product(statuses, repeat=3):

            def fake(plan: cr.UndoPlan, mix: tuple[str, ...] = mix) -> list[Any]:
                return [
                    cr.UndoTrackResult(
                        track_id=t.track_id,
                        path=t.path,
                        status=s,
                        restored=tuple(t.writes) if s == cr.UNDO_RESTORED else (),
                        already=tuple(t.writes) if s == cr.UNDO_ALREADY else (),
                    )
                    for t, s in zip(plan.tracks, mix)
                ]

            rid = save(
                index,
                ids,
                changes=[cr.ReviewChange(t, "label", "Old", "Label") for t in ids],
            )
            index.undo_review(rid, write=fake)
            review = index.get_review(rid)
            assert review is not None
            ok = all(s in (cr.UNDO_RESTORED, cr.UNDO_ALREADY) for s in mix)
            assert (review.resolution == cr.UNDONE) is ok, mix
            assert (review.status == cr.RESOLVED) is ok, mix
            if not ok:
                index.dismiss_review(rid)
                index._conn.execute(
                    "UPDATE curation_reviews SET status = 'resolved',"
                    " resolution = 'superseded' WHERE id = ?",
                    (rid,),
                )
                index._conn.commit()

    def test_results_that_skip_a_planned_track_never_resolve(
        self, mp3_album: Album
    ) -> None:
        # The second guard behind undo_complete: every recorded change must
        # be undone, whatever the results claim.
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album)

        def only_first(plan: cr.UndoPlan) -> list[cr.UndoTrackResult]:
            return curation_undo.write_undo(plan)[:1]

        index.undo_review(rid, write=only_first)
        review = index.get_review(rid)
        assert review is not None
        assert review.resolution is None and review.status != cr.RESOLVED


class TestRefusals:
    def test_an_unscanned_disk_change_is_refused_before_any_write(
        self, mp3_album: Album
    ) -> None:
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album)
        bump(paths[1])
        before = [p.read_bytes() for p in paths]
        check = index.undo_review(rid)
        assert isinstance(check, cr.ProposalCheck)
        assert check.code == cr.FILES_CHANGED
        assert [p.read_bytes() for p in paths] == before
        # The refusal left no claim and no pending rows behind.
        row = index._conn.execute(
            "SELECT undo_claimed_at FROM curation_reviews WHERE id = ?", (rid,)
        ).fetchone()
        assert row[0] is None
        assert (
            index._conn.execute("SELECT COUNT(*) FROM pending_tag_sources").fetchone()[
                0
            ]
            == 0
        )

    def test_a_file_changed_after_the_plan_is_not_written(
        self, mp3_album: Album
    ) -> None:
        # The write-phase guard (review F9): the plan passed, then the file
        # changed before the writer reached it.
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album)
        plan = index.plan_undo(rid)
        assert isinstance(plan, cr.UndoPlan)
        bump(paths[0])
        before = paths[0].read_bytes()
        results = curation_undo.write_undo(plan)
        by_id = {r.track_id: r for r in results}
        assert by_id[ids[0]].code == cr.FILE_CHANGED
        assert paths[0].read_bytes() == before
        assert by_id[ids[1]].status == cr.UNDO_RESTORED
        index.finish_undo(rid, plan, results)
        assert status_of(index, rid) != cr.RESOLVED

    def test_a_superseded_review_is_refused(self, mp3_album: Album) -> None:
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album)
        save(index, ids, replaces=rid)
        check = index.undo_review(rid)
        assert isinstance(check, cr.ProposalCheck)
        assert check.code == cr.REVIEW_SUPERSEDED

    def test_a_review_with_nothing_recorded_has_nothing_to_undo(
        self, mp3_album: Album
    ) -> None:
        index, root, paths, ids = mp3_album
        rid = save(index, ids)
        check = index.undo_review(rid)
        assert isinstance(check, cr.ProposalCheck)
        assert check.code == cr.NOTHING_TO_UNDO
        assert check.message == cr.REFUSAL_TEXT[cr.NOTHING_TO_UNDO]

    def test_two_connections_racing_for_one_undo(
        self, mp3_album: Album, tmp_path: Path
    ) -> None:
        # Review F16: the claim is in the DB, so a second process (here a
        # second index on its own connection) is refused.
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album)
        other = LibraryIndex(tmp_path / "library.db")
        try:
            plan = index.plan_undo(rid)
            assert isinstance(plan, cr.UndoPlan)
            refused = other.plan_undo(rid)
            assert isinstance(refused, cr.ProposalCheck)
            assert refused.code == cr.UNDO_IN_PROGRESS
            # From another thread too (KAMP-720: one connection per thread).
            seen: list[Any] = []
            t = threading.Thread(target=lambda: seen.append(index.plan_undo(rid)))
            t.start()
            t.join()
            assert seen[0].code == cr.UNDO_IN_PROGRESS
            index.finish_undo(rid, plan, curation_undo.write_undo(plan))
            assert status_of(other, rid) == cr.RESOLVED
        finally:
            other.close()

    def test_a_claim_older_than_the_ttl_can_be_taken_over(
        self, mp3_album: Album
    ) -> None:
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album)
        assert isinstance(index.plan_undo(rid), cr.UndoPlan)
        index._conn.execute(
            "UPDATE curation_reviews SET undo_claimed_at = undo_claimed_at - ?",
            (UNDO_CLAIM_TTL + 1,),
        )
        index._conn.commit()
        assert isinstance(index.plan_undo(rid), cr.UndoPlan)

    def test_a_writer_that_raises_releases_the_claim(self, mp3_album: Album) -> None:
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album)

        def boom(plan: cr.UndoPlan) -> list[Any]:
            raise RuntimeError("child died")

        with pytest.raises(RuntimeError):
            index.undo_review(rid, write=boom)
        assert isinstance(index.plan_undo(rid), cr.UndoPlan)


class TestPhases:
    def test_before_write_runs_before_the_first_write(self, mp3_album: Album) -> None:
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album)
        seen: list[tuple[list[str], list[str]]] = []

        def before(paths_to_write: list[str]) -> None:
            seen.append((paths_to_write, [_disk(p)["album"] for p in paths]))

        index.undo_review(rid, before_write=before)
        assert len(seen) == 1
        assert sorted(seen[0][0]) == sorted(str(p) for p in paths)
        assert seen[0][1] == ["Album (Fixed)"] * 3

    def test_a_watcher_scan_between_write_and_finish_is_not_an_outside_change(
        self, mp3_album: Album
    ) -> None:
        # KAMP-838's watcher scans after a tag rewrite, which can land before
        # finish_undo. The review's expected state makes it a re-baseline.
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album)
        during: list[str] = []

        def write_then_scan(plan: cr.UndoPlan) -> list[cr.UndoTrackResult]:
            results = curation_undo.write_undo(plan)
            scan(index, root)
            during.append(status_of(index, rid))
            return results

        index.undo_review(rid, write=write_then_scan)
        assert during == [cr.OPEN]
        assert status_of(index, rid) == cr.RESOLVED

    def test_an_outside_change_with_the_undo_is_still_stale(
        self, mp3_album: Album
    ) -> None:
        # The expected state covers exactly what undo wrote: another field
        # changed in the same window is an outside change.
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album)
        during: list[str] = []

        def write_plus_outside(plan: cr.UndoPlan) -> list[cr.UndoTrackResult]:
            results = curation_undo.write_undo(plan)
            write_title_to_file(paths[0], "Outside")
            scan(index, root)
            during.append(status_of(index, rid))
            return results

        index.undo_review(rid, write=write_plus_outside)
        assert during == [cr.STALE]

    def test_a_crash_after_the_write_does_not_strand_the_row(
        self, mp3_album: Album
    ) -> None:
        # Review F14: the files are restored, finish_undo never runs, the
        # claim and the pending rows lapse, a scan reads the files: stale.
        # Undo must still complete (every field is already back).
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album)
        plan = index.plan_undo(rid)
        assert isinstance(plan, cr.UndoPlan)
        curation_undo.write_undo(plan)
        index._conn.execute(
            "UPDATE curation_reviews SET undo_claimed_at = undo_claimed_at - ?",
            (UNDO_CLAIM_TTL + 1,),
        )
        index._conn.execute(
            "UPDATE pending_tag_sources SET created_at = created_at - ?",
            (PENDING_TAG_SOURCE_TTL + 1,),
        )
        index._conn.commit()
        scan(index, root)
        assert status_of(index, rid) == cr.STALE
        results = index.undo_review(rid)
        assert isinstance(results, list)
        assert {r.status for r in results} == {cr.UNDO_ALREADY}
        assert status_of(index, rid) == cr.RESOLVED

    def test_finish_does_no_file_io_and_the_writer_reads_only_its_files(
        self, mp3_album: Album
    ) -> None:
        # Review F13: the DB phase must not re-read the album. Only the files
        # the write phase wrote are read back, by the write phase.
        index, root, paths, ids = mp3_album
        changes = apply_fix(
            index, root, paths, ids, {ids[1]: {"album": "One Track Fixed"}}
        )
        rid = save(index, ids, changes=changes)
        plan = index.plan_undo(rid)
        assert isinstance(plan, cr.UndoPlan)
        read: list[Path] = []
        real = curation_undo.read_indexable_track

        def counting(path: Path) -> Any:
            read.append(path)
            return real(path)

        with patch.object(curation_undo, "read_indexable_track", counting):
            results = curation_undo.write_undo(plan)
        assert read == [paths[1]]

        def no_io(path: Path) -> Any:
            raise AssertionError(f"finish_undo read {path}")

        with patch("kamp_core.library._read_tags", no_io):
            assert index.finish_undo(rid, plan, results) == cr.RESOLVED

    def test_the_plan_and_results_cross_a_process_boundary(
        self, mp3_album: Album
    ) -> None:
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album)
        plan = index.plan_undo(rid)
        assert isinstance(plan, cr.UndoPlan)
        assert pickle.loads(pickle.dumps(plan)) == plan
        results = curation_undo.write_undo(plan)
        assert pickle.loads(pickle.dumps(results)) == results
        index.finish_undo(rid, plan, results)


class TestNotification:
    def test_an_undo_notifies_after_it_commits(
        self, mp3_album: Album, tmp_path: Path
    ) -> None:
        index, root, paths, ids = mp3_album
        rid, _ = _fixed(mp3_album)
        seen: list[str] = []

        def on_change() -> None:
            conn = sqlite3.connect(str(tmp_path / "library.db"))
            seen.append(
                conn.execute(
                    "SELECT status FROM curation_reviews WHERE id = ?", (rid,)
                ).fetchone()[0]
            )
            conn.close()

        index.on_review_changed = on_change
        index.undo_review(rid)
        assert seen[-1] == cr.RESOLVED
