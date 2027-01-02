"""The import pipeline records ``mb`` and ``heuristic`` (KAMP-840).

The pipeline writes tags in the watch folder and moves the files into the
library. It leaves pending rows at each destination before the move, and
the library scan that follows records them. Each test runs the real
pipeline against a scratch DB and then scans the library, twice where the
second scan matters (the KAMP-759 lesson).

Network: MusicBrainz is stubbed at ``KampMusicBrainzTagger.resolve``
(``tests/mb_stubs.py``; ``tag_release`` on the Bandcamp path), and ``tagger._mb_call`` raises (the ``offline`` fixture), as is artwork.
"""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from kamp_core.library import (
    DownloadOverrides,
    LibraryIndex,
    LibraryScanner,
    write_artist_to_file,
)
from kamp_core.tag_provenance import user_edits
from kamp_daemon import mover
from kamp_daemon.config import Config
from kamp_daemon.ext.builtin.musicbrainz import KampMusicBrainzTagger
from tests.mb_stubs import stub_resolve
from kamp_daemon.pipeline_impl import run
from tests.test_pipeline_local_repair import (  # noqa: F401 (fixtures)
    TITLES,
    _damaged_album,
    _enriched,
    _release,
    _mp3,
    config,
    offline,
)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "lib.db"
    LibraryIndex(path).close()
    return path


def _scan(config: Config, db: Path) -> dict[str, dict[str, str]]:
    """Scan the library; {title: tag sources} for every track."""
    assert config.paths.library is not None
    idx = LibraryIndex(db)
    try:
        LibraryScanner(idx).scan(config.paths.library)
        rows = idx._conn.execute("SELECT id, title FROM tracks").fetchall()
        return {r["title"]: idx.tag_sources(r["id"]) for r in rows}
    finally:
        idx.close()


def _pending(db: Path) -> int:
    idx = LibraryIndex(db)
    try:
        return int(
            idx._conn.execute("SELECT COUNT(*) FROM pending_tag_sources").fetchone()[0]
        )
    finally:
        idx.close()


def _not_import(sources: dict[str, str]) -> dict[str, str]:
    return {f: s for f, s in sources.items() if s != "import"}


def _item(config: Config) -> Path:
    assert config.paths.watch_folder is not None
    return config.paths.watch_folder / "Real Album"


def test_local_repairs_are_recorded_as_heuristic(config: Config, db: Path) -> None:
    # Every file carries a release MBID the offline lookup doesn't know, so
    # the album is held (KAMP-862) and only the repair writes: track 3's
    # number, track 2's year, 4 and 5's album, and every file's total
    # (recorded since KAMP-850).
    _damaged_album(_item(config))
    run(_item(config), config, index_path=db)
    got = {t: _not_import(s) for t, s in _scan(config, db).items()}
    total = {"track_total": "heuristic"}
    assert got == {
        "Alpha": total,
        "Bravo": {**total, "release_date": "heuristic"},
        "Charlie": {**total, "track_number": "heuristic"},
        "Delta": {**total, "album": "heuristic"},
        "Echo": {**total, "album": "heuristic"},
    }
    assert _pending(db) == 0  # consumed by the scan


