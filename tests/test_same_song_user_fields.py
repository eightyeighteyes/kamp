"""KAMP-868: a same-song re-import keeps a track's user-edited fields.

When a dropped file renders to an existing library file's path and is the
same song, the mover replaces it (KAMP-837). The protected fields the track
records as ``user`` (artist, genre, label, release date, recording MBID)
are written into the incoming file before the move, read back, and recorded
``user`` only when they read back equal. Release-level values also go to
the drop's other files of the same incoming release (the sibling set).

Not protected, on purpose: the release MBID (the import wins), title,
album, album artist, numbers (a rename moves the file, KAMP-869) and art.
Bandcamp drops and Bandcamp-owned tracks behave exactly as before.

Every test runs the real pipeline (``pipeline_impl.run``) against a real
``LibraryIndex`` and ``LibraryScanner``; edits go through the real edit
endpoints (TestClient), so they are recorded as a user's edit is. Each
ends ingest, scan, edit, re-drop, scan, ``os.utime``, scan (the KAMP-759
lesson). Network: files carry a release MBID (MusicBrainz is skipped) or
the lookup is stubbed (``tests/mb_stubs.py``; ``tag_release`` on the
Bandcamp path); ``tagger._mb_call`` raises (``offline``).
"""

from __future__ import annotations

import logging
import os
import threading
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from kamp_core.deferred_ops import execute_op
from kamp_core.library import (
    DownloadOverrides,
    LibraryIndex,
    LibraryScanner,
    read_indexable_track,
    write_album_tags_to_file,
    write_fields_to_file,
    write_meta_tags_to_file,
    write_title_to_file,
    write_track_mbid_to_file,
)
from kamp_core.playback import PlaybackState
from kamp_core.server import create_app
from kamp_core.tag_provenance import genre_key
from kamp_core.tag_writer import write_track_fields
from kamp_daemon import mover, replacement
from kamp_daemon.config import Config
from kamp_daemon.ext.builtin.musicbrainz import KampMusicBrainzTagger
from tests.mb_stubs import stub_resolve
from kamp_daemon.pipeline_impl import run
from tests.test_pipeline_local_repair import (  # noqa: F401 (fixtures)
    _damaged_album,
    _release,
    config,
    offline,
)

FORMATS = ("mp3", "flac", "m4a", "ogg")
TITLES = ("Alpha", "Bravo", "Charlie", "Delta")


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "lib.db"
    LibraryIndex(path).close()
    return path


@pytest.fixture
def index(db: Path) -> Iterator[LibraryIndex]:
    idx = LibraryIndex(db)
    yield idx
    idx.close()


@pytest.fixture
def queue() -> MagicMock:
    q = MagicMock()
    q.current.return_value = None
    q.peek_next.return_value = None
    q.is_finished = False  # a bare MagicMock attribute is truthy
    q.queue_tracks.return_value = ([], -1)
    return q


@pytest.fixture
def client(index: LibraryIndex, queue: MagicMock, config: Config) -> TestClient:
    engine = MagicMock()
    engine.state = PlaybackState()
    app = create_app(
        index=index,
        engine=engine,
        queue=queue,
        library_path=config.paths.library,
        config_values={"library.path_template": config.library.path_template},
    )
    return TestClient(app, raise_server_exceptions=False)


# ---------------------------------------------------------------- helpers


def _tag(
    path: Path,
    n: int,
    *,
    title: str = "",
    album: str = "Album",
    artist: str = "Band",
    genres: Sequence[str] = ("Import",),
    label: str = "Import Label",
    date: str = "2001",
    release: str = "rel-1",
    rec: str | None = "",
) -> Path:
    """Tag *path* (a real container) as track *n* of one album."""
    write_title_to_file(path, title or TITLES[n - 1])
    write_album_tags_to_file(path, album, "Band", artist=artist)
    write_meta_tags_to_file(
        path, genres=list(genres), label=label, release_date=date, mb_release_id=release
    )
    write_track_fields(path, {"track_number": n})
    if rec is not None:
        write_track_mbid_to_file(path, mb_recording_id=rec or f"rec-{n}")
    return path


