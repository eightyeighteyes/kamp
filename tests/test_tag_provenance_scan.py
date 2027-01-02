"""The scanner's tag provenance rule (KAMP-840), on real files and a real index.

A tag-sourced value reaches the index on every re-read of its file, so each
test here that is about what survives runs ingest -> scan -> ``os.utime`` ->
scan again (the KAMP-759 lesson) and asserts after the second scan.
"""

from __future__ import annotations

import os
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from kamp_core.library import (
    PENDING_TAG_SOURCE_TTL,
    LibraryIndex,
    LibraryScanner,
    Track,
    read_indexable_track,
    write_title_to_file,
)
from kamp_core.tag_provenance import CORE_TAG_FIELDS
from kamp_core.tag_writer import write_track_fields

MakeAudio = Callable[[Path], Path]


@pytest.fixture
def index(tmp_path: Path) -> Iterator[LibraryIndex]:
    idx = LibraryIndex(tmp_path / "library.db")
    yield idx
    idx.close()


def _file(
    make_audio: MakeAudio, path: Path, title: str = "Song", **fields: Any
) -> Path:
    make_audio(path)
    write_title_to_file(path, title)
    write_track_fields(
        path,
        {"album": "A", "album_artist": "B", "track_number": 1, **fields},
    )
    return path


def _bump(path: Path) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


def _tid(index: LibraryIndex, path: Path) -> int:
    track = index.get_track_by_path(path)
    assert track is not None
    return track.id


def _pending(index: LibraryIndex) -> list[tuple[str, str, str]]:
    return [
        (r[0], r[1], r[2])
        for r in index._conn.execute(
            "SELECT uri, field, source FROM pending_tag_sources ORDER BY uri, field"
        )
    ]


def test_the_first_scan_marks_every_field_import(
    tmp_path: Path, make_audio: MakeAudio, index: LibraryIndex
) -> None:
    lib = tmp_path / "lib"
    path = _file(make_audio, lib / "01.mp3")
    LibraryScanner(index).scan(lib)
    rows = index._conn.execute(
        "SELECT field, source FROM track_tag_sources WHERE track_id = ?",
        (_tid(index, path),),
    ).fetchall()
    # Dense: a real row for every field, not just the "missing = import" read.
    assert sorted((r[0], r[1]) for r in rows) == sorted(
        (f, "import") for f in CORE_TAG_FIELDS
    )


def test_an_outside_edit_downgrades_mb_to_import_and_keeps_user(
    tmp_path: Path, make_audio: MakeAudio, index: LibraryIndex
) -> None:
    # One test on purpose: "user stays user" also passes with a scanner that
    # records nothing, and only its mb -> import sibling rules that out.
    lib = tmp_path / "lib"
    path = _file(make_audio, lib / "01.mp3")
    scanner = LibraryScanner(index)
    scanner.scan(lib)
    tid = _tid(index, path)
    index._record_tag_sources(
        {tid: {"title": "mb", "album": "user", "album_artist": "mb"}}
    )
    index._conn.commit()

    # Picard, say: changes title and album, leaves album_artist alone.
    write_title_to_file(path, "Retitled")
    write_track_fields(path, {"album": "Renamed"})
    _bump(path)
    scanner.scan(lib)

    sources = index.tag_sources(tid)
    assert sources["title"] == "import"
    assert sources["album"] == "user"
    assert sources["album_artist"] == "mb"  # unchanged value, record untouched


def test_an_mtime_only_rescan_writes_no_provenance(
    tmp_path: Path, make_audio: MakeAudio, index: LibraryIndex
) -> None:
    lib = tmp_path / "lib"
    path = _file(make_audio, lib / "01.mp3")
    scanner = LibraryScanner(index)
    scanner.scan(lib)

    def traced_scan() -> list[str]:
        statements: list[str] = []
        index._conn.set_trace_callback(statements.append)
        try:
            scanner.scan(lib)
        finally:
            index._conn.set_trace_callback(None)
        return statements

    _bump(path)
    idle = traced_scan()
    # The rescan really re-read the file (else the assertion below is vacuous).
    assert any(s.lstrip().startswith("UPDATE tracks SET title") for s in idle)
    assert not [s for s in idle if "track_tag_sources" in s]

    # Positive control: a real change in the same shape of scan does write.
    write_title_to_file(path, "Retitled")
    _bump(path)
    changed = traced_scan()
    assert any(s.lstrip().startswith("UPDATE tracks SET title") for s in changed)
    assert [s for s in changed if "track_tag_sources" in s]


