"""Every tag edit path records ``user`` for the values it changed (KAMP-840).

Real ``LibraryIndex`` and the real endpoints through TestClient. "Changed" is
decided against the track the endpoint read before writing (amendment 6),
so a save that changes nothing records nothing.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from kamp_core.deferred_ops import execute_op
from kamp_core.library import LibraryIndex, LibraryScanner, Track
from kamp_core.playback import PlaybackState
from kamp_core.server import create_app
from tests.test_tag_edit import _make_mp3, _sample_track

_TEMPLATE = "{album_artist}/{year} - {album}/{track:02d} - {title}.{ext}"


@pytest.fixture
def queue() -> MagicMock:
    q = MagicMock()
    q.current.return_value = None
    q.peek_next.return_value = None
    q.is_finished = False  # a bare MagicMock attribute is truthy
    q.queue_tracks.return_value = ([], -1)
    return q


@pytest.fixture
def engine() -> MagicMock:
    e = MagicMock()
    e.state = PlaybackState()
    return e


@pytest.fixture
def index(tmp_path: Path) -> Iterator[LibraryIndex]:
    idx = LibraryIndex(tmp_path / "db.sqlite")
    yield idx
    idx.close()


def _client(
    index: LibraryIndex,
    engine: MagicMock,
    queue: MagicMock,
    lib: Path,
    template: str = _TEMPLATE,
) -> TestClient:
    app = create_app(
        index=index,
        engine=engine,
        queue=queue,
        library_path=lib,
        config_values={"library.path_template": template},
    )
    return TestClient(app, raise_server_exceptions=False)


def _local(index: LibraryIndex, lib: Path, n: int = 1, **kw: Any) -> list[Track]:
    """*n* tracks of one album on disk, at the paths the template renders."""
    out = []
    for i in range(1, n + 1):
        title = kw.get("title", f"Song {i}")
        path = lib / "Artist" / "2024 - Album" / f"{i:02d} - {title}.mp3"
        path.parent.mkdir(parents=True, exist_ok=True)
        _make_mp3(
            path,
            album_artist="Artist",
            album="Album",
            release_date="2024",
            track=str(i),
            title=title,
        )
        fields = {"title": title, "track_number": i, **kw}
        index.upsert_track(_sample_track(path, **fields))
        track = index.get_track_by_path(path)
        assert track is not None
        out.append(track)
    return out


def _stream(index: LibraryIndex, n: int = 2) -> list[Track]:
    index.upsert_many(
        [
            _sample_track(
                Path(f"bandcamp://55/{i}"),
                title=f"Stream {i}",
                track_number=i,
                album="Streamed",
                album_artist="Band",
                source="bandcamp",
            )
            for i in range(1, n + 1)
        ]
    )
    return index.tracks_for_album("Band", "Streamed")


def _users(index: LibraryIndex, track_id: int) -> set[str]:
    return {f for f, s in index.tag_sources(track_id).items() if s == "user"}


# ------------------------------------------------------------ track title


def test_a_title_rename_records_user(
    tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
) -> None:
    (track,) = _local(index, tmp_path)
    client = _client(index, engine, queue, tmp_path)
    resp = client.patch(f"/api/v1/tracks/{track.id}/tags", json={"title": "New"})
    assert resp.status_code == 200
    assert _users(index, track.id) == {"title"}


def test_a_title_edit_that_keeps_the_path_records_user(
    tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
) -> None:
    (track,) = _local(index, tmp_path, title="Same")
    # A template without {title}: the path does not move.
    path = tmp_path / "Artist" / "Album" / "01.mp3"
    path.parent.mkdir(parents=True)
    os.replace(track.file_path, path)
    index.move_track(track.file_path, path, "Same", 1.0)
    client = _client(
        index, engine, queue, tmp_path, "{album_artist}/{album}/{track:02d}.{ext}"
    )
    resp = client.patch(f"/api/v1/tracks/{track.id}/tags", json={"title": "Other"})
    assert resp.status_code == 200
    assert _users(index, track.id) == {"title"}


def test_a_title_edit_of_a_missing_file_records_user(
    tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
) -> None:
    (track,) = _local(index, tmp_path)
    track.file_path.unlink()
    client = _client(index, engine, queue, tmp_path)
    resp = client.patch(f"/api/v1/tracks/{track.id}/tags", json={"title": "New"})
    assert resp.status_code == 200
    assert _users(index, track.id) == {"title"}


def test_saving_an_unchanged_title_records_nothing(
    tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
) -> None:
    (track,) = _local(index, tmp_path)
    client = _client(index, engine, queue, tmp_path)
    resp = client.patch(f"/api/v1/tracks/{track.id}/tags", json={"title": "Song 1"})
    assert resp.status_code == 200
    assert _users(index, track.id) == set()


def test_a_deferred_title_edit_records_user_when_it_drains(
    tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
) -> None:
    (track,) = _local(index, tmp_path)
    queue.current.return_value = track  # playing: the edit is deferred
    client = _client(index, engine, queue, tmp_path)
    resp = client.patch(f"/api/v1/tracks/{track.id}/tags", json={"title": "Later"})
    assert resp.status_code == 202
    assert _users(index, track.id) == set()  # nothing changed yet
    (op,) = index.pending_deferred_ops_for_track(track.id)
    execute_op(op, index, None, lambda *_: None, lambda: None)
    assert _users(index, track.id) == {"title"}


# ------------------------------------------------------------ track artist


def test_an_artist_edit_records_user(
    tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
) -> None:
    (track,) = _local(index, tmp_path)
    client = _client(index, engine, queue, tmp_path)
    resp = client.patch(f"/api/v1/tracks/{track.id}/artist", json={"artist": "Guest"})
    assert resp.status_code == 200
    assert _users(index, track.id) == {"artist"}


def test_a_deferred_artist_edit_records_user_at_once(
    tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
) -> None:
    # The DB (and so the record) updates when the op is queued; only the file
    # write waits.
    (track,) = _local(index, tmp_path)
    queue.current.return_value = track
    client = _client(index, engine, queue, tmp_path)
    resp = client.patch(f"/api/v1/tracks/{track.id}/artist", json={"artist": "Guest"})
    assert resp.status_code == 202
    assert _users(index, track.id) == {"artist"}


# ------------------------------------------------------------ track meta


def test_a_recording_mbid_edit_records_user(
    tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
) -> None:
    (track,) = _local(index, tmp_path)
    client = _client(index, engine, queue, tmp_path)
    resp = client.patch(
        f"/api/v1/tracks/{track.id}/meta", json={"mb_recording_id": "rec-2"}
    )
    assert resp.status_code == 200
    assert _users(index, track.id) == {"mb_recording_id"}


# ------------------------------------------------------------ album tags


def _album_patch(client: TestClient, body: dict[str, Any]) -> Any:
    return client.patch(
        "/api/v1/albums/tags",
        params={"album_artist": "Artist", "album": "Album"},
        json=body,
    )


def test_an_album_retitle_records_user_on_every_track(
    tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
) -> None:
    tracks = _local(index, tmp_path, n=2)
    client = _client(index, engine, queue, tmp_path)
    resp = _album_patch(client, {"album": "Renamed"})
    assert resp.status_code == 200
    assert [_users(index, t.id) for t in tracks] == [{"album"}, {"album"}]


def test_an_album_artist_edit_records_artist_only_where_it_was_rewritten(
    tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
) -> None:
    one, two = _local(index, tmp_path, n=2)
    index.update_track_artist(two.id, "Guest")  # not the album artist
    client = _client(index, engine, queue, tmp_path)
    resp = _album_patch(client, {"album_artist": "New Artist"})
    assert resp.status_code == 200
    assert _users(index, one.id) == {"album_artist", "artist"}
    assert _users(index, two.id) == {"album_artist"}


def test_an_in_place_album_edit_records_user(
    tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
) -> None:
    # A template whose directory doesn't name the album: tags change in place.
    tracks = _local(index, tmp_path, n=2)
    client = _client(
        index,
        engine,
        queue,
        tmp_path,
        "{album_artist}/{year} - Album/{track:02d} - {title}.{ext}",
    )
    resp = _album_patch(client, {"album": "Renamed"})
    assert resp.status_code == 200
    assert [_users(index, t.id) for t in tracks] == [{"album"}, {"album"}]


def test_an_album_edit_with_a_playing_track_records_user_on_all(
    tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
) -> None:
    # Per-file moves; the locked track's DB row is updated up front, so it is
    # recorded with the others, and its drain changes (and records) nothing new.
    one, two = _local(index, tmp_path, n=2)
    queue.current.return_value = one
    client = _client(index, engine, queue, tmp_path)
    resp = _album_patch(client, {"album": "Renamed"})
    assert resp.status_code == 200
    assert _users(index, one.id) == {"album"}
    assert _users(index, two.id) == {"album"}
    (op,) = index.pending_deferred_ops_for_track(one.id)
    execute_op(op, index, None, lambda *_: None, lambda: None)
    assert _users(index, one.id) == {"album"}


def test_a_skipped_conflict_records_nothing_for_the_skipped_track(
    tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
) -> None:
    one, two = _local(index, tmp_path, n=2)
    target = tmp_path / "Artist" / "2024 - Renamed"
    target.mkdir(parents=True)
    (target / two.file_path.name).write_bytes(b"taken")
    client = _client(index, engine, queue, tmp_path)
    resp = _album_patch(client, {"album": "Renamed", "skip_conflicts": True})
    assert resp.status_code == 200
    assert _users(index, one.id) == {"album"}
    assert _users(index, two.id) == set()


# ------------------------------------------------------------ album meta


def _meta_patch(client: TestClient, body: dict[str, Any]) -> Any:
    return client.patch(
        "/api/v1/albums/meta",
        params={"album_artist": "Artist", "album": "Album"},
        json=body,
    )


def test_album_meta_records_user_for_each_changed_field(
    tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
) -> None:
    (track,) = _local(index, tmp_path)
    client = _client(index, engine, queue, tmp_path)
    resp = _meta_patch(
        client,
        {
            "genres": ["Rock"],
            "label": "Label",
            "release_date": "2024-05-01",
            "mb_release_id": "rel-1",  # unchanged
        },
    )
    assert resp.status_code == 200
    assert _users(index, track.id) == {"genre", "label", "release_date"}


def test_an_mb_dialog_shaped_save_with_nothing_new_records_nothing(
    tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
) -> None:
    # The MusicBrainz dialog always sends mb_release_id, changed or not.
    (track,) = _local(index, tmp_path, label="L")
    client = _client(index, engine, queue, tmp_path)
    resp = _meta_patch(client, {"mb_release_id": "rel-1", "label": "L"})
    assert resp.status_code == 200
    assert _users(index, track.id) == set()


def test_an_unchanged_genre_list_records_nothing(
    tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
) -> None:
    (track,) = _local(index, tmp_path, genre="Rock")
    client = _client(index, engine, queue, tmp_path)
    resp = _meta_patch(client, {"genres": ["rock"]})
    assert resp.status_code == 200
    assert _users(index, track.id) == set()


# ------------------------------------------------------------ display edits


def test_a_track_display_title_records_user_and_clearing_it_records_import(
    index: LibraryIndex, engine: MagicMock, queue: MagicMock, tmp_path: Path
) -> None:
    track = _stream(index)[0]
    client = _client(index, engine, queue, tmp_path)
    url = f"/api/v1/tracks/{track.id}/display"
    assert client.patch(url, json={"display_title": "Mine"}).status_code == 200
    assert _users(index, track.id) == {"title"}
    assert client.patch(url, json={"display_artist": "Them"}).status_code == 200
    assert _users(index, track.id) == {"title", "artist"}
    assert client.patch(url, json={"display_title": None}).status_code == 200
    assert index.tag_sources(track.id)["title"] == "import"
    assert _users(index, track.id) == {"artist"}


def test_clearing_a_display_override_that_was_never_set_records_nothing(
    index: LibraryIndex, engine: MagicMock, queue: MagicMock, tmp_path: Path
) -> None:
    track = _stream(index)[0]
    index._record_tag_sources({track.id: {"title": "user"}})
    index._conn.commit()
    client = _client(index, engine, queue, tmp_path)
    resp = client.patch(
        f"/api/v1/tracks/{track.id}/display", json={"display_title": ""}
    )
    assert resp.status_code == 200
    assert _users(index, track.id) == {"title"}


def test_an_album_display_edit_records_per_field(
    index: LibraryIndex, engine: MagicMock, queue: MagicMock, tmp_path: Path
) -> None:
    tracks = _stream(index)
    client = _client(index, engine, queue, tmp_path)
    body = {
        "album_artist": "Band",
        "album": "Streamed",
        "display_album": "My Name",
        "display_album_artist": None,
    }
    assert client.patch("/api/v1/albums/display", json=body).status_code == 200
    assert [_users(index, t.id) for t in tracks] == [{"album"}, {"album"}]
    # The endpoint always sends both fields: the unchanged one records nothing.
    body["display_album_artist"] = "Them"
    assert client.patch("/api/v1/albums/display", json=body).status_code == 200
    assert [_users(index, t.id) for t in tracks] == [
        {"album", "album_artist"},
        {"album", "album_artist"},
    ]


# ------------------------------------------------------------ other writers


def test_the_scanner_reconciling_a_moved_file_records_import_not_user(
    tmp_path: Path, index: LibraryIndex
) -> None:
    # The scanner's own move_track call (a file moved outside Kamp, matched by
    # its recording MBID) is an outside change, never a user edit.
    lib = tmp_path / "lib"
    old = lib / "a" / "01.mp3"
    old.parent.mkdir(parents=True)
    _make_mp3(old, title="Before", album="Album", album_artist="Artist", track="1")
    _add_recording_id(old, "rec-moved")
    scanner = LibraryScanner(index)
    scanner.scan(lib)
    tid = index.get_track_by_path(old).id  # type: ignore[union-attr]
    index._record_tag_sources({tid: {"title": "mb"}})
    index._conn.commit()

    new = lib / "b" / "01.mp3"
    new.parent.mkdir(parents=True)
    os.replace(old, new)
    from kamp_core.library import write_title_to_file

    write_title_to_file(new, "After")
    scanner.scan(lib)
    assert index.get_track_by_path(new).id == tid  # type: ignore[union-attr]
    assert index.tag_sources(tid)["title"] == "import"


def _add_recording_id(path: Path, mbid: str) -> None:
    import mutagen.id3 as id3

    tags = id3.ID3(str(path))
    # The legacy frame older Kamp builds wrote; the scanner still reads it
    # (KAMP-860 made the UFID canonical).
    tags["TXXX:MusicBrainz Track Id"] = id3.TXXX(
        encoding=3, desc="MusicBrainz Track Id", text=mbid
    )
    tags.save(str(path))


def test_the_bandcamp_date_backfill_records_import(index: LibraryIndex) -> None:
    tracks = _stream(index)
    index._record_tag_sources({t.id: {"release_date": "user"} for t in tracks})
    index._conn.commit()
    index.patch_release_date_for_remote_album("55", "2024-03-01")
    # The value is now Bandcamp's, so the record must stop claiming the user's.
    assert {index.tag_sources(t.id)["release_date"] for t in tracks} == {"import"}


def test_the_bandcamp_date_backfill_leaves_an_equal_date_alone(
    index: LibraryIndex,
) -> None:
    tracks = _stream(index)
    index._record_tag_sources({t.id: {"release_date": "user"} for t in tracks})
    index._conn.commit()
    index.patch_release_date_for_remote_album("55", "2024")  # what they hold
    assert {index.tag_sources(t.id)["release_date"] for t in tracks} == {"user"}


def test_json_of_a_deferred_payload_is_unchanged(
    tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
) -> None:
    # Older builds drain this queue too: the payload carries no provenance.
    (track,) = _local(index, tmp_path)
    queue.current.return_value = track
    client = _client(index, engine, queue, tmp_path)
    client.patch(f"/api/v1/tracks/{track.id}/tags", json={"title": "Later"})
    (op,) = index.pending_deferred_ops_for_track(track.id)
    assert set(json.loads(op.payload_json)) == {
        "old_path",
        "new_path",
        "title",
        "is_case_only",
    }
