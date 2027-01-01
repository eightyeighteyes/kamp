"""A deferred tag op keeps every pending edit, and only pending ones (KAMP-848).

deferred_ops holds one row per track, so a new edit merges into it, a direct
write takes its fields back out, and a drain can be retried after any step.
Real ``LibraryIndex`` and real files.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import mutagen.id3 as id3
import pytest
from fastapi.testclient import TestClient

from kamp_core import curation_review as cr
from kamp_core.deferred_ops import (
    drain_for_track,
    merge_payloads,
    op_type_for,
    without_written,
)
from kamp_core.library import LibraryIndex, Track, read_indexable_track
from tests.test_curation_review_apply import Album, accept, album, held, release
from tests.test_server_recheck import APPLY, BX, PREVIEW, _no_match, offline, setup
from tests.test_tag_provenance_edits import _client, _local, engine, index, queue

__all__ = ["album", "engine", "index", "offline", "queue", "setup"]  # fixtures

RENAME = {
    "old_path": "/m/01 - Old.mp3",
    "new_path": "/m/01 - New.mp3",
    "title": "New",
    "is_case_only": False,
}
ALBUM = {
    "old_path": "/m/A/01 - Old.mp3",
    "new_path": "/m/B/01 - Old.mp3",
    "new_album": "B",
    "new_album_artist": "Band",
    "new_artist": None,
    "is_case_only": False,
}


def _drain(index: LibraryIndex, track_id: int) -> None:
    drain_for_track(track_id, index, None, MagicMock(), MagicMock())


def _payload(index: LibraryIndex, track_id: int) -> dict[str, Any] | None:
    return index.deferred_payload(track_id)


def _track(index: LibraryIndex, track_id: int) -> Track:
    track = index.get_track_by_id(track_id)
    assert track is not None
    return track


def _file(path: Path) -> Track:
    track = read_indexable_track(path)
    assert track is not None
    return track


# ------------------------------------------------------------ merging payloads


class TestMergePayloads:
    def test_numbers_keep_a_pending_rename_and_its_destination(self) -> None:
        merged = merge_payloads(RENAME, {"fields": {"track_number": 7}})
        assert merged == {**RENAME, "fields": {"track_number": 7}}
        assert op_type_for(merged) == "track_retag"

    def test_fields_are_a_union_and_the_newest_value_wins(self) -> None:
        first = merge_payloads({}, {"fields": {"track_number": 7, "label": "Old"}})
        merged = merge_payloads(first, {"fields": {"label": "New", "disc_number": 2}})
        assert merged["fields"] == {"track_number": 7, "label": "New", "disc_number": 2}
        assert op_type_for(merged) == "track_fields_retag"

    def test_a_title_edit_keeps_a_pending_album_edit(self) -> None:
        merged = merge_payloads(ALBUM, {**RENAME, "new_path": "/m/B/01 - New.mp3"})
        assert (merged["new_album"], merged["title"]) == ("B", "New")
        assert merged["new_path"] == "/m/B/01 - New.mp3"
        assert op_type_for(merged) == "album_retag"

    def test_a_rename_supersedes_an_in_place_write_of_the_same_tag(self) -> None:
        prior = {"fields": {"title": "Older", "album": "Older", "label": "L"}}
        merged = merge_payloads(merge_payloads(prior, RENAME), ALBUM)
        assert merged["fields"] == {"label": "L"}

    def test_an_album_rename_that_carries_the_artist_drops_an_older_one(self) -> None:
        merged = merge_payloads({"artist": "Old"}, {**ALBUM, "new_artist": "Band"})
        assert "artist" not in merged

    def test_an_artist_edit_after_an_album_rename_wins(self) -> None:
        merged = merge_payloads({**ALBUM, "new_artist": "Band"}, {"artist": "Guest"})
        assert merged["artist"] == "Guest"

    def test_payloads_older_builds_drain_are_unchanged(self) -> None:
        assert merge_payloads({}, RENAME) == RENAME
        assert merge_payloads({}, ALBUM) == ALBUM
        assert op_type_for(RENAME) == "track_retag"
        assert op_type_for(ALBUM) == "album_retag"
        assert op_type_for({"artist": "A"}) == "track_artist_retag"


class TestWithoutWritten:
    def test_a_written_field_leaves_and_the_rest_stay(self) -> None:
        payload = {"fields": {"label": "L", "track_number": 3}, "artist": "A"}
        left = without_written(payload, ["label", "artist"], Path("/m/x.mp3"))
        assert left == {"fields": {"track_number": 3}}

    def test_nothing_left_is_none(self) -> None:
        payload = {"fields": {"genres": ["Jazz"]}}
        assert without_written(payload, ["genre"], Path("/m/x.mp3")) is None

    def test_a_title_written_directly_leaves_the_album_edit_in_place(self) -> None:
        now = Path("/m/B/01 - New.mp3")
        left = without_written({**ALBUM, "title": "Stale"}, ["title"], now)
        assert left == {**ALBUM, "old_path": str(now), "new_path": str(now)}

    def test_an_album_written_directly_leaves_the_title_edit_in_its_folder(
        self,
    ) -> None:
        now = Path("/m/B/01 - Old.mp3")
        left = without_written(
            {**ALBUM, **RENAME, "new_artist": "Band"},
            ["album", "album_artist", "artist"],
            now,
        )
        assert left == {
            **RENAME,
            "old_path": str(now),
            "new_path": str(now.parent / "01 - New.mp3"),
        }

    def test_an_unrelated_write_changes_nothing(self) -> None:
        old = Path(RENAME["old_path"])  # type: ignore[arg-type]
        assert without_written(RENAME, ["label"], old) == {
            **RENAME,
            "old_path": str(old),
        }


# ------------------------------------------------------------ draining


class TestDrainRetry:
    """The file is found through the DB, so any step can be repeated (M3)."""

    def _rename(self, index: LibraryIndex, lib: Path) -> tuple[Track, Path]:
        (track,) = _local(index, lib)
        new = track.file_path.with_name("01 - New.mp3")
        index.merge_deferred_op(
            track.id,
            {
                "old_path": str(track.file_path),
                "new_path": str(new),
                "title": "New",
                "is_case_only": False,
            },
        )
        index.merge_deferred_op(track.id, {"fields": {"track_number": 9}})
        return track, new

    def test_a_pending_rename_and_numbers_both_land(
        self, tmp_path: Path, index: LibraryIndex
    ) -> None:
        track, new = self._rename(index, tmp_path)
        _drain(index, track.id)
        assert not track.file_path.exists()
        assert (_file(new).title, _file(new).track_number) == ("New", 9)
        assert _payload(index, track.id) is None

    def test_a_crash_between_the_move_and_the_db_update(
        self, tmp_path: Path, index: LibraryIndex
    ) -> None:
        track, new = self._rename(index, tmp_path)
        with patch.object(LibraryIndex, "move_track", side_effect=OSError("crash")):
            _drain(index, track.id)
        assert new.exists() and _track(index, track.id).file_path == track.file_path

        _drain(index, track.id)

        assert _track(index, track.id).file_path == new
        assert _file(new).track_number == 9
        assert _payload(index, track.id) is None

    def test_a_crash_after_the_move_was_recorded(
        self, tmp_path: Path, index: LibraryIndex
    ) -> None:
        track, new = self._rename(index, tmp_path)
        with patch.object(
            LibraryIndex, "complete_deferred_op", side_effect=OSError("crash")
        ):
            _drain(index, track.id)
        assert _track(index, track.id).file_path == new
        # Something else renumbered the file before the retry.
        _make_number(new, 1)

        _drain(index, track.id)

        assert _file(new).track_number == 9
        assert _payload(index, track.id) is None

    def test_another_track_at_the_destination_is_not_taken_for_this_one(
        self, tmp_path: Path, index: LibraryIndex
    ) -> None:
        one, two = _local(index, tmp_path, 2)
        index.merge_deferred_op(
            one.id,
            {
                "old_path": str(one.file_path),
                "new_path": str(two.file_path),
                "title": "Mine",
                "is_case_only": False,
            },
        )
        os.unlink(one.file_path)

        _drain(index, one.id)

        assert _file(two.file_path).title == "Song 2"
        assert _payload(index, one.id) is not None  # failed, kept for its retry

    def test_a_field_write_follows_a_rename_that_landed_while_pending(
        self, tmp_path: Path, index: LibraryIndex
    ) -> None:
        (track,) = _local(index, tmp_path)
        index.merge_deferred_op(track.id, {"fields": {"track_number": 4}})
        new = track.file_path.with_name("elsewhere.mp3")
        os.rename(track.file_path, new)
        index.move_track(track.file_path, new, track.title, 1.0)

        _drain(index, track.id)

        assert _file(new).track_number == 4

    def test_a_removed_track_completes_its_op(
        self, tmp_path: Path, index: LibraryIndex
    ) -> None:
        (track,) = _local(index, tmp_path)
        index.merge_deferred_op(track.id, {"fields": {"track_number": 4}})
        index.remove_track(track.file_path)
        _drain(index, track.id)
        assert index.all_pending_deferred_ops() == []

    def test_an_artist_edit_over_an_album_rename_stays_in_the_db(
        self, tmp_path: Path, index: LibraryIndex
    ) -> None:
        (track,) = _local(index, tmp_path)
        path = str(track.file_path)
        index.merge_deferred_op(
            track.id,
            {
                **ALBUM,
                "old_path": path,
                "new_path": path,
                "new_artist": "Band",
            },
        )
        index.merge_deferred_op(track.id, {"artist": "Guest"})
        _drain(index, track.id)
        assert _file(track.file_path).artist == "Guest"
        assert _track(index, track.id).artist == "Guest"


def _make_number(path: Path, number: int) -> None:
    tags = id3.ID3(str(path))
    tags["TRCK"] = id3.TRCK(encoding=3, text=str(number))
    tags.save(str(path))


# ------------------------------------------------------------ enqueue sites


class TestEnqueueMerges:
    def test_a_locked_title_edit_keeps_pending_numbers(
        self, tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
    ) -> None:
        (track,) = _local(index, tmp_path)
        queue.current.return_value = track
        client = _client(index, engine, queue, tmp_path)
        index.merge_deferred_op(track.id, {"fields": {"disc_number": 2}})

        resp = client.patch(f"/api/v1/tracks/{track.id}/tags", json={"title": "New"})

        assert resp.status_code == 202
        payload = _payload(index, track.id)
        assert payload is not None
        assert (payload["title"], payload["fields"]) == ("New", {"disc_number": 2})

    def test_a_locked_album_edit_keeps_a_pending_title_in_the_destination(
        self, tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
    ) -> None:
        (track,) = _local(index, tmp_path)
        queue.current.return_value = track
        client = _client(index, engine, queue, tmp_path)
        client.patch(f"/api/v1/tracks/{track.id}/tags", json={"title": "New"})

        resp = client.patch(
            "/api/v1/albums/tags",
            params={"album_artist": "Artist", "album": "Album"},
            json={"album": "Renamed"},
        )
        assert resp.status_code == 200 and len(resp.json()["deferred"]) == 1

        queue.current.return_value = None
        _drain(index, track.id)
        final = tmp_path / "Artist" / "2024 - Renamed" / "01 - New.mp3"
        assert _track(index, track.id).file_path == final
        assert (_file(final).title, _file(final).album) == ("New", "Renamed")
        assert _track(index, track.id).title == "New"

    def test_an_in_place_album_edit_keeps_the_path_the_file_has(
        self, tmp_path: Path, index: LibraryIndex, engine: MagicMock, queue: MagicMock
    ) -> None:
        """A renumbered file's name has drifted from the template; a DB row at
        the rendered path would be dropped by the next scan, with its stats."""
        (track,) = _local(index, tmp_path, track_number=5)
        client = _client(
            index,
            engine,
            queue,
            tmp_path,
            "Artist/2024 - Album/{track:02d} - {title}.{ext}",
        )
        resp = client.patch(
            "/api/v1/albums/tags",
            params={"album_artist": "Artist", "album": "Album"},
            json={"album": "Renamed"},
        )
        assert resp.status_code == 200
        assert _track(index, track.id).file_path == track.file_path
        assert track.file_path.exists()


# ------------------------------------------------------------ direct writes


Call = Callable[[TestClient, Track], Any]
ALBUM_KEY = {"album_artist": "Artist", "album": "Album"}


def _patch_meta(**body: Any) -> Call:
    return lambda c, t: c.patch("/api/v1/albums/meta", params=ALBUM_KEY, json=body)


@pytest.mark.parametrize(
    "stale,call,name,expected",
    [
        (
            {"fields": {"label": "Stale"}},
            _patch_meta(label="Direct"),
            "label",
            "Direct",
        ),
        (
            {"fields": {"release_date": "1990"}},
            _patch_meta(release_date="2001"),
            "release_date",
            "2001",
        ),
        (
            {"fields": {"mb_recording_id": "stale"}},
            lambda c, t: c.patch(
                f"/api/v1/tracks/{t.id}/meta", json={"mb_recording_id": "direct"}
            ),
            "mb_recording_id",
            "direct",
        ),
        (
            {"artist": "Stale"},
            lambda c, t: c.patch(
                f"/api/v1/tracks/{t.id}/artist", json={"artist": "Direct"}
            ),
            "artist",
            "Direct",
        ),
        (
            {"fields": {"genres": ["Jazz", "Dub"]}},
            lambda c, t: c.delete("/api/v1/genres", params={"name": "Jazz"}),
            "genres",
            ["Dub"],
        ),
        (
            {"fields": {"genres": ["Jazz", "Dub"]}},
            lambda c, t: c.post(
                "/api/v1/genres/rename", json={"old": "Jazz", "new": "Bop"}
            ),
            "genres",
            ["Dub", "Bop"],
        ),
        (
            {"fields": {"genres": ["Jazz", "Dub"]}},
            lambda c, t: c.post(
                "/api/v1/genres/merge", json={"source": "Jazz", "target": "Dub"}
            ),
            "genres",
            ["Dub"],
        ),
        (
            {"fields": {"title": "Stale"}},
            lambda c, t: c.patch(
                f"/api/v1/tracks/{t.id}/tags", json={"title": "Direct"}
            ),
            "title",
            "Direct",
        ),
        (
            {"fields": {"album": "Stale"}, "artist": "Stale"},
            lambda c, t: c.patch(
                "/api/v1/albums/tags",
                params=ALBUM_KEY,
                json={"album": "Direct", "album_artist": "Direct"},
            ),
            "album",
            "Direct",
        ),
    ],
    ids=[
        "label",
        "date",
        "mbid",
        "artist",
        "genre-delete",
        "genre-rename",
        "genre-merge",
        "title",
        "album",
    ],
)
def test_a_direct_edit_is_not_undone_by_an_older_pending_one(
    tmp_path: Path,
    index: LibraryIndex,
    engine: MagicMock,
    queue: MagicMock,
    stale: dict[str, Any],
    call: Call,
    name: str,
    expected: Any,
) -> None:
    """B2. ``track_number`` is pending too and must still land."""
    (track,) = _local(index, tmp_path, genres=["Jazz", "Dub"])
    pending = {**stale, "fields": {**stale.get("fields", {}), "track_number": 8}}
    index.merge_deferred_op(track.id, pending)

    resp = call(_client(index, engine, queue, tmp_path), track)
    assert resp.status_code == 200, resp.text
    _drain(index, track.id)

    on_disk = _file(_track(index, track.id).file_path)
    assert getattr(on_disk, name) == expected
    assert on_disk.track_number == 8


def test_an_enrich_keeps_its_genres_over_a_pending_edit(
    tmp_path: Path, index: LibraryIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    import kamp_daemon.genre_sources as gs

    (track,) = _local(index, tmp_path, genres=["Jazz"])
    index.merge_deferred_op(track.id, {"fields": {"genres": ["Jazz"]}})
    monkeypatch.setattr(gs, "enabled_sources", lambda cfg: [])

    gs.enrich_album_genres(index, [track.id], MagicMock(), extra_genres=["Dub"])
    _drain(index, track.id)

    assert set(_file(track.file_path).genres) == {"Jazz", "Dub"}


def test_an_accept_and_its_undo_take_their_fields_out_of_a_pending_op(
    album: Album,
) -> None:
    index, _root, paths, ids = album
    rid = held(album)
    index.merge_deferred_op(ids[0], {"fields": {"label": "Stale", "disc_number": 2}})
    out = accept(index, rid, release())
    assert not isinstance(out, cr.ProposalCheck)
    assert _payload(index, ids[0]) == {"fields": {"disc_number": 2}}

    index.merge_deferred_op(ids[0], {"fields": {"label": "Stale"}})
    undone = index.undo_review(rid)
    assert not isinstance(undone, cr.ProposalCheck)
    assert _payload(index, ids[0]) == {"fields": {"disc_number": 2}}
    _drain(index, ids[0])
    assert _file(paths[0]).label != "Stale"


def test_an_edit_deferred_during_a_recheck_apply_loses_what_it_wrote(
    setup: Any,
) -> None:
    client, app, db, files, _, _, runner, _ = setup
    row = db.get_track_by_path(files[2])
    with _no_match():
        token = client.post(PREVIEW, params=BX).json()["token"]

        def during(op: str, unit: Any, **kw: Any) -> Any:
            db.merge_deferred_op(
                row.id, {"fields": {"release_date": "1900", "label": "Mine"}}
            )
            return runner(op, unit, **kw)

        app.state.recheck_runner = during
        assert client.post(APPLY, json={**BX, "token": token}).status_code == 200
    assert _payload(db, row.id) == {"fields": {"label": "Mine"}}


# ------------------------------------------------------------ one writer


@pytest.mark.parametrize(
    "call,fields",
    [
        (
            lambda c, t: c.patch(f"/api/v1/tracks/{t.id}/tags", json={"title": "N"}),
            {"title": "N"},
        ),
        (
            lambda c, t: c.patch(f"/api/v1/tracks/{t.id}/artist", json={"artist": "N"}),
            {"artist": "N"},
        ),
        (
            lambda c, t: c.patch(
                f"/api/v1/tracks/{t.id}/meta", json={"mb_recording_id": "N"}
            ),
            {"mb_recording_id": "N"},
        ),
        (_patch_meta(label="N"), {"label": "N"}),
        (
            lambda c, t: c.patch(
                "/api/v1/albums/tags", params=ALBUM_KEY, json={"album": "N"}
            ),
            {"album": "N", "album_artist": "Artist"},
        ),
        (
            lambda c, t: c.delete("/api/v1/genres", params={"name": "Jazz"}),
            {"genres": []},
        ),
    ],
    ids=["title", "artist", "mbid", "meta", "album", "genre"],
)
def test_every_edit_endpoint_writes_through_the_field_writer(
    tmp_path: Path,
    index: LibraryIndex,
    engine: MagicMock,
    queue: MagicMock,
    call: Call,
    fields: dict[str, Any],
) -> None:
    (track,) = _local(index, tmp_path, genres=["Jazz"])
    with patch("kamp_core.library.write_fields_to_file") as writer:
        resp = call(_client(index, engine, queue, tmp_path), track)
    assert resp.status_code == 200
    (written,) = [c.args[1] for c in writer.call_args_list]
    assert {k: v for k, v in written.items() if v is not None} | fields == {
        k: v for k, v in written.items() if v is not None
    }


def test_a_stored_payload_is_plain_json(tmp_path: Path, index: LibraryIndex) -> None:
    (track,) = _local(index, tmp_path)
    index.merge_deferred_op(track.id, {"fields": {"genres": ["Jazz"]}})
    (op,) = index.pending_deferred_ops_for_track(track.id)
    assert op.op_type == "track_fields_retag"
    assert json.loads(op.payload_json) == {"fields": {"genres": ["Jazz"]}}