def _drop(
    config: Config,
    make_audio: Callable[[Path], Path],
    fmt: str = "mp3",
    *,
    n: int = 2,
    name: str = "Drop",
    **kw: Any,
) -> Path:
    """A watch item holding tracks 1..*n* of "Album" in *fmt*."""
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / name
    for i in range(1, n + 1):
        _tag(make_audio(item / f"{i:02d} - {TITLES[i - 1]}.{fmt}"), i, **kw)
    return item


def _scan(config: Config, db: Path) -> None:
    assert config.paths.library is not None
    idx = LibraryIndex(db)
    try:
        LibraryScanner(idx).scan(config.paths.library)
    finally:
        idx.close()


def _scan_twice(config: Config, db: Path) -> None:
    """Scan, bump every library file's mtime, scan again (KAMP-759)."""
    _scan(config, db)
    assert config.paths.library is not None
    for p in config.paths.library.rglob("*"):
        if p.is_file():
            st = p.stat()
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    _scan(config, db)


def _tracks(db: Path) -> dict[str, dict[str, Any]]:
    """{title: the track's row and its tag sources}."""
    idx = LibraryIndex(db)
    try:
        out = {}
        for r in idx._conn.execute("SELECT * FROM tracks_with_stats").fetchall():
            out[r["title"]] = {**dict(r), "sources": idx.tag_sources(r["id"])}
        return out
    finally:
        idx.close()


def _id(db: Path, title: str) -> int:
    return int(_tracks(db)[title]["id"])


def _pending(db: Path) -> dict[tuple[str, str], str]:
    """{(file name, field): source} of every pending row."""
    idx = LibraryIndex(db)
    try:
        return {
            (os.path.basename(r["uri"]), r["field"]): r["source"]
            for r in idx._conn.execute("SELECT * FROM pending_tag_sources")
        }
    finally:
        idx.close()


def _edit_artist(client: TestClient, track_id: int, artist: str) -> Any:
    return client.patch(f"/api/v1/tracks/{track_id}/artist", json={"artist": artist})


def _edit_meta(client: TestClient, album: str = "Album", **body: Any) -> None:
    resp = client.patch(
        "/api/v1/albums/meta",
        params={"album_artist": "Band", "album": album},
        json=body,
    )
    assert resp.status_code == 200, resp.text


def _edit_recording(client: TestClient, track_id: int, mbid: str) -> None:
    resp = client.patch(
        f"/api/v1/tracks/{track_id}/meta", json={"mb_recording_id": mbid}
    )
    assert resp.status_code == 200, resp.text


def _library_files(config: Config) -> list[Path]:
    assert config.paths.library is not None
    return sorted(p for p in config.paths.library.rglob("*") if p.is_file())


def _on_disk(config: Config, title: str) -> Any:
    """The scanner's own read of the library file titled *title*."""
    for p in _library_files(config):
        t = read_indexable_track(p)
        if t is not None and t.title == title:
            return t
    raise AssertionError(f"no library file titled {title!r}")


# ------------------------------------------------- every field, every format


