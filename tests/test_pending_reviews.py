"""KAMP-862: a flagged or held import leaves its review for the scan.

The pipeline writes a pending row in ``_on_planned`` (after KAMP-868's
overlay, before the move), keyed by each member's destination uri. The scan
that finds every readable member indexed saves the review and deletes the
row in one transaction (``LibraryIndex.apply_pending_reviews``, run at the
end of every ``LibraryScanner.scan``).

Everything runs the real pipeline against a real ``LibraryIndex`` and
``LibraryScanner``; MusicBrainz is stubbed with a hydrated release dict
(``tests/mb_stubs.py``) and the autouse ``offline`` fixture answers
anything else as a 404. Undo runs in process (``undo_review``).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from kamp_core import curation_review as cr
from kamp_core import library as lib
from kamp_core.library import LibraryIndex, LibraryScanner
from kamp_core.tag_reader import read_track_tags
from kamp_daemon import mover, pipeline_impl
from kamp_daemon.config import Config
from kamp_daemon.ext.builtin.coverart import KampCoverArtArchive
from kamp_daemon.ext.types import ArtworkResult
from kamp_daemon.mover import MoveError
from kamp_daemon.pipeline_impl import _fetch_and_embed_via_extension as REAL_ART
from kamp_daemon.pipeline_impl import run
from kamp_daemon.tagger import NoReleaseFoundError
from tests.mb_stubs import raw_release, stub_resolve
from tests.test_pipeline_local_repair import (  # noqa: F401 (fixtures)
    _mp3,
    config,
    offline,
)

TITLES = ("Alpha", "Bravo", "Charlie", "Delta", "Echo")


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "lib.db"
    LibraryIndex(path).close()
    return path


def _scan(config: Config, db: Path) -> None:
    assert config.paths.library is not None
    idx = LibraryIndex(db)
    try:
        LibraryScanner(idx).scan(config.paths.library)
    finally:
        idx.close()


def _reviews(db: Path) -> list[cr.Review]:
    idx = LibraryIndex(db)
    try:
        return idx.list_reviews()
    finally:
        idx.close()


def _pending(db: Path) -> list[sqlite3.Row]:
    idx = LibraryIndex(db)
    try:
        return idx._conn.execute(
            "SELECT * FROM pending_curation_reviews ORDER BY id"
        ).fetchall()
    finally:
        idx.close()


def _members(db: Path) -> list[tuple[str, int]]:
    idx = LibraryIndex(db)
    try:
        return [
            (os.path.basename(r[0]), int(r[1]))
            for r in idx._conn.execute(
                "SELECT uri, readable FROM pending_curation_review_members ORDER BY uri"
            )
        ]
    finally:
        idx.close()


def _album(
    config: Config,
    *,
    name: str = "Real Album",
    n: int = 4,
    year_off: bool = True,
    blank_album: bool = True,
) -> Path:
    """*n* fake MP3s: track 2 a stray year, track 4 no album, no totals.

    (A blank album artist would not do: the scanner reads it as the track
    artist, so its repair is no change in the DB's form.)"""
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / name
    for i in range(1, n + 1):
        _mp3(
            item / f"{i:02d} - {TITLES[i - 1]}.mp3",
            album="" if (blank_album and i == 4) else "Real Album",
            album_artist="The Band",
            artist="The Band",
            title=TITLES[i - 1],
            trck=str(i),
            date="1987" if (year_off and i == 2) else "2001",
        )
    return item


def _release(n: int = 4, *, title: str = "Real Album") -> dict[str, Any]:
    return raw_release(
        "rel-mb",
        title=title,
        artist="The Band",
        date="2001",
        rg_mbid="rg-mb",
        media=[[TITLES[i] for i in range(n)]],
    )


# ---------------------------------------------------------------- the handoff


def test_a_flagged_import_leaves_a_review_the_next_scan_saves(
    config: Config, db: Path
) -> None:
    with stub_resolve(release=_release()):
        run(_album(config), config, index_path=db)
    assert len(_pending(db)) == 1
    assert _reviews(db) == []
    _scan(config, db)
    assert _pending(db) == []
    (review,) = _reviews(db)
    assert review.outcome == "fix_and_flag"
    assert review.status == cr.OPEN
    assert review.track_count == 4
    # Every change is one undo can restore.
    assert {c.field for c in review.changes} <= set(cr.UNDOABLE_FIELDS)
    assert review.changes, "the import changed nothing undo could restore?"
    evidence = json.loads(_evidence_json(db, review.id))["evidence"]
    assert evidence["not_undoable"] == ["release_group_mbid", "totals"]
    assert evidence["album"]["match"]["tier"] == "ranked"


def _evidence_json(db: Path, rid: int) -> str:
    idx = LibraryIndex(db)
    try:
        return str(
            idx._conn.execute(
                "SELECT evidence_json FROM curation_reviews WHERE id = ?", (rid,)
            ).fetchone()[0]
        )
    finally:
        idx.close()


def test_a_held_import_leaves_a_review_too(config: Config, db: Path) -> None:
    with stub_resolve(raises=NoReleaseFoundError("none")):
        run(_album(config), config, index_path=db)
    _scan(config, db)
    (review,) = _reviews(db)
    assert review.outcome == "hold"
    assert "no_match_found" in review.reasons


def test_an_auto_fix_leaves_no_review(
    config: Config, db: Path, make_audio: Any
) -> None:
    from tests.test_pipeline_evidence import _ogg_album
    from tests.test_pipeline_evidence import _release as clean_release

    item = _ogg_album(config, make_audio)
    with stub_resolve(release=clean_release()):
        run(item, config, index_path=db)
    assert _pending(db) == []
    _scan(config, db)
    assert _reviews(db) == []


def test_a_scan_between_the_insert_and_the_move_leaves_the_row(
    config: Config, db: Path
) -> None:
    # The first-drop gate: the uris are new until the scan that reads the
    # moved files, so an overlapping scan can't claim the row early.
    real_move = mover.move_to_library
    scanned: list[int] = []

    def move_after_a_scan(**kw: Any) -> Any:
        planned = kw["on_planned"]

        def on_planned(pairs: Any) -> None:
            planned(pairs)
            _scan(config, db)
            scanned.append(len(_pending(db)))

        return real_move(**{**kw, "on_planned": on_planned})

    with (
        stub_resolve(release=_release()),
        patch.object(pipeline_impl, "move_to_library", move_after_a_scan),
    ):
        run(_album(config), config, index_path=db)
    assert scanned == [1]
    assert _reviews(db) == []
    _scan(config, db)
    assert len(_reviews(db)) == 1


def test_readable_comes_from_the_final_file_and_keys_the_review(
    config: Config, db: Path
) -> None:
    # H4's shape: a hold with one 0-byte file. That file moves but is never
    # indexed, so the claim must not wait for it, and the review holds the
    # four indexed tracks only.
    item = _album(config)
    (item / "05 - Echo.mp3").write_bytes(b"")
    with stub_resolve(release=_release(5)):
        run(item, config, index_path=db)
    assert sorted(r for _, r in _members(db)) == [0, 1, 1, 1, 1]
    _scan(config, db)
    (review,) = _reviews(db)
    assert review.outcome == "hold"
    assert review.track_count == 4


def test_the_readable_flag_is_read_after_the_writes() -> None:
    # Review minor 7: computed in _pending_review from the source file as it
    # will land, not from the pre-write snapshot.
    import inspect

    body = inspect.getsource(pipeline_impl._pending_review)
    assert "read_indexable_track(src)" in body


def test_a_move_error_discards_the_members_that_stayed(
    config: Config, db: Path
) -> None:
    with (
        stub_resolve(release=_release()),
        patch.object(
            pipeline_impl, "move_to_library", side_effect=_fail_after_planning
        ),
    ):
        run(_album(config), config, index_path=db)
    assert _pending(db) == []
    assert _members(db) == []


def _fail_after_planning(**kw: Any) -> Any:
    files = kw["audio_files"]
    root = kw["library_root"]
    kw["on_planned"]([(f, root / "x" / f.name) for f in files])
    raise MoveError("disk full")


def test_discarding_some_members_keeps_the_row(db: Path, tmp_path: Path) -> None:
    idx = LibraryIndex(db)
    try:
        pid = idx.add_pending_review(
            {"decision": {}}, [(tmp_path / "a.mp3", True), (tmp_path / "b.mp3", True)]
        )
        idx.discard_pending_review_members(pid, [tmp_path / "a.mp3"])
        assert idx.pending_review_ids() == [pid]
        idx.discard_pending_review_members(pid, [tmp_path / "b.mp3"])
        assert idx.pending_review_ids() == []
    finally:
        idx.close()


# ---------------------------------------------------------------- aged rows


def _age(db: Path, seconds: float) -> None:
    idx = LibraryIndex(db)
    try:
        idx._conn.execute(
            "UPDATE pending_curation_reviews SET created_at = created_at - ?",
            (seconds,),
        )
        idx._conn.commit()
    finally:
        idx.close()


def test_an_aged_row_with_no_indexed_member_is_dropped_by_the_first_scan(
    config: Config, db: Path, caplog: pytest.LogCaptureFixture
) -> None:
    idx = LibraryIndex(db)
    try:
        idx.add_pending_review(
            {"decision": {"outcome": "hold"}}, [(config.paths.library / "gone.mp3", True)]  # type: ignore[operator]
        )
    finally:
        idx.close()
    _age(db, lib.PENDING_TAG_SOURCE_TTL + 1)
    # Opening the index (a startup) never touches it: only a scan does.
    LibraryIndex(db).close()
    assert len(_pending(db)) == 1
    with caplog.at_level(logging.WARNING, logger="kamp_core.library"):
        _scan(config, db)
    assert _pending(db) == []
    assert "none of its tracks were indexed in time" in caplog.text


def test_an_aged_row_is_saved_with_the_members_that_resolved(
    config: Config, db: Path
) -> None:
    with stub_resolve(release=_release()):
        run(_album(config), config, index_path=db)
    idx = LibraryIndex(db)
    try:
        pid = idx.pending_review_ids()[0]
        idx._conn.execute(
            "INSERT INTO pending_curation_review_members (pending_id, uri, readable)"
            " VALUES (?, ?, 1)",
            (pid, str(config.paths.library / "never.mp3")),  # type: ignore[operator]
        )
        idx._conn.commit()
    finally:
        idx.close()
    _scan(config, db)
    assert len(_pending(db)) == 1, "a young row waits for its missing member"
    _age(db, lib.PENDING_TAG_SOURCE_TTL + 1)
    _scan(config, db)
    assert _pending(db) == []
    (review,) = _reviews(db)
    assert review.track_count == 4


# ---------------------------------------------------------------- failures


def test_a_deterministic_failure_is_dropped_after_three_attempts(
    config: Config, db: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with stub_resolve(release=_release()):
        run(_album(config), config, index_path=db)
    with patch.object(
        LibraryIndex, "_save_review_locked", side_effect=ValueError("undo cannot")
    ):
        _scan(config, db)
        assert [r["attempts"] for r in _pending(db)] == [1]
        assert _pending(db)[0]["last_error"] == "undo cannot"
        _scan(config, db)
        assert [r["attempts"] for r in _pending(db)] == [2]
        with caplog.at_level(logging.ERROR, logger="kamp_core.library"):
            _scan(config, db)
    assert _pending(db) == []
    assert "after 3 attempts" in caplog.text
    assert _reviews(db) == []


def test_a_locked_database_waits_without_counting_an_attempt(
    config: Config, db: Path
) -> None:
    with stub_resolve(release=_release()):
        run(_album(config), config, index_path=db)
    locked = sqlite3.OperationalError("database is locked")
    with patch.object(LibraryIndex, "_save_review_locked", side_effect=locked):
        for _ in range(4):
            _scan(config, db)
    assert [r["attempts"] for r in _pending(db)] == [0]
    _scan(config, db)
    assert len(_reviews(db)) == 1


def test_a_second_drop_of_an_album_under_review_keeps_the_first_review(
    config: Config, db: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The documented re-drop limit: no second review, the row goes at once.
    with stub_resolve(release=_release()):
        run(_album(config), config, index_path=db)
    _scan(config, db)
    (first,) = _reviews(db)
    with stub_resolve(release=_release()):
        run(_album(config, name="Again"), config, index_path=db)
    with caplog.at_level(logging.INFO, logger="kamp_core.library"):
        _scan(config, db)
    assert _pending(db) == []
    assert [r.id for r in _reviews(db)] == [first.id]
    assert "album already under review; the existing review is kept" in caplog.text


# ---------------------------------------------------------------- the claim


def test_two_overlapping_scans_save_one_review(config: Config, db: Path) -> None:
    with stub_resolve(release=_release()):
        run(_album(config), config, index_path=db)
    a, b = LibraryIndex(db), LibraryIndex(db)
    try:
        LibraryScanner(b)  # b's scan lands while a is between read and claim
        real = LibraryIndex._pending_member_ids

        def b_claims_first(self: LibraryIndex, uris: Any) -> Any:
            got = real(self, uris)
            if self is a:
                assert b.apply_pending_reviews() == 1
            return got

        assert config.paths.library is not None
        with patch.object(LibraryIndex, "apply_pending_reviews", lambda self: 0):
            LibraryScanner(a).scan(config.paths.library)
        with patch.object(LibraryIndex, "_pending_member_ids", b_claims_first):
            assert a.apply_pending_reviews() == 0
    finally:
        a.close()
        b.close()
    assert len(_reviews(db)) == 1


def test_a_claim_sends_one_review_notice(config: Config, db: Path) -> None:
    with stub_resolve(release=_release()):
        run(_album(config), config, index_path=db)
    idx = LibraryIndex(db)
    notices: list[int] = []
    idx.on_review_changed = lambda: notices.append(1)
    try:
        assert config.paths.library is not None
        LibraryScanner(idx).scan(config.paths.library)
        assert notices == [1]
        LibraryScanner(idx).scan(config.paths.library)
        assert notices == [1]
    finally:
        idx.close()


def test_no_syncer_callback_is_added() -> None:
    # KAMP-436: the claim runs in the scanning process's own index, whose
    # on_review_changed the server wires; nothing new reaches the syncer.
    from kamp_daemon.ext.builtin.bandcamp import KampBandcampSyncer
    from kamp_daemon.syncer import Syncer

    for cls in (Syncer, KampBandcampSyncer):
        assert not [n for n in dir(cls) if "review" in n.lower()], cls


# ---------------------------------------------------------------- undo


def test_undo_restores_the_drop_s_tags_but_not_totals_or_the_group_id(
    config: Config, db: Path
) -> None:
    # H2's shape: a year conflict, a local album repair, no totals.
    with stub_resolve(release=_release()):
        run(_album(config), config, index_path=db)
    _scan(config, db)
    (review,) = _reviews(db)
    fields = {c.field for c in review.changes}
    assert {"album", "release_date", "mb_release_id", "mb_recording_id"} <= fields
    idx = LibraryIndex(db)
    try:
        results = idx.undo_review(review.id)
    finally:
        idx.close()
    assert not isinstance(results, cr.ProposalCheck), results
    _scan(config, db)
    assert config.paths.library is not None
    tags = {
        t.title: t
        for t in (
            read_track_tags(p, p.name) for p in config.paths.library.rglob("*.mp3")
        )
    }
    assert tags["Delta"].album == ""
    assert tags["Bravo"].date == "1987"
    assert {t.release_mbid for t in tags.values()} == {""}
    # Documented: undo restores tags only. The totals stay as written.
    assert {t.track_total for t in tags.values()} == {4}


def test_cover_art_archive_art_is_recorded_as_not_undoable(
    config: Config, db: Path
) -> None:
    # Review major 3: a flagged album's CAA art changes embedded_art, which
    # undo can't restore. The review keeps only UNDOABLE_FIELDS changes (a
    # diff over every Track attribute would make save_review refuse it).
    image = ArtworkResult(
        image_bytes=b"\xff\xd8\xff" + b"\x00" * 64, mime_type="image/jpeg"
    )
    with (
        stub_resolve(release=_release()),
        patch.object(pipeline_impl, "_fetch_and_embed_via_extension", REAL_ART),
        patch.object(KampCoverArtArchive, "fetch", return_value=image),
    ):
        run(_album(config), config, index_path=db)
    _scan(config, db)
    (review,) = _reviews(db)
    assert {c.field for c in review.changes} <= set(cr.UNDOABLE_FIELDS)
    evidence = json.loads(_evidence_json(db, review.id))["evidence"]
    assert evidence["not_undoable"][0] == "artwork"
    idx = LibraryIndex(db)
    try:
        arts = {
            bool(r[0])
            for r in idx._conn.execute("SELECT embedded_art FROM track_sources")
        }
    finally:
        idx.close()
    assert arts == {True}


def test_a_review_with_nothing_undoable_is_saved_and_undo_says_so(
    config: Config, db: Path
) -> None:
    # A flagged album whose only writes are totals and the release group:
    # the review flags it for attention, with no change undo could restore.
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Three"
    for i in range(1, 4):
        _mp3(
            item / f"{i:02d} - {TITLES[i - 1]}.mp3",
            album="Real Album",
            album_artist="The Band",
            artist="The Band",
            title=TITLES[i - 1],
            trck=f"{i}/3",
            date="2001",
        )
    release = _release(3)
    with (
        stub_resolve(release=release),
        patch.object(
            pipeline_impl,
            "_write_decision",
            side_effect=lambda *a, **k: None,
        ),
    ):
        run(item, config, index_path=db)
    _scan(config, db)
    (review,) = _reviews(db)
    assert review.outcome == "fix_and_flag"
    assert review.changes == ()
    idx = LibraryIndex(db)
    try:
        refused = idx.plan_undo(review.id)
    finally:
        idx.close()
    assert isinstance(refused, cr.ProposalCheck)
    assert refused.code == cr.NOTHING_TO_UNDO


# ---------------------------------------------------------------- two scans


def test_a_review_survives_a_rescan_unchanged(config: Config, db: Path) -> None:
    # KAMP-759: the second read of a known file is where a change shows.
    with stub_resolve(release=_release()):
        run(_album(config), config, index_path=db)
    _scan(config, db)
    assert config.paths.library is not None
    for p in config.paths.library.rglob("*.mp3"):
        st = p.stat()
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    _scan(config, db)
    (review,) = _reviews(db)
    assert review.status == cr.OPEN
    assert _pending(db) == []


def test_a_bad_row_never_breaks_a_scan(config: Config, db: Path) -> None:
    idx = LibraryIndex(db)
    try:
        idx._conn.execute(
            "INSERT INTO pending_curation_reviews (payload_json, created_at)"
            " VALUES ('not json', ?)",
            (time.time(),),
        )
        idx._conn.commit()
    finally:
        idx.close()
    _scan(config, db)  # must not raise