def test_a_musicbrainz_overwrite_is_recorded_as_mb_over_the_repair(
    config: Config, db: Path
) -> None:
    _damaged_album(_item(config), mbid="")
    # A finer date than every file's year: MusicBrainz changes it, over
    # track 2's repaired year too.
    release = _release(5, artist="The Band", album="Real Album")
    release["date"] = "2001-05-06"
    with stub_resolve(release=release):
        run(_item(config), config, index_path=db)
    first = _scan(config, db)
    # KAMP-862: a note is the read-back's, so only a value MusicBrainz
    # changed is mb. The titles, album artist and artist ("The Band") were
    # already MusicBrainz's, so they stay as the file (or the repair) left
    # them; KAMP-866's artist rule and the old title over-claim are gone.
    # Disc 1 is no change either: the scanner reads a file with no disc as 1.
    mb = {
        "release_date": "mb",
        "mb_release_id": "mb",
        # The writer's UFID is a frame the scanner reads (KAMP-860).
        "mb_recording_id": "mb",
        "mb_release_group_id": "mb",
        # The repair's: MusicBrainz counts five tracks too, so it changed nothing.
        "track_total": "heuristic",
    }
    assert {t: _not_import(s) for t, s in first.items()} == {
        "Alpha": mb,
        "Bravo": mb,
        "Charlie": {**mb, "track_number": "heuristic"},
        "Delta": {**mb, "album": "heuristic"},
        "Echo": {**mb, "album": "heuristic"},
    }
    # A second scan (the files are untouched) changes nothing.
    assert _scan(config, db) == first


def test_a_credit_that_changes_the_artist_is_recorded_as_mb(
    config: Config, db: Path
) -> None:
    # KAMP-866: only a credit that changed the file's value is MusicBrainz's.
    _damaged_album(_item(config), mbid="")
    release = _release(
        5,
        artist="The Band",
        album="Real Album",
        credits=["", "The Band feat. Guest", "", "", ""],
    )
    with stub_resolve(release=release):
        run(_item(config), config, index_path=db)
    sources = _scan(config, db)
    assert sources["Bravo"]["artist"] == "mb"
    assert {sources[t]["artist"] for t in TITLES if t != "Bravo"} == {"import"}


def test_a_differently_named_match_is_recorded_as_mb(config: Config, db: Path) -> None:
    # KAMP-862 removed the conflict gate: the match is written (flagged),
    # and its names are MusicBrainz's, over track 4's repaired album too.
    _damaged_album(_item(config), mbid="")
    release = _release(5, artist="Someone Else", album="Other Album")
    with stub_resolve(release=release):
        run(_item(config), config, index_path=db)
    sources = _scan(config, db)
    assert sources["Delta"]["album"] == "mb"
    assert {sources[t]["album_artist"] for t in TITLES} == {"mb"}


def test_a_reimport_over_a_user_edit_keeps_it(config: Config, db: Path) -> None:
    # KAMP-868: same song at the same path, so the move replaces the file,
    # but the user's artist is written into it first and stays `user`. The
    # album case is KAMP-869's: a real album edit renames the folder, so
    # the re-drop never reaches this path.
    release = _release(5, artist="The Band", album="Real Album")
    _damaged_album(_item(config), mbid="")
    with stub_resolve(release=release):
        run(_item(config), config, index_path=db)
    _scan(config, db)
    assert config.paths.library is not None
    idx = LibraryIndex(db)
    alpha = idx.get_track_by_path(next(config.paths.library.rglob("01 - Alpha.mp3")))
    assert alpha is not None
    # As the artist endpoint does it: the file, then the DB and its record.
    write_artist_to_file(alpha.file_path, "Mine")
    edit = user_edits(alpha.id, {"artist": alpha.artist}, {"artist": "Mine"})
    idx.update_track_artist(alpha.id, "Mine", tag_sources=edit)
    idx.close()

    _damaged_album(_item(config), mbid="")
    with stub_resolve(release=release):
        run(_item(config), config, index_path=db)
    assert _scan(config, db)["Alpha"]["artist"] == "user"
    idx = LibraryIndex(db)
    try:
        after = idx.get_track_by_id(alpha.id)
        assert after is not None and after.artist == "Mine"
    finally:
        idx.close()