@pytest.mark.parametrize("fmt", FORMATS)
def test_every_protected_field_is_kept_in_the_file_and_the_db(
    fmt: str,
    config: Config,
    db: Path,
    client: TestClient,
    make_audio: Callable[[Path], Path],
) -> None:
    run(_drop(config, make_audio, fmt), config, index_path=db)
    _scan(config, db)
    ids = {t: _id(db, t) for t in ("Alpha", "Bravo")}
    assert _edit_artist(client, ids["Alpha"], "My Name").status_code == 200
    _edit_meta(client, genres=["Rock", "Jazz"], label="My Label", release_date="1999")
    _edit_recording(client, ids["Bravo"], "my-recording")

    run(_drop(config, make_audio, fmt), config, index_path=db)
    # The overlay's rows say user before the scan reads anything.
    pending = _pending(db)
    assert pending[(f"01 - Alpha.{fmt}", "artist")] == "user"
    assert pending[(f"02 - Bravo.{fmt}", "mb_recording_id")] == "user"
    for name in (f"01 - Alpha.{fmt}", f"02 - Bravo.{fmt}"):
        for field in ("genre", "label", "release_date"):
            assert pending[(name, field)] == "user", (name, field)
    _scan_twice(config, db)

    tracks = _tracks(db)
    assert set(tracks) == {"Alpha", "Bravo"}  # replaced in place, no " (2)"
    assert {t: tracks[t]["id"] for t in ids} == ids
    alpha, bravo = tracks["Alpha"], tracks["Bravo"]
    assert (alpha["artist"], alpha["sources"]["artist"]) == ("My Name", "user")
    assert (bravo["artist"], bravo["sources"]["artist"]) == ("Band", "import")
    assert (bravo["mb_recording_id"], bravo["sources"]["mb_recording_id"]) == (
        "my-recording",
        "user",
    )
    for t in (alpha, bravo):
        assert genre_key(t["genre"]) == ("jazz", "rock")
        assert (t["label"], t["release_date"]) == ("My Label", "1999")
        assert {t["sources"][f] for f in ("genre", "label", "release_date")} == {"user"}
    on_disk = _on_disk(config, "Alpha")
    assert on_disk.artist == "My Name"
    assert sorted(on_disk.genres) == ["Jazz", "Rock"]
    assert (on_disk.label, on_disk.release_date) == ("My Label", "1999")
    assert _on_disk(config, "Bravo").mb_recording_id == "my-recording"


DETAILS: dict[str, Any] = {
    "track_total": 9,
    "disc_total": 2,
    "compilation": 1,
    "original_date": "1969-09",
    "mb_release_group_id": "11111111-1111-4111-8111-111111111111",
    "mb_artist_ids": "22222222-2222-4222-8222-222222222222",
    "composer": "One; Two",
    "sort_artist": "Mine",
    "sort_album_artist": "Mine",
    "sort_album": "Mine",
    "sort_title": "Mine",
    "isrc": "",
    "catalog_number": "MY 1",
}


def _user_edit(index: LibraryIndex, config: Config, db: Path, title: str) -> int:
    """Give *title* every detail field in DETAILS, as the user's edit."""
    path = _on_disk(config, title).file_path
    values = {**DETAILS, "compilation": True, "disc_number": 1}
    write_fields_to_file(path, values)
    track_id = _id(db, title)
    edits = {n: v for n, v in values.items() if n in DETAILS}
    index.apply_tag_edits(
        {track_id: edits}, tag_sources={track_id: {n: "user" for n in DETAILS}}
    )
    return track_id


@pytest.mark.parametrize("fmt", FORMATS)
def test_the_users_detail_fields_are_kept(
    fmt: str,
    config: Config,
    db: Path,
    index: LibraryIndex,
    make_audio: Callable[[Path], Path],
) -> None:
    """KAMP-850, with a cleared ISRC that the re-dropped file carries again."""

    def drop() -> Path:
        item = _drop(config, make_audio, fmt, n=1)
        for path in item.iterdir():
            write_fields_to_file(
                path, {"disc_number": 1, "isrc": "IMPORT", "composer": "Import"}
            )
        return item

    run(drop(), config, index_path=db)
    _scan(config, db)
    track_id = _user_edit(index, config, db, "Alpha")

    run(drop(), config, index_path=db)
    _scan_twice(config, db)

    alpha = _tracks(db)["Alpha"]
    assert alpha["id"] == track_id
    assert {n: alpha[n] for n in DETAILS} == DETAILS
    assert {alpha["sources"][n] for n in DETAILS} == {"user"}