def test_a_pending_source_lands_on_the_new_track_and_survives_a_rescan(
    tmp_path: Path, make_audio: MakeAudio, index: LibraryIndex
) -> None:
    lib = tmp_path / "lib"
    dest = lib / "01.mp3"
    # The pipeline leaves the row before the file reaches its destination.
    index.add_pending_tag_sources([(dest, "title", "mb"), (dest, "album", "heuristic")])
    _file(make_audio, dest)
    scanner = LibraryScanner(index)
    scanner.scan(lib)
    assert _pending(index) == []

    _bump(dest)
    scanner.scan(lib)
    sources = index.tag_sources(_tid(index, dest))
    assert (sources["title"], sources["album"], sources["artist"]) == (
        "mb",
        "heuristic",
        "import",
    )


def test_a_scan_before_the_write_leaves_the_pending_row_for_the_next_scan(
    tmp_path: Path, make_audio: MakeAudio, index: LibraryIndex
) -> None:
    lib = tmp_path / "lib"
    path = _file(make_audio, lib / "01.mp3")
    scanner = LibraryScanner(index)
    scanner.scan(lib)
    tid = _tid(index, path)

    # Re-check: pending first, then (after an unrelated scan) the write.
    index.add_pending_tag_sources([(path, "album", "heuristic")])
    scanner.scan(lib)  # the file is unchanged, so it is not re-read
    assert _pending(index) == [(str(path), "album", "heuristic")]
    write_track_fields(path, {"album": "Fixed"})
    _bump(path)
    scanner.scan(lib)
    assert index.tag_sources(tid)["album"] == "heuristic"
    assert _pending(index) == []


def test_a_pending_row_for_an_unchanged_field_is_used_up_and_never_replayed(
    tmp_path: Path, make_audio: MakeAudio, index: LibraryIndex
) -> None:
    lib = tmp_path / "lib"
    path = _file(make_audio, lib / "01.mp3")
    scanner = LibraryScanner(index)
    scanner.scan(lib)
    tid = _tid(index, path)

    index.add_pending_tag_sources([(path, "album", "heuristic")])
    _bump(path)  # re-read, but the write never happened
    scanner.scan(lib)
    assert index.tag_sources(tid)["album"] == "import"
    assert _pending(index) == []

    # A later outside edit is not mislabelled by the row that went unused.
    write_track_fields(path, {"album": "Picard"})
    _bump(path)
    scanner.scan(lib)
    assert index.tag_sources(tid)["album"] == "import"


def test_a_pending_kamp_write_wins_over_user(
    tmp_path: Path, make_audio: MakeAudio, index: LibraryIndex
) -> None:
    lib = tmp_path / "lib"
    path = _file(make_audio, lib / "01.mp3")
    scanner = LibraryScanner(index)
    scanner.scan(lib)
    tid = _tid(index, path)
    index._record_tag_sources({tid: {"album": "user"}})
    index._conn.commit()

    index.add_pending_tag_sources([(path, "album", "heuristic")])
    write_track_fields(path, {"album": "Repaired"})
    _bump(path)
    scanner.scan(lib)
    assert index.tag_sources(tid)["album"] == "heuristic"


def test_a_stale_pending_row_is_ignored_and_dropped(
    tmp_path: Path, make_audio: MakeAudio, index: LibraryIndex
) -> None:
    lib = tmp_path / "lib"
    path = _file(make_audio, lib / "01.mp3")
    scanner = LibraryScanner(index)
    scanner.scan(lib)
    tid = _tid(index, path)

    index.add_pending_tag_sources([(path, "album", "heuristic")])
    index._conn.execute(
        "UPDATE pending_tag_sources SET created_at = ?",
        (time.time() - PENDING_TAG_SOURCE_TTL - 1,),
    )
    index._conn.commit()
    write_track_fields(path, {"album": "Later"})
    _bump(path)
    scanner.scan(lib)
    assert index.tag_sources(tid)["album"] == "import"
    assert _pending(index) == []


def test_sweep_drops_only_rows_past_the_ttl(index: LibraryIndex) -> None:
    index.add_pending_tag_sources(
        [("/lib/old.mp3", "album", "mb"), ("/lib/new.mp3", "album", "mb")]
    )
    index._conn.execute(
        "UPDATE pending_tag_sources SET created_at = ? WHERE uri = '/lib/old.mp3'",
        (time.time() - PENDING_TAG_SOURCE_TTL - 1,),
    )
    index._conn.commit()
    assert index.sweep_stale_pending_tag_sources() == 1
    assert _pending(index) == [("/lib/new.mp3", "album", "mb")]


