"""A review survives rescans and goes stale on real changes (KAMP-841).

Real files, the real scanner, a real index. Every "survives" test runs
scan -> ``os.utime`` -> scan again (KAMP-759) and asserts after the second.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Iterator

import pytest

from kamp_core import curation_review as cr
from kamp_core.library import (
    LibraryIndex,
    LibraryScanner,
    Track,
    write_artist_to_file,
    write_meta_tags_to_file,
    write_title_to_file,
)
from kamp_core.tag_writer import write_track_fields
from tests.test_curation_review_db import (
    MakeAudio,
    bump,
    ids_by_path,
    save,
    scan,
    status_of,
    tagged_album,
)


@pytest.fixture
def setup(
    tmp_path: Path, make_audio: MakeAudio
) -> Iterator[tuple[LibraryIndex, Path, list[Path], list[int]]]:
    root = tmp_path / "music"
    paths = tagged_album(root, make_audio)
    index = LibraryIndex(tmp_path / "library.db")
    scan(index, root)
    yield index, root, paths, ids_by_path(index, paths)
    index.close()


Setup = tuple[LibraryIndex, Path, list[Path], list[int]]


def _traced_scan(index: LibraryIndex, root: Path) -> list[str]:
    statements: list[str] = []
    index._conn.set_trace_callback(statements.append)
    try:
        scan(index, root)
    finally:
        index._conn.set_trace_callback(None)
    return statements


def _review_statements(statements: list[str]) -> list[str]:
    """Statements against the review store's tables.

    KAMP-862's import handoff is read by every scan, one SELECT of the
    pending ids, which finds nothing to do here; that read (and only it)
    is allowed.
    """
    pending = [s for s in statements if "pending_curation" in s]
    assert pending == ["SELECT id FROM pending_curation_reviews ORDER BY id"], pending
    return [s for s in statements if "curation_" in s and s not in pending]


class TestRescan:
    def test_an_mtime_only_rescan_touches_no_review_table(self, setup: Setup) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        for p in paths:
            bump(p)
        idle = _traced_scan(index, root)
        # The rescan really re-read the files (else this is vacuous).
        assert any(s.lstrip().startswith("UPDATE tracks SET title") for s in idle)
        assert not _review_statements(idle)
        assert status_of(index, rid) == cr.OPEN

        # Positive control: the same shape of scan with a real change does.
        write_title_to_file(paths[0], "Retitled")
        bump(paths[0])
        changed = _traced_scan(index, root)
        assert _review_statements(changed)
        assert status_of(index, rid) == cr.STALE

    def test_a_genre_only_change_is_not_stale(self, setup: Setup) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        write_meta_tags_to_file(paths[0], genres=["Jazz"])
        bump(paths[0])
        statements = _traced_scan(index, root)
        assert index.get_track_by_id(ids[0]).genre == "Jazz"  # type: ignore[union-attr]
        assert not _review_statements(statements)
        assert status_of(index, rid) == cr.OPEN


class TestOutsideChange:
    @pytest.mark.parametrize("start", [cr.OPEN, cr.DISMISSED])
    def test_an_outside_edit_makes_it_stale(self, setup: Setup, start: str) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        if start == cr.DISMISSED:
            index.dismiss_review(rid)
        write_track_fields(paths[1], {"album": "Picard Says"})
        bump(paths[1])
        scan(index, root)
        assert status_of(index, rid) == cr.STALE
        scan(index, root)
        assert status_of(index, rid) == cr.STALE

    def test_a_resolved_review_keeps_its_status(self, setup: Setup) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        assert index.resolve_review(rid).ok
        write_title_to_file(paths[0], "Elsewhere")
        bump(paths[0])
        scan(index, root)
        review = index.get_review(rid)
        assert review is not None
        assert (review.status, review.resolution) == (cr.RESOLVED, cr.ACCEPTED)

    def test_another_kamp_write_to_a_member_is_a_change(self, setup: Setup) -> None:
        # Review F5: Re-check or the pipeline leaving pending rows is Kamp,
        # but not this review. The proposal no longer describes the tags.
        index, root, paths, ids = setup
        rid = save(index, ids)
        index.add_pending_tag_sources([(paths[0], "album", "heuristic")])
        write_track_fields(paths[0], {"album": "Re-checked"})
        bump(paths[0])
        scan(index, root)
        assert index.tag_sources(ids[0])["album"] == "heuristic"  # Kamp's write
        assert status_of(index, rid) == cr.STALE


class TestEdits:
    def test_an_album_rename_by_the_user_is_stale(self, setup: Setup) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        index.rename_album_tracks_bulk(
            [(p, p) for p in paths], "Mine", "Artist", time.time()
        )
        assert status_of(index, rid) == cr.STALE

    def test_an_album_meta_edit_is_stale(self, setup: Setup) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        index.update_album_meta("Artist", "Album", release_date="1999")
        assert status_of(index, rid) == cr.STALE

    def test_a_genre_edit_is_not_stale(self, setup: Setup) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        index.update_album_meta("Artist", "Album", genre="Jazz")
        assert status_of(index, rid) == cr.OPEN

    def test_a_track_artist_edit_is_stale(self, setup: Setup) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        index.update_track_artist(ids[2], "Someone")
        assert status_of(index, rid) == cr.STALE

    def test_an_mbid_edit_is_stale(self, setup: Setup) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        index.update_track_mb_recording_id(ids[0], "rec-1")
        assert status_of(index, rid) == cr.STALE

    def test_an_edit_outside_the_review_changes_nothing(
        self, setup: Setup, tmp_path: Path, make_audio: MakeAudio
    ) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids[:2])
        index.update_track_artist(ids[2], "Someone")
        assert status_of(index, rid) == cr.OPEN

    def test_an_extension_metadata_update_is_stale_at_once(self, setup: Setup) -> None:
        # Review F18: not only at the next open's sweep.
        index, root, paths, ids = setup
        index.update_track_mb_recording_id(ids[0], "rec-1")
        rid = save(index, ids)
        index.apply_metadata_update("ext.test", "rec-1", {"title": "From Ext"})
        assert status_of(index, rid) == cr.STALE

    def test_a_file_moved_outside_kamp_over_a_user_title_is_stale(
        self, setup: Setup, tmp_path: Path
    ) -> None:
        # Review F2: the scanner's moved-by-MBID path calls move_track with
        # no tag sources when the old title is the user's, yet the title
        # column still changes.
        index, root, paths, ids = setup
        index.add_pending_tag_sources([(paths[0], "mb_recording_id", "mb")])
        from kamp_core.library import write_track_mbid_to_file

        write_track_mbid_to_file(paths[0], mb_recording_id="rec-9")
        bump(paths[0])
        scan(index, root)
        index._record_tag_sources({ids[0]: {"title": "user"}})
        index._conn.commit()
        rid = save(index, ids)
        moved = paths[0].with_name("moved.mp3")
        paths[0].rename(moved)
        write_title_to_file(moved, "Moved Title")
        scan(index, root)
        assert index.get_track_by_id(ids[0]).title == "Moved Title"  # type: ignore[union-attr]
        assert index.tag_sources(ids[0])["title"] == "user"
        assert status_of(index, rid) == cr.STALE


class TestRemovedAndGrown:
    def test_a_removed_member_reads_stale_and_refuses_a_proposal(
        self, setup: Setup
    ) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        paths[2].unlink()
        scan(index, root)
        review = index.get_review(rid)
        assert review is not None
        assert review.status == cr.STALE
        assert review.track_ids == tuple(sorted(ids[:2]))
        check = index.resolve_review(rid)
        assert check.code == cr.TRACKS_MISSING

    def test_a_new_track_in_the_album_makes_it_stale(
        self, setup: Setup, make_audio: MakeAudio
    ) -> None:
        # Review F15: a downloaded missing track makes "Incomplete tracklist"
        # wrong.
        index, root, paths, ids = setup
        rid = save(index, ids)
        extra = make_audio(paths[0].with_name("04.mp3"))
        from kamp_core.library import write_album_tags_to_file

        write_album_tags_to_file(extra, "Album", "Artist", artist="Artist")
        write_track_fields(extra, {"track_number": 4})
        scan(index, root)
        assert status_of(index, rid) == cr.STALE

    def test_a_track_retagged_into_the_album_makes_it_stale(
        self, setup: Setup, make_audio: MakeAudio
    ) -> None:
        index, root, paths, ids = setup
        other = tagged_album(root, make_audio, n=1, album="Other")
        scan(index, root)
        rid = save(index, ids)
        write_track_fields(other[0], {"album": "Album", "album_artist": "Artist"})
        bump(other[0])
        scan(index, root)
        assert status_of(index, rid) == cr.STALE

    def test_growth_while_no_hook_ran_is_caught_at_open(
        self, setup: Setup, tmp_path: Path
    ) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        album_id = index._album_ids_of(ids)[ids[0]]
        index._conn.execute(
            "INSERT INTO tracks (title, artist, album_artist, album, album_id)"
            " VALUES ('Bonus', 'Artist', 'Artist', 'Album', ?)",
            (album_id,),
        )
        index._conn.commit()
        assert status_of(index, rid) == cr.OPEN
        reopened = LibraryIndex(tmp_path / "library.db")
        try:
            assert status_of(reopened, rid) == cr.STALE
        finally:
            reopened.close()


class TestSweep:
    def test_a_change_no_hook_saw_is_stale_at_the_next_open(
        self, setup: Setup, tmp_path: Path
    ) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        # An older build's edit, or a writer that records nothing.
        index._conn.execute(
            "UPDATE tracks SET title = 'Old Build' WHERE id = ?", (ids[0],)
        )
        index._conn.commit()
        assert status_of(index, rid) == cr.OPEN
        reopened = LibraryIndex(tmp_path / "library.db")
        try:
            assert status_of(reopened, rid) == cr.STALE
        finally:
            reopened.close()

    def test_an_unchanged_library_stays_open_across_opens(
        self, setup: Setup, tmp_path: Path
    ) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        for _ in range(2):
            reopened = LibraryIndex(tmp_path / "library.db")
            try:
                assert status_of(reopened, rid) == cr.OPEN
            finally:
                reopened.close()


def _stream(n: int, **kw: Any) -> Track:
    base: dict[str, Any] = dict(
        file_path=Path(f"bandcamp://123/{n}"),
        title=f"Canon {n}",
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
        source="bandcamp",
    )
    base.update(kw)
    return Track(**base)


class TestMerge:
    def test_a_download_merged_into_a_reviewed_stream_is_not_stale(
        self, tmp_path: Path, make_audio: MakeAudio
    ) -> None:
        # Review F3: the merge fills the survivor's blank label from the
        # file (a hashed field). That is Kamp's merge, not an outside change,
        # so it re-baselines; the reopen's sweep must agree.
        db = tmp_path / "library.db"
        index = LibraryIndex(db)
        try:
            index.upsert_many([_stream(1), _stream(2)])
            stream_ids = [t.id for t in index.all_tracks()]
            rid = save(index, stream_ids)
            lib = tmp_path / "lib"
            path = make_audio(lib / "01.mp3")
            write_title_to_file(path, "Canon 1")
            write_artist_to_file(path, "B")
            write_track_fields(
                path, {"album": "A", "album_artist": "B", "track_number": 1}
            )
            write_meta_tags_to_file(path, label="L")
            scanner = LibraryScanner(index)
            scanner.scan(lib)
            assert sorted(t.id for t in index.all_tracks()) == sorted(stream_ids)
            assert index.get_track_by_id(stream_ids[0]).label == "L"  # type: ignore[union-attr]
            bump(path)
            scanner.scan(lib)
            assert status_of(index, rid) == cr.OPEN
        finally:
            index.close()
        reopened = LibraryIndex(db)
        try:
            assert status_of(reopened, rid) == cr.OPEN
        finally:
            reopened.close()

    def _pair(self, index: LibraryIndex, tmp_path: Path) -> tuple[int, int]:
        from tests.test_curation_review_db import make_track

        index.upsert_many(
            [
                make_track(tmp_path / "s.mp3", album="S", label=""),
                make_track(tmp_path / "l.mp3", album="L", label="Label"),
            ]
        )
        s = index.get_track_by_path(tmp_path / "s.mp3").id  # type: ignore[union-attr]
        lo = index.get_track_by_path(tmp_path / "l.mp3").id  # type: ignore[union-attr]
        return s, lo

    def _merge(self, index: LibraryIndex, survivor: int, loser: int) -> None:
        index._merge_track_into(survivor, loser)
        index._conn.commit()

    def test_survivor_and_loser_in_two_reviews_leave_one_review_each(
        self, tmp_path: Path
    ) -> None:
        # Review F4: one track, one active review.
        index = LibraryIndex(tmp_path / "library.db")
        try:
            s, lo = self._pair(index, tmp_path)
            a = save(index, [s])
            b = save(index, [lo])
            self._merge(index, s, lo)
            holders = index._conn.execute(
                "SELECT review_id FROM curation_review_tracks WHERE track_id = ?",
                (s,),
            ).fetchall()
            assert [r[0] for r in holders] == [a]
            assert status_of(index, a) == cr.OPEN  # label fill re-baselined
            assert status_of(index, b) == cr.STALE
        finally:
            index.close()

    def test_survivor_and_loser_in_one_review_shrink_it(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        try:
            s, lo = self._pair(index, tmp_path)
            rid = save(index, [s, lo])
            self._merge(index, s, lo)
            review = index.get_review(rid)
            assert review is not None
            assert review.track_ids == (s,)
            assert review.track_count == 1
            assert review.status == cr.OPEN
        finally:
            index.close()

    def test_a_losers_membership_and_history_move_to_the_survivor(
        self, tmp_path: Path
    ) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        try:
            s, lo = self._pair(index, tmp_path)
            rid = save(index, [lo], changes=[cr.ReviewChange(lo, "album", "Old", "L")])
            self._merge(index, s, lo)
            review = index.get_review(rid)
            assert review is not None
            assert review.track_ids == (s,)
            assert [c.track_id for c in review.changes] == [s]
            # The membership carried the loser's hash; the merge re-baselined.
            assert review.status == cr.OPEN
        finally:
            index.close()
        reopened = LibraryIndex(tmp_path / "library.db")
        try:
            assert status_of(reopened, rid) == cr.OPEN
        finally:
            reopened.close()


class TestDateBackfill:
    def test_the_bandcamp_date_backfill_re_baselines(self, tmp_path: Path) -> None:
        db = tmp_path / "library.db"
        index = LibraryIndex(db)
        try:
            index.upsert_many([_stream(1, release_date="2001")])
            tid = index.all_tracks()[0].id
            rid = save(index, [tid])
            index.patch_release_date_for_remote_album("123", "2001-05-06")
            assert index.get_track_by_id(tid).release_date == "2001-05-06"  # type: ignore[union-attr]
        finally:
            index.close()
        reopened = LibraryIndex(db)
        try:
            assert status_of(reopened, rid) == cr.OPEN
        finally:
            reopened.close()


class TestProposalCheck:
    """One test per refusal code: the code and its words (the AC)."""

    def _assert(self, check: cr.ProposalCheck, code: str) -> None:
        assert not check.ok
        assert check.code == code
        assert check.message == cr.REFUSAL_TEXT[code]

    def test_an_unchanged_open_proposal_passes(self, setup: Setup) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        assert index.check_proposal(rid) == cr.PROPOSAL_OK
        assert status_of(index, rid) == cr.OPEN

    @pytest.mark.parametrize("how", ["dismissed", "resolved"])
    def test_a_proposal_not_waiting_is_refused(self, setup: Setup, how: str) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        if how == "dismissed":
            index.dismiss_review(rid)
        else:
            assert index.resolve_review(rid).ok
        self._assert(index.check_proposal(rid), cr.REVIEW_NOT_OPEN)
        self._assert(index.resolve_review(rid), cr.REVIEW_NOT_OPEN)

    def test_a_stale_proposal_is_refused(self, setup: Setup) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        index.update_track_artist(ids[0], "Someone")
        self._assert(index.check_proposal(rid), cr.REVIEW_STALE)
        self._assert(index.resolve_review(rid), cr.REVIEW_STALE)

    def test_a_proposal_missing_tracks_is_refused(self, setup: Setup) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        index.remove_track(paths[0])
        self._assert(index.check_proposal(rid), cr.TRACKS_MISSING)

    @pytest.mark.parametrize("how", ["touched", "deleted"])
    def test_files_changed_since_the_scan_are_refused(
        self, setup: Setup, how: str
    ) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        if how == "touched":
            bump(paths[1])  # a write the scanner has not seen yet
        else:
            paths[1].unlink()
        self._assert(index.check_proposal(rid), cr.FILES_CHANGED)
        assert status_of(index, rid) == cr.OPEN

    def test_tags_changed_without_a_hook_are_refused_and_persisted(
        self, setup: Setup
    ) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        index._conn.execute("UPDATE tracks SET album = 'Raw' WHERE id = ?", (ids[0],))
        index._conn.commit()
        self._assert(index.check_proposal(rid), cr.TAGS_CHANGED)
        assert status_of(index, rid) == cr.STALE

    def test_a_grown_album_is_refused(self, setup: Setup) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        album_id = index._album_ids_of(ids)[ids[0]]
        index._conn.execute(
            "INSERT INTO tracks (title, artist, album_artist, album, album_id)"
            " VALUES ('Bonus', 'Artist', 'Artist', 'Album', ?)",
            (album_id,),
        )
        index._conn.commit()
        self._assert(index.check_proposal(rid), cr.REVIEW_STALE)

    def test_accept_rechecks_inside_its_own_transaction(self, setup: Setup) -> None:
        # Review F9: the check is enforced where the proposal is used. A
        # change between a passing check and the accept is refused.
        index, root, paths, ids = setup
        rid = save(index, ids)
        assert index.check_proposal(rid).ok
        index._conn.execute("UPDATE tracks SET title = 'Raced' WHERE id = ?", (ids[1],))
        index._conn.commit()
        self._assert(index.resolve_review(rid), cr.TAGS_CHANGED)
        review = index.get_review(rid)
        assert review is not None
        assert (review.status, review.resolution) == (cr.STALE, None)

    def test_accept_resolves_an_unchanged_proposal(self, setup: Setup) -> None:
        index, root, paths, ids = setup
        rid = save(index, ids)
        assert index.resolve_review(rid).ok
        review = index.get_review(rid)
        assert review is not None
        assert (review.status, review.resolution) == (cr.RESOLVED, cr.ACCEPTED)
        assert index.active_review_for_tracks(ids) is None