def test_album_wide_details_reach_a_bonus_track_and_totals_do_not(
    config: Config,
    db: Path,
    index: LibraryIndex,
    make_audio: Callable[[Path], Path],
) -> None:
    """A bonus track makes the album longer, so the old total would be wrong."""
    run(_drop(config, make_audio, n=1), config, index_path=db)
    _scan(config, db)
    _user_edit(index, config, db, "Alpha")

    run(_drop(config, make_audio, n=2), config, index_path=db)
    _scan_twice(config, db)

    bonus = _tracks(db)["Bravo"]
    shared = {n for n in DETAILS if bonus["sources"][n] == "user"}
    assert shared == {
        "compilation",
        "original_date",
        "mb_release_group_id",
        "sort_album",
        "sort_album_artist",
        "catalog_number",
    }
    assert {n: bonus[n] for n in shared} == {n: DETAILS[n] for n in shared}
    assert bonus["track_total"] != DETAILS["track_total"]


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("date", ["1999-05-01", "1999-05", ""])
def test_a_full_partial_or_cleared_user_date_round_trips(
    fmt: str,
    date: str,
    config: Config,
    db: Path,
    client: TestClient,
    make_audio: Callable[[Path], Path],
) -> None:
    # Review 3 m9: ID3 TDRC normalises, and "" might not round-trip. A date
    # that didn't would be left to the import (the read-back), never kept
    # `user` on another value; measured here, every format keeps all three.
    run(_drop(config, make_audio, fmt, n=1), config, index_path=db)
    _scan(config, db)
    _edit_meta(client, release_date=date)
    run(_drop(config, make_audio, fmt, n=1), config, index_path=db)
    _scan_twice(config, db)
    alpha = _tracks(db)["Alpha"]
    assert _on_disk(config, "Alpha").release_date == date
    assert (alpha["release_date"], alpha["sources"]["release_date"]) == (date, "user")


def test_a_cleared_label_is_kept_cleared(
    config: Config,
    db: Path,
    client: TestClient,
    make_audio: Callable[[Path], Path],
) -> None:
    run(_drop(config, make_audio, n=1), config, index_path=db)
    _scan(config, db)
    _edit_meta(client, label="")
    run(_drop(config, make_audio, n=1), config, index_path=db)
    _scan_twice(config, db)
    alpha = _tracks(db)["Alpha"]
    assert (alpha["label"], alpha["sources"]["label"]) == ("", "user")
    assert _on_disk(config, "Alpha").label == ""


# ------------------------------------------------------- the same-song rule


def test_an_edited_artist_without_recording_ids_is_replaced_in_place(
    config: Config,
    db: Path,
    client: TestClient,
    make_audio: Callable[[Path], Path],
) -> None:
    # Review 3 M3: without recording MBIDs _same_song compared the library
    # file's (edited) artist and called the re-drop a different song.
    run(_drop(config, make_audio, rec=None), config, index_path=db)
    _scan(config, db)
    tid = _id(db, "Alpha")
    assert _edit_artist(client, tid, "My Name").status_code == 200
    run(_drop(config, make_audio, rec=None), config, index_path=db)
    _scan_twice(config, db)
    assert len(_library_files(config)) == 2
    alpha = _tracks(db)["Alpha"]
    assert (alpha["id"], alpha["artist"], alpha["sources"]["artist"]) == (
        tid,
        "My Name",
        "user",
    )


def test_an_edited_recording_id_is_replaced_in_place(
    config: Config,
    db: Path,
    client: TestClient,
    make_audio: Callable[[Path], Path],
) -> None:
    run(_drop(config, make_audio), config, index_path=db)
    _scan(config, db)
    tid = _id(db, "Alpha")
    _edit_recording(client, tid, "my-recording")
    run(_drop(config, make_audio), config, index_path=db)
    _scan_twice(config, db)
    assert len(_library_files(config)) == 2
    alpha = _tracks(db)["Alpha"]
    assert (alpha["id"], alpha["mb_recording_id"]) == (tid, "my-recording")
    assert alpha["sources"]["mb_recording_id"] == "user"