def test_a_bandcamp_download_records_its_mbid_and_the_users_title(
    config: Config, db: Path
) -> None:
    idx = LibraryIndex(db)
    idx.upsert_collection_item("S1", mode="local", band_name="B", item_title="A")
    item = _item(config)
    for i in (1, 2):
        _mp3(
            item / f"0{i} - {TITLES[i - 1]}.mp3",
            album="A",
            album_artist="B",
            artist="B",
            title=TITLES[i - 1],
            trck=str(i),
            date="2001",
        )
    idx.add_pending_ingest(str(item), "S1", "T1")
    idx.close()
    # The effective album names are stamped too, but not recorded: they may
    # be the user's or Bandcamp's, and the overrides can't say which.
    edits = DownloadOverrides(album_artist="B", album="A", titles={1: "My Title"})
    with (
        patch.object(
            KampMusicBrainzTagger,
            "tag_release",
            return_value=_enriched(2, artist="X", album="Y"),
        ),
        patch.object(
            LibraryIndex, "download_overrides_for_sale_item", return_value=edits
        ),
    ):
        run(item, config, index_path=db)
    got = {t: _not_import(s) for t, s in _scan(config, db).items()}
    assert got == {
        "My Title": {"title": "user", "mb_release_id": "mb"},
        "Bravo": {"mb_release_id": "mb"},
    }


def test_a_failed_move_leaves_no_rows_for_the_files_that_stayed(
    config: Config, db: Path
) -> None:
    _damaged_album(_item(config))
    real_move = mover.shutil.move
    calls = {"n": 0}

    def flaky(src: str, dest: Path) -> object:
        calls["n"] += 1
        if calls["n"] == 3:
            raise OSError("disk full")
        return real_move(src, dest)

    with (
        stub_resolve(),
        patch.object(mover.shutil, "move", flaky),
    ):
        run(_item(config), config, index_path=db)
    # The mover carries on past a failure: four files moved and keep their
    # rows for the scan; the one that stayed (quarantined) has none, so no
    # later file at its destination inherits them.
    idx = LibraryIndex(db)
    uris = {
        r[0] for r in idx._conn.execute("SELECT DISTINCT uri FROM pending_tag_sources")
    }
    idx.close()
    assert config.paths.library is not None
    moved = {os.path.normpath(str(p)) for p in config.paths.library.rglob("*.mp3")}
    assert len(moved) == 4
    # Every file has a total patch, so all four have rows; Charlie stayed.
    assert {os.path.basename(u) for u in uris} == {
        "01 - Alpha.mp3",
        "02 - Bravo.mp3",
        "04 - Delta.mp3",
        "05 - Echo.mp3",
    }
    assert {os.path.normpath(u) for u in uris} <= moved


def test_a_provenance_failure_never_fails_the_import(config: Config, db: Path) -> None:
    _damaged_album(_item(config))
    with (
        stub_resolve(),
        patch.object(
            LibraryIndex, "add_pending_tag_sources", side_effect=RuntimeError("db")
        ),
    ):
        run(_item(config), config, index_path=db)
    assert config.paths.library is not None
    assert len(list(config.paths.library.rglob("*.mp3"))) == 5
    assert {s for t in _scan(config, db).values() for s in t.values()} == {"import"}


def test_without_an_index_the_pipeline_records_nothing(config: Config) -> None:
    # Unit-test and bare-drop runs have no DB: the steps still note sources,
    # and the move simply has nowhere to leave them.
    _damaged_album(_item(config))
    with stub_resolve():
        run(_item(config), config)
    assert config.paths.library is not None
    assert len(list(config.paths.library.rglob("*.mp3"))) == 5


def test_move_to_library_reports_the_final_pairs_before_moving(
    tmp_path: Path,
) -> None:
    watch = tmp_path / "w"
    lib = tmp_path / "lib"
    src = _mp3(watch / "01.mp3", album="A", album_artist="B", title="T", trck="1")
    seen: list[tuple[Path, Path, bool]] = []

    def on_planned(pairs: list[tuple[Path, Path]]) -> None:
        seen.extend((s, d, s.exists()) for s, d in pairs)

    out = mover.move_to_library(
        [src],
        watch,
        lib,
        "{album_artist}/{album}/{track:02d} - {title}.{ext}",
        on_planned=on_planned,
    )
    assert seen == [(src, out[0], True)]  # called while the source was in place