def test_a_pending_row_meets_a_decomposed_file_name(
    tmp_path: Path, make_audio: MakeAudio, index: LibraryIndex
) -> None:
    # The writer renders names NFC; HFS+ (and old APFS files) hand the
    # scanner the decomposed spelling of the same name.
    lib = tmp_path / "lib"
    nfc = lib / unicodedata.normalize("NFC", "Café.mp3")
    nfd = lib / unicodedata.normalize("NFD", "Café.mp3")
    index.add_pending_tag_sources([(nfc, "title", "mb")])
    _file(make_audio, nfd)
    LibraryScanner(index).scan(lib)
    track = index.all_tracks()[0]
    assert index.tag_sources(track.id)["title"] == "mb"
    assert _pending(index) == []


def test_a_download_merged_into_its_stream_keeps_the_users_title(
    tmp_path: Path, make_audio: MakeAudio, index: LibraryIndex
) -> None:
    # The stream row is the incumbent and survives the merge; its display
    # title is the user's. The second scan re-reads the file, whose title
    # differs from the stream's column: an outside value, so user is kept.
    index.upsert_many(
        [
            Track(
                file_path=Path("bandcamp://123/1"),
                title="Canon",
                artist="B",
                album_artist="B",
                album="A",
                release_date="",
                track_number=1,
                disc_number=1,
                ext="mp3",
                embedded_art=False,
                mb_release_id="",
                mb_recording_id="",
                source="bandcamp",
            )
        ]
    )
    stream_id = index.all_tracks()[0].id
    index.update_track_display_title(stream_id, "Mine")
    index._record_tag_sources({stream_id: {"title": "user"}})
    index._conn.commit()

    lib = tmp_path / "lib"
    path = _file(make_audio, lib / "01.mp3", title="Other")
    scanner = LibraryScanner(index)
    scanner.scan(lib)
    assert [t.id for t in index.all_tracks()] == [stream_id]  # merged
    assert index.tag_sources(stream_id)["title"] == "user"

    _bump(path)
    scanner.scan(lib)
    assert index.get_track_by_id(stream_id).title == "Mine"  # type: ignore[union-attr]
    assert index.tag_sources(stream_id)["title"] == "user"


def test_an_overlapping_upsert_waits_and_keeps_the_pending_mb_rows(
    tmp_path: Path,
    make_audio: MakeAudio,
    index: LibraryIndex,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A guard, green on main (KAMP-873): the ticket suspected a second scan
    # could take a new track's pending rows between the first scan's take and
    # its upsert. _upsert_many holds BEGIN IMMEDIATE across both, so the peer
    # waits. Pausing A inside its take proves it: B must not finish meanwhile,
    # and A's take must still find the rows. (The real loss was the view
    # rebuild race, tests/test_library_view_rebuild.py.)
    db = tmp_path / "library.db"
    # A blank album (the KAMP-789 lesson): with a named album, step 1's album
    # INSERT starts the write transaction before the id_map read, which hides
    # a missing BEGIN IMMEDIATE.
    path = _file(make_audio, tmp_path / "lib" / "x.mp3", album="", album_artist="")
    index.add_pending_tag_sources([(path, "title", "mb"), (path, "track_number", "mb")])
    track = read_indexable_track(path)
    assert track is not None and track.album == ""

    real_take = LibraryIndex._take_pending_tag_sources
    paused, release = threading.Event(), threading.Event()
    a_ident: list[int] = []

    def take(self: LibraryIndex, uris: Any) -> Any:
        if threading.get_ident() in a_ident and not paused.is_set():
            paused.set()
            release.wait(5)
        return real_take(self, uris)

    monkeypatch.setattr(LibraryIndex, "_take_pending_tag_sources", take)
    errors: list[BaseException] = []
    # Opened up front: an open rebuilds the view under the write lock, so an
    # open inside the threads would make B wait on the open, not the upsert.
    # Each thread then gets its own connection lazily, with no rebuild.
    peers = [LibraryIndex(db), LibraryIndex(db)]

    def upsert(peer: LibraryIndex, record: bool) -> None:
        if record:
            a_ident.append(threading.get_ident())
        try:
            peer.upsert_many([track])
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    a = threading.Thread(target=upsert, args=(peers[0], True))
    a.start()
    try:
        assert paused.wait(5), "A never reached its take"
        b = threading.Thread(target=upsert, args=(peers[1], False))
        b.start()
        b.join(0.3)
        assert b.is_alive(), "B's upsert ran inside A's transaction"
    finally:
        release.set()
        a.join(60)
    b.join(60)
    for peer in peers:
        peer.close()

    assert errors == []
    tracks = index.all_tracks()
    assert len(tracks) == 1
    sources = index.tag_sources(tracks[0].id)
    assert (sources["title"], sources["track_number"]) == ("mb", "mb")
    assert _pending(index) == []