def test_a_different_song_at_the_path_is_still_kept_apart(
    config: Config,
    db: Path,
    client: TestClient,
    make_audio: Callable[[Path], Path],
) -> None:
    # The relaxed rule never relaxes the title: a library file whose title
    # tag differs from the drop's (same file name) stays, and the drop takes
    # a suffix, even with the artist recorded as user.
    run(_drop(config, make_audio, n=1, rec=None), config, index_path=db)
    _scan(config, db)
    assert _edit_artist(client, _id(db, "Alpha"), "My Name").status_code == 200
    (lib_file,) = _library_files(config)
    write_title_to_file(lib_file, "Not Alpha")
    run(_drop(config, make_audio, n=1, rec=None), config, index_path=db)
    assert len(_library_files(config)) == 2


# ---------------------------------------------- MusicBrainz and the release


def _mb_album(config: Config) -> Path:
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Real Album"
    _damaged_album(item, mbid="", n=2)
    return item


def test_unedited_fields_take_the_import_and_the_release_id_lands(
    config: Config, db: Path, client: TestClient
) -> None:
    release = _release(2, artist="The Band", album="Real Album")
    with stub_resolve(release=release):
        run(_mb_album(config), config, index_path=db)
    _scan(config, db)
    assert _edit_artist(client, _id(db, "Alpha"), "My Name").status_code == 200
    # The user's release id X; the re-drop's own lookup picks Y (rel-mb).
    resp = client.patch(
        "/api/v1/albums/meta",
        params={"album_artist": "The Band", "album": "Real Album"},
        json={"mb_release_id": "rel-X", "label": "My Label"},
    )
    assert resp.status_code == 200, resp.text
    with stub_resolve(release=release):
        run(_mb_album(config), config, index_path=db)
    _scan_twice(config, db)
    tracks = _tracks(db)
    assert set(tracks) == {"Alpha", "Bravo"}
    alpha, bravo = tracks["Alpha"], tracks["Bravo"]
    assert (alpha["artist"], alpha["sources"]["artist"]) == ("My Name", "user")
    for t in (alpha, bravo):
        # The import wins on the release id (the user's decision) ...
        assert (t["mb_release_id"], t["sources"]["mb_release_id"]) == ("rel-mb", "mb")
        # ... and the user's label stays.
        assert (t["label"], t["sources"]["label"]) == ("My Label", "user")
        # KAMP-862: the files already carried the recording titles, so the
        # read-back notes no title change.
        assert t["sources"]["title"] == "import"


# --------------------------------------------------------- the sibling set


def test_a_bonus_track_of_the_same_release_gets_the_release_level_edits(
    config: Config,
    db: Path,
    client: TestClient,
    make_audio: Callable[[Path], Path],
) -> None:
    run(_drop(config, make_audio), config, index_path=db)
    _scan(config, db)
    _edit_meta(client, genres=["Rock", "Jazz"], label="My Label", release_date="1999")
    item = _drop(config, make_audio, n=3)  # track 3 is new: the bonus
    # A file of another release in the same drop gets nothing of it.
    _tag(
        make_audio(item / "01 - Delta.mp3"),
        1,
        title="Delta",
        album="Other",
        release="rel-2",
    )
    run(item, config, index_path=db)
    _scan_twice(config, db)
    tracks = _tracks(db)
    for title in ("Alpha", "Bravo", "Charlie"):
        t = tracks[title]
        assert (t["label"], t["release_date"]) == ("My Label", "1999"), title
        assert genre_key(t["genre"]) == ("jazz", "rock"), title
        assert {t["sources"][f] for f in ("genre", "label", "release_date")} == {
            "user"
        }, title
    delta = tracks["Delta"]
    assert (delta["label"], delta["release_date"]) == ("Import Label", "2001")
    assert "user" not in delta["sources"].values()


def test_replaced_tracks_that_disagree_give_no_sibling_set(
    config: Config,
    db: Path,
    client: TestClient,
    make_audio: Callable[[Path], Path],
) -> None:
    run(_drop(config, make_audio), config, index_path=db)
    _scan(config, db)
    _edit_meta(client, label="My Label")
    # Bravo's label differs: no per-track label endpoint exists, so it is
    # seeded the way an edit leaves it (file, DB value, user record).
    idx = LibraryIndex(db)
    try:
        bravo = idx.get_track_by_id(_id(db, "Bravo"))
        assert bravo is not None
        write_meta_tags_to_file(bravo.file_path, label="Other Label")
        idx._conn.execute(
            "UPDATE tracks SET label = 'Other Label' WHERE id = ?", (bravo.id,)
        )
        idx._conn.commit()
    finally:
        idx.close()
    run(_drop(config, make_audio, n=3), config, index_path=db)
    _scan_twice(config, db)
    tracks = _tracks(db)
    assert tracks["Alpha"]["label"] == "My Label"
    assert tracks["Bravo"]["label"] == "Other Label"
    charlie = tracks["Charlie"]
    assert (charlie["label"], charlie["sources"]["label"]) == (
        "Import Label",
        "import",
    )


# ----------------------------------------------------- failures fail to today


def test_a_writer_failure_leaves_that_field_to_the_import(
    config: Config,
    db: Path,
    client: TestClient,
    make_audio: Callable[[Path], Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    run(_drop(config, make_audio, n=1), config, index_path=db)
    _scan(config, db)
    assert _edit_artist(client, _id(db, "Alpha"), "My Name").status_code == 200
    _edit_meta(client, label="My Label")

    def broken(path: Path, value: str) -> None:
        raise OSError("disk says no")

    with (
        patch.dict(replacement._WRITERS, {"label": broken}),
        caplog.at_level(logging.WARNING, logger="kamp_daemon.replacement"),
    ):
        run(_drop(config, make_audio, n=1), config, index_path=db)
    assert _pending(db)[("01 - Alpha.mp3", "label")] == "import"
    _scan_twice(config, db)
    alpha = _tracks(db)["Alpha"]
    # Never `user` on a value that isn't on disk.
    assert (alpha["label"], alpha["sources"]["label"]) == ("Import Label", "import")
    assert (alpha["artist"], alpha["sources"]["artist"]) == ("My Name", "user")
    assert any(
        "label" in r.getMessage() and "01 - Alpha.mp3" in r.getMessage()
        for r in caplog.records
    )


def test_a_read_back_mismatch_leaves_that_field_to_the_import(
    config: Config,
    db: Path,
    client: TestClient,
    make_audio: Callable[[Path], Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    run(_drop(config, make_audio, n=1), config, index_path=db)
    _scan(config, db)
    _edit_meta(client, genres=["Rock", "Jazz"], label="My Label")

    def first_genre_only(path: Path, value: str) -> None:
        write_meta_tags_to_file(path, genres=[value.split(";")[0].strip()])

    with (
        patch.dict(replacement._WRITERS, {"genre": first_genre_only}),
        caplog.at_level(logging.WARNING, logger="kamp_daemon.replacement"),
    ):
        run(_drop(config, make_audio, n=1), config, index_path=db)
    assert _pending(db)[("01 - Alpha.mp3", "genre")] != "user"
    _scan_twice(config, db)
    alpha = _tracks(db)["Alpha"]
    assert alpha["sources"]["genre"] != "user"
    assert genre_key(alpha["genre"]) == genre_key(
        "; ".join(_on_disk(config, "Alpha").genres)
    )
    assert (alpha["label"], alpha["sources"]["label"]) == ("My Label", "user")
    assert any("genre" in r.getMessage() for r in caplog.records)


# ------------------------------------------------- identity and the spelling


def test_the_track_keeps_its_id_stats_and_playlists(
    config: Config,
    db: Path,
    client: TestClient,
    make_audio: Callable[[Path], Path],
) -> None:
    run(_drop(config, make_audio, n=1), config, index_path=db)
    _scan(config, db)
    idx = LibraryIndex(db)
    try:
        alpha = idx.get_track_by_id(_id(db, "Alpha"))
        assert alpha is not None
        idx.record_played(alpha.file_path)
        pid = idx.create_playlist("Mine")["id"]
        idx.add_track_to_playlist(pid, str(alpha.file_path))
    finally:
        idx.close()
    assert _edit_artist(client, alpha.id, "My Name").status_code == 200
    run(_drop(config, make_audio, n=1), config, index_path=db)
    _scan_twice(config, db)
    after = _tracks(db)["Alpha"]
    assert (after["id"], after["play_count"]) == (alpha.id, 1)
    idx = LibraryIndex(db)
    try:
        assert [t.id for t in idx.tracks_for_playlist(pid)] == [alpha.id]
    finally:
        idx.close()


def test_a_replacement_lands_on_the_stored_nfd_spelling(
    config: Config,
    db: Path,
    client: TestClient,
    make_audio: Callable[[Path], Path],
) -> None:
    nfc = unicodedata.normalize("NFC", "Café")
    nfd = unicodedata.normalize("NFD", "Café")
    run(_drop(config, make_audio, n=1, album=nfc), config, index_path=db)
    assert config.paths.library is not None
    folder = config.paths.library / "Band" / nfc
    # Store the folder decomposed, as HFS+ and some APFS tools leave it,
    # before the first scan records that spelling.
    os.rename(folder, folder.with_name(nfd + ".tmp"))
    os.rename(folder.with_name(nfd + ".tmp"), folder.with_name(nfd))
    if nfd not in os.listdir(folder.parent) or not folder.exists():
        pytest.skip("this filesystem can't hold an NFD name reachable by NFC")
    _scan(config, db)
    tid = _id(db, "Alpha")
    assert _edit_artist(client, tid, "My Name").status_code == 200
    run(_drop(config, make_audio, n=1, album=nfc), config, index_path=db)
    _scan_twice(config, db)
    alpha = _tracks(db)["Alpha"]
    assert (alpha["id"], alpha["artist"]) == (tid, "My Name")
    assert os.listdir(folder.parent) == [nfd]


# ------------------------------------------------------- Bandcamp is exempt


def test_a_bandcamp_download_over_a_plain_rip_behaves_as_before(
    config: Config,
    db: Path,
    client: TestClient,
    make_audio: Callable[[Path], Path],
) -> None:
    # Guard (a): a KAMP-523 provenance drop gets no overlay.
    run(_drop(config, make_audio, n=1, rec=None), config, index_path=db)
    _scan(config, db)
    _edit_meta(client, label="My Label")
    idx = LibraryIndex(db)
    # The ledger's names differ from the album's, so nothing links the rip
    # to the purchase by name: the rip is not Bandcamp-owned, and guard (b)
    # can't mask guard (a).
    idx.upsert_collection_item("S1", mode="local", band_name="BC", item_title="BC")
    item = _drop(config, make_audio, n=1, rec=None, label="Download Label")
    idx.add_pending_ingest(str(item), "S1", "T1")
    assert not idx.track_is_bandcamp_owned(_id(db, "Alpha"))
    idx.close()
    with (
        patch.object(KampMusicBrainzTagger, "tag_release", return_value=[]),
        patch.object(
            LibraryIndex,
            "download_overrides_for_sale_item",
            return_value=DownloadOverrides(
                album_artist="Band", album="Album", titles={}
            ),
        ),
    ):
        run(item, config, index_path=db)
    _scan_twice(config, db)
    assert len(_library_files(config)) == 1
    assert _tracks(db)["Alpha"]["label"] == "Download Label"


def test_a_plain_rip_over_a_name_linked_download_behaves_as_before(
    config: Config,
    db: Path,
    client: TestClient,
    make_audio: Callable[[Path], Path],
) -> None:
    # Guard (b): a pre-KAMP-523 download is linked by the album's
    # sale_item_id only; that track is Bandcamp-owned, so no overlay.
    run(_drop(config, make_audio, n=1, rec=None), config, index_path=db)
    _scan(config, db)
    _edit_meta(client, label="My Label")
    idx = LibraryIndex(db)
    try:
        idx.upsert_collection_item("S9", mode="local", band_name="Band")
        idx._conn.execute("UPDATE albums SET sale_item_id = 'S9'")
        idx._conn.commit()
        assert idx.track_is_bandcamp_owned(_id(db, "Alpha"))
    finally:
        idx.close()
    run(
        _drop(config, make_audio, n=1, rec=None, label="Rip Label"),
        config,
        index_path=db,
    )
    _scan_twice(config, db)
    assert len(_library_files(config)) == 1
    assert _tracks(db)["Alpha"]["label"] == "Rip Label"


# ------------------------------------------------ concurrency and the window


def test_a_double_drop_keeps_the_protected_values(
    config: Config,
    db: Path,
    client: TestClient,
    make_audio: Callable[[Path], Path],
) -> None:
    run(_drop(config, make_audio), config, index_path=db)
    _scan(config, db)
    assert _edit_artist(client, _id(db, "Alpha"), "My Name").status_code == 200
    _edit_meta(client, label="My Label")
    items = [_drop(config, make_audio, name=f"Copy {i}") for i in (1, 2)]
    errors: list[BaseException] = []

    def go(item: Path) -> None:
        try:
            run(item, config, index_path=db)
        except BaseException as exc:  # surfaced below, not lost in the thread
            errors.append(exc)

    threads = [threading.Thread(target=go, args=(item,)) for item in items]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors
    _scan_twice(config, db)
    tracks = _tracks(db)
    assert set(tracks) == {"Alpha", "Bravo"}
    assert (tracks["Alpha"]["artist"], tracks["Alpha"]["sources"]["artist"]) == (
        "My Name",
        "user",
    )
    assert {tracks[t]["label"] for t in tracks} == {"My Label"}


def test_an_edit_during_the_move_is_lost_but_protection_is_not(
    config: Config,
    db: Path,
    client: TestClient,
    make_audio: Callable[[Path], Path],
) -> None:
    # The documented limit: the overlay reads the DB at planning; an edit
    # between that and the move is replaced by the pre-edit value, which
    # stays `user` (a post-move re-write was rejected, review 3 M5).
    run(_drop(config, make_audio, n=1), config, index_path=db)
    _scan(config, db)
    tid = _id(db, "Alpha")
    assert _edit_artist(client, tid, "My Name").status_code == 200
    real_move = mover.shutil.move

    def edit_then_move(src: str, dest: Path) -> object:
        assert _edit_artist(client, tid, "Newer Name").status_code == 200
        return real_move(src, dest)

    with patch.object(mover.shutil, "move", edit_then_move):
        run(_drop(config, make_audio, n=1), config, index_path=db)
    _scan_twice(config, db)
    alpha = _tracks(db)["Alpha"]
    assert (alpha["artist"], alpha["sources"]["artist"]) == ("My Name", "user")


def test_a_deferred_artist_op_drained_after_a_replacement_lands_on_the_new_file(
    config: Config,
    db: Path,
    client: TestClient,
    queue: MagicMock,
    index: LibraryIndex,
    make_audio: Callable[[Path], Path],
) -> None:
    run(_drop(config, make_audio, n=1), config, index_path=db)
    _scan(config, db)
    tid = _id(db, "Alpha")
    queue.current.return_value = index.get_track_by_id(tid)  # playing: deferred
    assert _edit_artist(client, tid, "Deferred Name").status_code == 202
    queue.current.return_value = None
    run(_drop(config, make_audio, n=1), config, index_path=db)
    (op,) = index.pending_deferred_ops_for_track(tid)
    execute_op(op, index, None, lambda *_: None, lambda: None)
    _scan_twice(config, db)
    assert _on_disk(config, "Alpha").artist == "Deferred Name"
    alpha = _tracks(db)["Alpha"]
    assert (alpha["artist"], alpha["sources"]["artist"]) == ("Deferred Name", "user")


def test_without_an_index_nothing_changes(
    config: Config, make_audio: Callable[[Path], Path]
) -> None:
    run(_drop(config, make_audio, n=1), config)
    (lib_file,) = _library_files(config)
    write_meta_tags_to_file(lib_file, label="Hand Edit")
    run(_drop(config, make_audio, n=1), config)
    (lib_file,) = _library_files(config)
    assert _on_disk(config, "Alpha").label == "Import Label"
