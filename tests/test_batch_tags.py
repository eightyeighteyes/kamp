"""POST /api/v1/tracks/batch-tags: many tracks, one result each (KAMP-848).

Real files in every format (``make_audio``), the real scanner, a real
``LibraryIndex`` and the real endpoint through TestClient.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import mutagen.id3 as id3
import pytest
from fastapi.testclient import TestClient

from kamp_core.deferred_ops import drain_for_track
from kamp_core.library import (
    LibraryIndex,
    LibraryScanner,
    Track,
    read_indexable_track,
    write_fields_to_file,
)
from kamp_core.playback import PlaybackQueue
from kamp_core.tag_reader import read_track_tags
from kamp_core.tag_writer import write_track_fields
from tests.test_tag_provenance_edits import _client, _stream, engine, index, queue

__all__ = ["engine", "index", "queue"]  # fixtures

MakeAudio = Callable[[Path], Path]
URL = "/api/v1/tracks/batch-tags"
KEY = {"album_artist": "Artist", "album": "Album"}
SUFFIXES = (".mp3", ".flac", ".m4a", ".ogg")


class Library:
    """One scanned album on disk, with a client over it."""

    def __init__(
        self, root: Path, index: LibraryIndex, client: TestClient, queue: MagicMock
    ) -> None:
        self.root = root
        self.index = index
        self.client = client
        self.queue = queue
        self.app: Any = client.app

    def scan(self) -> None:
        LibraryScanner(self.index).scan(self.root)

    def rescan(self) -> None:
        """A scan that re-reads every file (KAMP-759: one scan hides a loss)."""
        for i, path in enumerate(self.files()):
            os.utime(path, (1_000_000 + i, 1_000_000 + i))
        self.scan()

    def files(self) -> list[Path]:
        return sorted(p for p in self.root.rglob("*") if p.suffix in SUFFIXES)

    def tracks(self, **key: str) -> list[dict[str, Any]]:
        params = {**KEY, **key, "versions": "true"}
        out: list[dict[str, Any]] = self.client.get(
            "/api/v1/tracks", params=params
        ).json()
        return out

    def edit(self, track: dict[str, Any], **fields: Any) -> dict[str, Any]:
        return {
            "track_id": track["id"],
            "file_version": track["file_version"],
            "fields": fields,
        }

    def post(self, *edits: dict[str, Any]) -> dict[str, Any]:
        resp = self.client.post(URL, json={"tracks": list(edits)})
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        assert [r["track_id"] for r in body["results"]] == [
            e["track_id"] for e in edits
        ]
        return body

    def one(self, track: dict[str, Any], **fields: Any) -> dict[str, Any]:
        (result,) = self.post(self.edit(track, **fields))["results"]
        out: dict[str, Any] = result
        return out

    def track(self, track_id: int) -> Track:
        track = self.index.get_track_by_id(track_id)
        assert track is not None
        return track

    def disk(self, track_id: int) -> Track:
        track = read_indexable_track(self.track(track_id).file_path)
        assert track is not None
        return track

    def users(self, track_id: int) -> set[str]:
        sources = self.index.tag_sources(track_id)
        return {f for f, s in sources.items() if s == "user"}

    def play(self, track_id: int | None) -> None:
        self.queue.current.return_value = (
            None if track_id is None else self.track(track_id)
        )

    def drain(self, track_id: int) -> None:
        self.play(None)
        drain_for_track(track_id, self.index, None, MagicMock(), MagicMock())


def _add(
    make_audio: MakeAudio,
    root: Path,
    number: int,
    suffix: str = ".mp3",
    **fields: Any,
) -> Path:
    title = fields.get("title", f"Song {number}")
    album = fields.get("album", "Album")
    folder = root / "Artist" / f"2024 - {album}"
    path = make_audio(folder / f"{number:02d} - {title}{suffix}")
    write_fields_to_file(
        path,
        {
            "title": title,
            "artist": "Artist",
            "album": album,
            "album_artist": "Artist",
            "release_date": "2024",
            "label": "Label",
            "genres": ["Jazz"],
            "track_number": number,
            "disc_number": 1,
            **fields,
        },
    )
    return path


@pytest.fixture
def lib(
    tmp_path: Path,
    make_audio: MakeAudio,
    index: LibraryIndex,
    engine: MagicMock,
    queue: MagicMock,
) -> Iterator[Library]:
    """Four tracks of one album, one per format."""
    root = tmp_path / "music"
    for number, suffix in enumerate(SUFFIXES, start=1):
        _add(make_audio, root, number, suffix)
    library = Library(root, index, _client(index, engine, queue, root), queue)
    library.scan()
    yield library


# ------------------------------------------------------------ file_version


class TestFileVersion:
    def test_it_is_only_computed_when_asked_for(self, lib: Library) -> None:
        plain = lib.client.get("/api/v1/tracks", params=KEY).json()
        assert [t["file_version"] for t in plain] == [None] * 4
        for t in lib.tracks():
            st = lib.track(t["id"]).file_path.stat()
            assert t["file_version"] == f"{st.st_mtime_ns}-{st.st_size}"

    def test_a_missing_file_and_a_stream_have_none(self, lib: Library) -> None:
        first = lib.tracks()[0]
        lib.track(first["id"]).file_path.unlink()
        assert lib.tracks()[0]["file_version"] is None
        _stream(lib.index)
        streams = lib.tracks(album_artist="Band", album="Streamed")
        assert [t["file_version"] for t in streams] == [None, None]

    def test_one_track_by_id_has_it_too(self, lib: Library) -> None:
        tid = lib.tracks()[0]["id"]
        (one,) = lib.tracks(track_id=str(tid))
        assert one["file_version"]


class TestTotalsOnTheVersionsRead:
    """The advanced grid checks a number against the file's total (KAMP-849)."""

    def test_every_format_reports_its_totals(self, lib: Library) -> None:
        for track in lib.tracks():
            path = lib.track(track["id"]).file_path
            write_track_fields(path, {"track_total": 12, "disc_total": 2})
        read = [(t["track_total"], t["disc_total"]) for t in lib.tracks()]
        assert read == [(12, 2)] * 4

    def test_a_file_without_totals_reports_none(self, lib: Library) -> None:
        read = [(t["track_total"], t["disc_total"]) for t in lib.tracks()]
        assert read == [(None, None)] * 4

    def test_they_cost_a_file_read_so_only_when_asked_for(self, lib: Library) -> None:
        path = lib.track(lib.tracks()[0]["id"]).file_path
        write_track_fields(path, {"track_total": 12, "disc_total": 2})
        plain = lib.client.get("/api/v1/tracks", params=KEY).json()
        assert [t["track_total"] for t in plain] == [None] * 4
        assert [t["disc_total"] for t in plain] == [None] * 4

    def test_a_missing_file_and_a_stream_have_none(self, lib: Library) -> None:
        path = lib.track(lib.tracks()[0]["id"]).file_path
        write_track_fields(path, {"track_total": 12})
        path.unlink()
        assert lib.tracks()[0]["track_total"] is None
        _stream(lib.index)
        streams = lib.tracks(album_artist="Band", album="Streamed")
        assert [t["track_total"] for t in streams] == [None, None]

    def test_a_batch_result_carries_them(self, lib: Library) -> None:
        path = lib.track(lib.tracks()[0]["id"]).file_path
        write_track_fields(path, {"track_total": 12, "disc_total": 2})
        result = lib.one(lib.tracks()[0], track_number=7)
        assert (result["track"]["track_total"], result["track"]["disc_total"]) == (
            12,
            2,
        )


class TestPendingTitleOnTheVersionsRead:
    """A deferred title is in no column yet, so the grid is told (KAMP-849)."""

    def test_it_is_there_until_the_rename_lands(self, lib: Library) -> None:
        first = lib.tracks()[0]
        assert first["pending_title"] is None
        lib.play(first["id"])

        result = lib.one(first, title="Renamed")

        assert result["status"] == "deferred"
        assert result["track"]["title"] == "Song 1"
        assert result["track"]["pending_title"] == "Renamed"
        assert lib.tracks()[0]["pending_title"] == "Renamed"
        plain = lib.client.get("/api/v1/tracks", params=KEY).json()
        assert plain[0]["pending_title"] is None
        lib.drain(first["id"])
        (after,) = lib.tracks(track_id=str(first["id"]))
        assert (after["title"], after["pending_title"]) == ("Renamed", None)

    def test_the_old_title_can_be_put_back(self, lib: Library) -> None:
        first = lib.tracks()[0]
        lib.play(first["id"])
        renamed = lib.one(first, title="Renamed")
        back = lib.one(renamed["track"], title="Song 1")
        assert back["status"] == "deferred"
        lib.drain(first["id"])
        assert lib.disk(first["id"]).title == "Song 1"

    def test_a_deferred_number_is_not_a_pending_title(self, lib: Library) -> None:
        first = lib.tracks()[0]
        lib.play(first["id"])
        result = lib.one(first, track_number=9)
        assert result["status"] == "deferred"
        assert result["track"]["pending_title"] is None


# ------------------------------------------------------------ tag-only fields


class TestTagOnlyFields:
    def test_every_format_gets_its_numbers_and_moves_nowhere(
        self, lib: Library
    ) -> None:
        before = lib.files()
        tracks = lib.tracks()

        body = lib.post(
            *(
                lib.edit(t, track_number=10 + i, disc_number=2)
                for i, t in enumerate(tracks)
            )
        )

        assert (body["total"], body["written"], body["deferred"]) == (4, 4, 0)
        assert body["summary"] == "4 of 4 written"
        assert lib.files() == before
        for i, (t, r) in enumerate(zip(tracks, body["results"])):
            assert r["status"] == "written"
            assert r["written_fields"] == ["track_number", "disc_number"]
            assert (r["reason"], r["field"], r["message"]) == (None, None, None)
            tags = read_track_tags(lib.track(t["id"]).file_path)
            assert (tags.track_number, tags.disc_number) == (10 + i, 2)
            assert r["track"]["track_number"] == 10 + i
            assert lib.users(t["id"]) == {"track_number", "disc_number"}

    def test_every_other_tag_only_field_lands(self, lib: Library) -> None:
        fields = {
            "artist": "Guest",
            "release_date": "2020-05-06",
            "label": "Other",
            "genres": ["Dub", "Techno"],
        }
        for t in lib.tracks():
            result = lib.one(t, **fields)
            assert result["status"] == "written", result
            disk, row = lib.disk(t["id"]), lib.track(t["id"])
            assert {n: getattr(disk, n) for n in fields} == fields
            assert (row.artist, row.release_date, row.label) == (
                "Guest",
                "2020-05-06",
                "Other",
            )
            assert row.genre == "Dub; Techno"
            # The provenance field is called ``genre``, not ``genres`` (M5).
            assert lib.users(t["id"]) == {"artist", "release_date", "label", "genre"}
        album = lib.index.albums()[0]
        assert album.release_date == "2020-05-06"
        assert set(album.genres) == {"Dub", "Techno"}

    def test_an_edit_is_searchable_at_once(self, lib: Library) -> None:
        t = lib.tracks()[0]
        lib.one(t, artist="Zebedee")
        assert [x.id for x in lib.index.search("Zebedee")] == [t["id"]]

    def test_values_can_be_cleared(self, lib: Library) -> None:
        for t in lib.tracks():
            result = lib.one(t, release_date="", label="", genres=[], artist="")
            assert result["status"] == "written", result
            disk = lib.disk(t["id"])
            assert (disk.release_date, disk.label, disk.genres) == ("", "", [])

    def test_a_result_carries_the_version_for_the_next_edit(self, lib: Library) -> None:
        track = lib.tracks()[0]
        first = lib.one(track, track_number=5)
        second = lib.one(first["track"], track_number=6)
        assert second["status"] == "written"
        assert lib.disk(track["id"]).track_number == 6

    def test_a_no_op_writes_nothing_and_records_nothing(self, lib: Library) -> None:
        t = lib.tracks()[0]
        path = lib.track(t["id"]).file_path
        before = (path.read_bytes(), path.stat().st_mtime_ns)

        result = lib.one(t, track_number=1, title="Song 1", album="Album")

        assert result["status"] == "written"
        assert set(result["written_fields"]) == {"track_number", "title", "album"}
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        assert lib.users(t["id"]) == set()

    def test_disc_1_on_a_file_without_a_disc_is_a_real_write(
        self, lib: Library, make_audio: MakeAudio
    ) -> None:
        """The scanner reads a missing disc as 1, so the DB can't tell."""
        path = _add(make_audio, lib.root, 9, disc_number=None)
        lib.scan()
        track = next(t for t in lib.tracks() if t["track_number"] == 9)
        assert read_track_tags(path).disc_number is None

        assert lib.one(track, disc_number=1)["status"] == "written"

        assert read_track_tags(path).disc_number == 1
        assert lib.users(track["id"]) == {"disc_number"}

    def test_totals_survive(self, lib: Library) -> None:
        t = lib.tracks()[0]
        path = lib.track(t["id"]).file_path
        write_track_fields(path, {"track_total": 12})
        assert lib.one(lib.tracks()[0], track_number=7)["status"] == "written"
        assert read_track_tags(path).track_total == 12

    def test_a_changed_number_makes_an_open_review_stale(self, lib: Library) -> None:
        """apply_tag_edits goes through the review stale check (KAMP-841)."""
        from tests.test_curation_review_db import save, status_of

        ids = [t["id"] for t in lib.tracks()]
        rid = save(lib.index, ids)
        assert lib.one(lib.tracks()[0], track_number=9)["status"] == "written"
        assert status_of(lib.index, rid) == "stale"

    def test_magic_playlists_hear_about_it(self, lib: Library) -> None:
        fired: list[set[str]] = []
        lib.index.on_fields_changed = fired.append
        t = lib.tracks()[0]
        lib.one(t, artist="Guest", genres=["Dub"], release_date="1999")
        assert fired == [{"track.artist", "track.genre", "track.year"}]
        fired.clear()
        lib.one(lib.tracks()[0], track_number=8)
        assert fired == []  # no criterion reads a track number

    def test_the_queue_and_the_ui_hear_once_per_batch(
        self, lib: Library, engine: MagicMock
    ) -> None:
        queue = PlaybackQueue()
        ids = [t["id"] for t in lib.tracks()]
        queue.load([lib.track(i) for i in ids], start_index=3)
        client = _client(lib.index, engine, queue, lib.root)  # type: ignore[arg-type]
        suppressed: list[list[Path]] = []
        client.app.state.before_tags_rewrite = suppressed.append  # type: ignore[attr-defined]
        edits = [lib.edit(t, artist="Guest") for t in lib.tracks()[:2]]
        with patch.object(
            LibraryIndex,
            "apply_tag_edits",
            autospec=True,
            side_effect=LibraryIndex.apply_tag_edits,
        ) as applied:
            assert client.post(URL, json={"tracks": edits}).json()["written"] == 2
        assert applied.call_count == 1  # one transaction for the whole batch
        artists = [t.artist for t in queue.queue_tracks()[0]]
        assert artists == ["Guest", "Guest", "Artist", "Artist"]
        assert suppressed == [[lib.track(i).file_path for i in ids[:2]]]


# ------------------------------------------------------------ refusals


class TestRefusedRows:
    """A refused row writes nothing, and the rest of the batch goes on."""

    @pytest.mark.parametrize(
        "fields,reason,field",
        [
            ({"track_number": 0}, "invalid_value", "track_number"),
            ({"track_number": "3"}, "invalid_value", "track_number"),
            ({"release_date": "2023-02-30"}, "invalid_value", "release_date"),
            ({"title": " "}, "invalid_value", "title"),
            ({"label": "New", "track_number": True}, "invalid_value", "track_number"),
            ({"label": "New", "bpm": 120}, "unknown_field", "bpm"),
            ({}, "invalid_value", None),
        ],
    )
    def test_an_invalid_row_fails_whole_and_alone(
        self, lib: Library, fields: dict[str, Any], reason: str, field: str | None
    ) -> None:
        bad, good = lib.tracks()[:2]
        path = lib.track(bad["id"]).file_path
        before = path.read_bytes()

        body = lib.post(lib.edit(bad, **fields), lib.edit(good, track_number=9))

        first, second = body["results"]
        assert (first["status"], first["reason"], first["field"]) == (
            "failed",
            reason,
            field,
        )
        assert first["message"] and first["written_fields"] == []
        assert path.read_bytes() == before
        assert second["status"] == "written"
        assert body["summary"] == "1 of 2 written"

    def test_a_file_changed_since_it_was_read_is_refused(self, lib: Library) -> None:
        stale, good = lib.tracks()[:2]
        path = lib.track(stale["id"]).file_path
        os.utime(path, (1, 1))
        before = path.read_bytes()

        results = lib.post(
            lib.edit(stale, track_number=9), lib.edit(good, track_number=9)
        )["results"]

        assert [r["reason"] for r in results] == ["stale_file", None]
        assert path.read_bytes() == before
        assert lib.track(stale["id"]).track_number == 1
        # The result carries the current version, so the client can retry.
        assert lib.one(results[0]["track"], track_number=9)["status"] == "written"

    def test_a_file_changed_while_the_batch_runs_is_refused(self, lib: Library) -> None:
        first, second = lib.tracks()[:2]
        path = lib.track(second["id"]).file_path

        def write(p: Path, fields: Any) -> None:
            write_fields_to_file(p, fields)
            os.utime(path, (1, 1))

        with patch("kamp_core.library.write_fields_to_file", side_effect=write):
            results = lib.post(
                lib.edit(first, track_number=9), lib.edit(second, track_number=9)
            )["results"]
        assert [r["reason"] for r in results] == [None, "stale_file"]

    def test_no_version_is_stale_not_a_pass(self, lib: Library) -> None:
        edit = lib.edit(lib.tracks()[0], track_number=9)
        del edit["file_version"]
        assert lib.post(edit)["results"][0]["reason"] == "stale_file"

    def test_a_number_past_the_files_total(self, lib: Library) -> None:
        for t in lib.tracks():
            write_track_fields(
                lib.track(t["id"]).file_path, {"track_total": 4, "disc_total": 2}
            )
        for t in lib.tracks():
            over = lib.one(t, track_number=5)
            assert (over["reason"], over["field"]) == (
                "number_exceeds_total",
                "track_number",
            )
            over = lib.one(t, disc_number=3)
            assert (over["reason"], over["field"]) == (
                "number_exceeds_total",
                "disc_number",
            )
            assert lib.one(t, track_number=4, disc_number=2)["status"] == "written"

    def test_missing_unknown_and_streaming_tracks(self, lib: Library) -> None:
        gone = lib.tracks()[0]
        lib.track(gone["id"]).file_path.unlink()
        stream = _stream(lib.index)[0]
        body = lib.post(
            lib.edit(gone, track_number=9),
            {"track_id": 9999, "file_version": "x", "fields": {"track_number": 9}},
            {
                "track_id": stream.id,
                "file_version": None,
                "fields": {"track_number": 9},
            },
        )
        assert [r["reason"] for r in body["results"]] == [
            "file_missing",
            "not_found",
            "streaming_track",
        ]
        assert body["results"][1]["track"] is None
        assert body["summary"] == "0 of 3 written"

    def test_a_damaged_header_is_refused_and_left_alone(self, lib: Library) -> None:
        t = lib.tracks()[0]
        path = lib.track(t["id"]).file_path
        path.write_bytes(b"ID3\x09\x00\x00\x00\x00\x00\x10" + b"\0" * 64)
        before = path.read_bytes()
        result = lib.one(lib.tracks()[0], label="New")
        assert result["reason"] == "write_refused"
        assert path.read_bytes() == before

    def test_a_write_that_fails_halfway_records_only_what_landed(
        self, lib: Library
    ) -> None:
        bad, good = lib.tracks()[:2]
        real = write_fields_to_file

        def write(path: Path, fields: Any) -> None:
            if path == lib.track(bad["id"]).file_path:
                real(path, {"track_number": fields["track_number"]})
                raise OSError("disk full")
            real(path, fields)

        with patch("kamp_core.library.write_fields_to_file", side_effect=write):
            body = lib.post(
                lib.edit(bad, track_number=9, label="New"),
                lib.edit(good, track_number=9),
            )

        first, second = body["results"]
        assert (first["status"], first["reason"]) == ("failed", "write_failed")
        assert first["message"] == "disk full"
        assert first["written_fields"] == ["track_number"]
        row = lib.track(bad["id"])
        assert (row.track_number, row.label) == (9, "Label")
        assert lib.users(bad["id"]) == {"track_number"}
        assert second["status"] == "written"

    def test_a_value_the_file_does_not_keep_is_a_failure(self, lib: Library) -> None:
        with patch("kamp_core.library.write_fields_to_file"):
            result = lib.one(lib.tracks()[0], label="New", track_number=1)
        assert (result["reason"], result["field"]) == ("write_failed", "label")
        assert result["written_fields"] == ["track_number"]

    @pytest.mark.parametrize(
        "error,reason",
        [
            (FileNotFoundError("gone"), "file_missing"),
            (RuntimeError(), "write_failed"),
        ],
    )
    def test_a_writer_error_is_named(
        self, lib: Library, error: Exception, reason: str
    ) -> None:
        with patch("kamp_core.library.write_fields_to_file", side_effect=error):
            result = lib.one(lib.tracks()[0], label="New")
        assert result["reason"] == reason and result["message"]

    def test_an_empty_or_repeating_request_is_refused_outright(
        self, lib: Library
    ) -> None:
        assert lib.client.post(URL, json={"tracks": []}).status_code == 400
        edit = lib.edit(lib.tracks()[0], track_number=9)
        resp = lib.client.post(URL, json={"tracks": [edit, edit]})
        assert resp.status_code == 422
        assert lib.disk(edit["track_id"]).track_number == 1


# ------------------------------------------------------------ rescans


class TestNumbersPersist:
    def test_numbers_and_the_album_survive_two_scans(self, lib: Library) -> None:
        """KAMP-759: a value only the DB has is lost on the *second* read."""
        before = lib.files()
        tracks = lib.tracks()
        lib.post(*(lib.edit(t, track_number=5 - t["track_number"]) for t in tracks))
        lib.rescan()
        lib.rescan()

        after = {t["id"]: t["track_number"] for t in lib.tracks()}
        assert after == {t["id"]: 5 - t["track_number"] for t in tracks}
        assert lib.files() == before
        (album,) = lib.index.albums()
        assert (album.album, album.track_count) == ("Album", 4)
        for t in tracks:
            assert "track_number" in lib.users(t["id"])

    def test_swapped_numbers_keep_both_files(self, lib: Library) -> None:
        one, two = lib.tracks()[:2]
        body = lib.post(lib.edit(one, track_number=2), lib.edit(two, track_number=1))
        assert body["written"] == 2
        assert lib.track(one["id"]).file_path.name.startswith("01 - Song 1")


# ------------------------------------------------------------ renames


class TestTitles:
    def test_a_new_title_renames_with_the_new_number(self, lib: Library) -> None:
        t = lib.tracks()[0]
        moved: list[Any] = []
        lib.app.state.on_album_tracks_moved = moved.append
        old = lib.track(t["id"]).file_path

        result = lib.one(t, title="Opener", track_number=9)

        new = old.with_name("09 - Opener.mp3")
        assert result["status"] == "written"
        assert set(result["written_fields"]) == {"title", "track_number"}
        assert lib.track(t["id"]).file_path == new and new.exists()
        assert not old.exists()
        assert lib.disk(t["id"]).title == "Opener"
        assert lib.users(t["id"]) == {"title", "track_number"}
        assert moved == [[(old, new)]]

    def test_many_titles_end_in_one_scan(self, lib: Library) -> None:
        scans: list[Any] = []
        lib.app.state.on_album_tracks_moved = scans.append
        lib.app.state.on_track_file_moved = MagicMock()
        body = lib.post(*(lib.edit(t, title=f"T{t['id']}") for t in lib.tracks()))
        assert body["written"] == 4
        assert len(scans) == 1 and len(scans[0]) == 4
        lib.app.state.on_track_file_moved.assert_not_called()

    def test_a_taken_name_fails_the_title_and_keeps_the_number(
        self, lib: Library, make_audio: MakeAudio
    ) -> None:
        t = lib.tracks()[0]
        taken = make_audio(
            lib.track(t["id"]).file_path.with_name("09 - Taken.mp3")
        ).read_bytes()

        result = lib.one(t, title="Taken", track_number=9)

        assert (result["status"], result["reason"], result["field"]) == (
            "failed",
            "target_exists",
            "title",
        )
        assert result["written_fields"] == ["track_number"]
        row = lib.track(t["id"])
        assert (row.title, row.track_number) == ("Song 1", 9)
        assert row.file_path.with_name("09 - Taken.mp3").read_bytes() == taken

    def test_an_unchanged_title_never_renames(self, lib: Library) -> None:
        """The file's name drifted from the template; a number edit that also
        sends the title must leave it where it is."""
        before = lib.files()
        for t in lib.tracks():
            lib.one(t, title=t["title"], track_number=20 + t["track_number"])
        assert lib.files() == before

    def test_a_title_only_the_file_disagrees_on_is_written_in_place(
        self, lib: Library
    ) -> None:
        t = lib.tracks()[0]
        path = lib.track(t["id"]).file_path
        write_fields_to_file(path, {"title": "Typo"})  # outside, not yet scanned
        result = lib.one(lib.tracks()[0], title="Song 1")
        assert result["status"] == "written"
        assert lib.disk(t["id"]).title == "Song 1"
        assert lib.track(t["id"]).file_path == path

    def test_a_rename_that_raises_is_a_failed_row(self, lib: Library) -> None:
        with patch("shutil.move", side_effect=OSError("read-only")):
            result = lib.one(lib.tracks()[0], title="New")
        assert (result["reason"], result["message"]) == ("write_failed", "read-only")


class TestAlbums:
    def test_a_whole_album_moves_with_its_folder(self, lib: Library) -> None:
        cover = lib.root / "Artist" / "2024 - Album" / "cover.jpg"
        cover.write_bytes(b"jpg")
        scans: list[Any] = []
        lib.app.state.on_album_tracks_moved = scans.append

        body = lib.post(
            *(lib.edit(t, album="Renamed", label="New") for t in lib.tracks())
        )

        assert body["written"] == 4, body
        folder = lib.root / "Artist" / "2024 - Renamed"
        assert {p.parent for p in lib.files()} == {folder}
        assert (folder / "cover.jpg").exists()
        assert len(scans) == 1
        for t in lib.tracks(album="Renamed"):
            disk = lib.disk(t["id"])
            assert (disk.album, disk.label) == ("Renamed", "New")
            assert lib.users(t["id"]) == {"album", "label"}
        lib.rescan()
        assert [a.album for a in lib.index.albums()] == ["Renamed"]

    def test_a_requested_artist_wins_over_the_albums(self, lib: Library) -> None:
        """M6: the rename rewrites the artist of a single-artist album."""
        tracks = lib.tracks()
        body = lib.post(
            lib.edit(tracks[0], album_artist="Band", artist="Band feat. Guest"),
            *(lib.edit(t, album_artist="Band") for t in tracks[1:]),
        )
        assert body["written"] == 4, body
        artists = [lib.disk(t["id"]).artist for t in tracks]
        assert artists == ["Band feat. Guest", "Band", "Band", "Band"]
        assert [lib.track(t["id"]).artist for t in tracks] == artists

    def test_an_artist_that_stays_is_put_back(self, lib: Library) -> None:
        tracks = lib.tracks()
        lib.post(*(lib.edit(t, album_artist="V", artist="Artist") for t in tracks))
        assert {lib.disk(t["id"]).artist for t in tracks} == {"Artist"}
        assert {lib.track(t["id"]).artist for t in tracks} == {"Artist"}

    @pytest.mark.parametrize("how", ["a missing row", "two targets", "one unchanged"])
    def test_part_of_an_album_is_refused_before_anything_is_written(
        self, lib: Library, how: str
    ) -> None:
        tracks = lib.tracks()
        edits = [lib.edit(t, album="Renamed", label="New") for t in tracks]
        if how == "a missing row":
            edits.pop()
        elif how == "two targets":
            edits[-1]["fields"]["album"] = "Other"
        else:
            edits[-1]["fields"] = {"label": "New"}
        before = {p: p.read_bytes() for p in lib.files()}

        results = lib.post(*edits)["results"]

        asked = [r for r in results if r["reason"] == "album_incomplete"]
        assert len(asked) == (3 if how != "two targets" else 4)
        assert all(r["field"] == "album" for r in asked)
        after = {p: p.read_bytes() for p in lib.files()}
        assert after.keys() == before.keys()
        changed = {p for p in after if after[p] != before[p]}
        # Only the row that asked for no album change went ahead.
        assert len(changed) == (1 if how == "one unchanged" else 0)

    def test_a_refused_row_makes_its_album_incomplete(self, lib: Library) -> None:
        tracks = lib.tracks()
        edits = [lib.edit(t, album="Renamed") for t in tracks]
        edits[0]["fields"]["track_number"] = 0
        reasons = [r["reason"] for r in lib.post(*edits)["results"]]
        assert reasons == ["invalid_value"] + ["album_incomplete"] * 3

    def test_an_album_changed_between_the_check_and_the_rename(
        self, lib: Library
    ) -> None:
        edits = [lib.edit(t, album="Renamed") for t in lib.tracks()]
        target = lib.track(edits[1]["track_id"]).file_path
        lib.app.state.before_tags_rewrite = lambda paths: os.utime(target, (1, 1))
        reasons = [r["reason"] for r in lib.post(*edits)["results"]]
        assert reasons == [
            "album_incomplete",
            "stale_file",
            "album_incomplete",
            "album_incomplete",
        ]
        assert {p.parent.name for p in lib.files()} == {"2024 - Album"}

    def test_streaming_tracks_of_the_album_do_not_count(self, lib: Library) -> None:
        """M7: they have no file, so a batch can't hold them."""
        lib.index.upsert_many(
            [
                Track(
                    file_path=Path("bandcamp://77/9"),
                    title="Stream only",
                    artist="Artist",
                    album_artist="Artist",
                    album="Album",
                    release_date="2024",
                    track_number=9,
                    disc_number=1,
                    ext="",
                    embedded_art=False,
                    mb_release_id="",
                    mb_recording_id="",
                    source="bandcamp",
                )
            ]
        )
        local = [t for t in lib.tracks() if t["file_version"]]
        assert len(lib.tracks()) == 5 and len(local) == 4
        body = lib.post(*(lib.edit(t, album="Renamed") for t in local))
        assert body["written"] == 4, body
        assert {p.parent.name for p in lib.files()} == {"2024 - Renamed"}

    def test_an_existing_album_or_folder_is_never_merged_into(
        self, lib: Library, make_audio: MakeAudio
    ) -> None:
        _add(make_audio, lib.root, 1, album="Other")
        lib.scan()
        (lib.root / "Artist" / "2024 - Folder").mkdir()
        for target in ("Other", "Folder"):
            body = lib.post(*(lib.edit(t, album=target) for t in lib.tracks()))
            assert {r["reason"] for r in body["results"]} == {"target_exists"}, target
        assert len(lib.tracks()) == 4

    def test_a_folder_shared_with_other_music_is_not_renamed(
        self, lib: Library, make_audio: MakeAudio
    ) -> None:
        """The quick edit renames the folder; here only this album's files move."""
        other = _add(make_audio, lib.root, 7, album="Other")
        shared = lib.root / "Artist" / "2024 - Album" / "07 - Song 7.mp3"
        os.rename(other, shared)
        lib.scan()
        body = lib.post(*(lib.edit(t, album="Renamed") for t in lib.tracks()))
        assert body["written"] == 4, body
        assert shared.exists()
        assert lib.index.get_track_by_path(shared) is not None
        assert {p.parent.name for p in lib.files()} == {
            "2024 - Album",
            "2024 - Renamed",
        }

    def test_a_failed_file_keeps_its_row_and_the_rest_move(self, lib: Library) -> None:
        bad = lib.tracks()[0]
        real = write_fields_to_file

        def write(path: Path, fields: Any) -> None:
            if path.name.startswith("01"):
                raise OSError("locked")
            real(path, fields)

        with patch("kamp_core.library.write_fields_to_file", side_effect=write):
            body = lib.post(*(lib.edit(t, album="Renamed") for t in lib.tracks()))
        assert body["written"] == 3
        first = body["results"][0]
        assert first["track_id"] == bad["id"]
        assert (first["reason"], first["message"]) == ("write_failed", "locked")

    def test_an_album_name_only_the_file_disagrees_on(self, lib: Library) -> None:
        t = lib.tracks()[0]
        path = lib.track(t["id"]).file_path
        write_fields_to_file(path, {"album": "Typo"})
        result = lib.one(lib.tracks()[0], album="Album", album_artist="Artist")
        assert result["status"] == "written"
        assert lib.disk(t["id"]).album == "Album"
        assert lib.track(t["id"]).file_path == path


class TestTracksWithoutAnAlbum:
    """M7: no album tag means no albums row, only tracks that share an artist."""

    @pytest.fixture
    def loose(self, lib: Library, make_audio: MakeAudio) -> list[Track]:
        for n in (1, 2):
            path = make_audio(lib.root / "Loose" / f"{n}.mp3")
            write_fields_to_file(
                path,
                {"title": f"L{n}", "album_artist": "Loner", "track_number": n},
            )
        lib.scan()
        return [t for t in lib.index.all_tracks() if t.album_artist == "Loner"]

    def _edit(self, lib: Library, track: Track, **fields: Any) -> dict[str, Any]:
        (row,) = lib.tracks(track_id=str(track.id))
        return lib.edit(row, **fields)

    def test_one_of_them_is_incomplete(self, lib: Library, loose: list[Track]) -> None:
        (result,) = lib.post(self._edit(lib, loose[0], album="Found"))["results"]
        assert result["reason"] == "album_incomplete"

    def test_all_of_them_become_an_album(
        self, lib: Library, loose: list[Track]
    ) -> None:
        body = lib.post(*(self._edit(lib, t, album="Found") for t in loose))
        assert body["written"] == 2, body
        found = lib.tracks(album_artist="Loner", album="Found")
        assert {t["id"] for t in found} == {t.id for t in loose}
        assert all(lib.track(t.id).file_path.exists() for t in loose)
        (album,) = [a for a in lib.index.albums() if a.album == "Found"]
        assert album.track_count == 2
        lib.rescan()
        assert len(lib.tracks(album_artist="Loner", album="Found")) == 2

    def test_they_do_not_join_an_album_that_exists(
        self, lib: Library, loose: list[Track]
    ) -> None:
        body = lib.post(
            *(
                self._edit(lib, t, album="Album", album_artist="Artist", artist="A")
                for t in loose
            )
        )
        assert {r["reason"] for r in body["results"]} == {"target_exists"}

    def test_their_numbers_need_no_group(
        self, lib: Library, loose: list[Track]
    ) -> None:
        (result,) = lib.post(self._edit(lib, loose[0], track_number=8))["results"]
        assert result["status"] == "written"


# ------------------------------------------------------------ locked tracks


class TestLockedTracks:
    def test_a_playing_track_is_deferred_and_written_when_it_ends(
        self, lib: Library
    ) -> None:
        playing, other = lib.tracks()[:2]
        lib.play(playing["id"])
        path = lib.track(playing["id"]).file_path
        before = path.read_bytes()
        fields = {"track_number": 9, "artist": "Guest", "genres": ["Dub"]}

        body = lib.post(lib.edit(playing, **fields), lib.edit(other, track_number=9))

        first, second = body["results"]
        assert (body["written"], body["deferred"]) == (1, 1)
        assert body["summary"] == "1 of 2 written"
        assert (first["status"], second["status"]) == ("deferred", "written")
        assert first["written_fields"] == list(fields)
        assert path.read_bytes() == before
        # M4: the library shows the edit at once, as the user's.
        row = lib.track(playing["id"])
        assert (row.track_number, row.artist, row.genre) == (9, "Guest", "Dub")
        assert lib.users(playing["id"]) == {"track_number", "artist", "genre"}

        lib.drain(playing["id"])

        disk = lib.disk(playing["id"])
        assert (disk.track_number, disk.artist, disk.genres) == (9, "Guest", ["Dub"])
        lib.rescan()
        assert lib.track(playing["id"]).track_number == 9
        assert lib.index.all_pending_deferred_ops() == []

    def test_the_gapless_lookahead_is_locked_too(self, lib: Library) -> None:
        t = lib.tracks()[0]
        lib.queue.peek_next.return_value = lib.track(t["id"])
        assert lib.one(t, track_number=9)["status"] == "deferred"

    def test_two_batches_back_to_back_both_land(self, lib: Library) -> None:
        """B1: the second must not replace the first."""
        t = lib.tracks()[0]
        lib.play(t["id"])
        lib.one(t, track_number=9, label="Old")
        lib.one(t, disc_number=2, label="New")
        lib.drain(t["id"])
        disk = lib.disk(t["id"])
        assert (disk.track_number, disk.disc_number, disk.label) == (9, 2, "New")

    def test_numbers_keep_a_pending_rename(self, lib: Library) -> None:
        """B1: and the rename keeps its destination."""
        t = lib.tracks()[0]
        lib.play(t["id"])
        assert lib.one(t, title="Later")["status"] == "deferred"
        # The client sends the whole row again, with the title it asked for.
        assert lib.one(t, title="Later", track_number=9)["status"] == "deferred"
        lib.drain(t["id"])
        row = lib.track(t["id"])
        assert row.file_path.name == "01 - Later.mp3" and row.file_path.exists()
        disk = lib.disk(t["id"])
        assert (disk.title, disk.track_number, row.title) == ("Later", 9, "Later")

    def test_a_title_and_a_number_deferred_together(self, lib: Library) -> None:
        t = lib.tracks()[0]
        lib.play(t["id"])
        result = lib.one(t, title="Later", track_number=9)
        assert set(result["written_fields"]) == {"title", "track_number"}
        lib.drain(t["id"])
        assert lib.track(t["id"]).file_path.name == "09 - Later.mp3"

    def test_a_deferred_title_never_overwrites(
        self, lib: Library, make_audio: MakeAudio
    ) -> None:
        """Checked now: the drain's move would replace the file without asking."""
        t = lib.tracks()[0]
        lib.play(t["id"])
        make_audio(lib.track(t["id"]).file_path.with_name("01 - Taken.mp3"))
        assert lib.one(t, title="Taken")["reason"] == "target_exists"
        assert lib.index.all_pending_deferred_ops() == []

    def test_a_whole_album_with_one_playing(self, lib: Library) -> None:
        tracks = lib.tracks()
        lib.play(tracks[0]["id"])
        body = lib.post(
            *(lib.edit(t, album="Renamed", track_number=9 - i) for i, t in _each(lib))
        )
        assert (body["written"], body["deferred"]) == (3, 1), body
        assert body["results"][0]["status"] == "deferred"
        lib.drain(tracks[0]["id"])
        for i, t in enumerate(tracks):
            disk = lib.disk(t["id"])
            assert (disk.album, disk.track_number) == ("Renamed", 9 - i)
        assert {p.parent.name for p in lib.files()} == {"2024 - Renamed"}

    def test_a_requested_artist_survives_a_deferred_album_rename(
        self, lib: Library
    ) -> None:
        tracks = lib.tracks()
        lib.play(tracks[0]["id"])
        lib.post(
            lib.edit(tracks[0], album_artist="Band", artist="Guest"),
            *(lib.edit(t, album_artist="Band") for t in tracks[1:]),
        )
        lib.drain(tracks[0]["id"])
        assert lib.disk(tracks[0]["id"]).artist == "Guest"
        assert lib.track(tracks[0]["id"]).artist == "Guest"

    def test_a_name_only_the_playing_file_disagrees_on(self, lib: Library) -> None:
        t = lib.tracks()[0]
        write_fields_to_file(lib.track(t["id"]).file_path, {"title": "Typo"})
        lib.play(t["id"])
        assert lib.one(lib.tracks()[0], title="Song 1")["status"] == "deferred"
        lib.drain(t["id"])
        assert lib.disk(t["id"]).title == "Song 1"

    def test_a_direct_batch_beats_an_older_deferred_one(self, lib: Library) -> None:
        """B2, batch over batch: a failed drain's retry must not undo it."""
        t = lib.tracks()[0]
        lib.play(t["id"])
        lib.one(t, track_number=9, label="Old")
        lib.play(None)
        assert lib.one(t, track_number=4)["status"] == "written"
        lib.drain(t["id"])
        disk = lib.disk(t["id"])
        assert (disk.track_number, disk.label) == (4, "Old")


def _each(lib: Library) -> list[tuple[int, dict[str, Any]]]:
    return list(enumerate(lib.tracks()))


def test_a_track_removed_mid_batch_is_reported(lib: Library) -> None:
    first, second = lib.tracks()[:2]

    def drop(paths: list[Path]) -> None:
        lib.index.remove_track(paths[0])

    lib.app.state.before_tags_rewrite = drop
    results = lib.post(
        lib.edit(first, track_number=9), lib.edit(second, track_number=9)
    )["results"]
    assert [r["reason"] for r in results] == ["not_found", None]
    assert results[0]["track"] is None


def test_apply_tag_edits_refuses_a_column_it_does_not_own(lib: Library) -> None:
    tid = lib.tracks()[0]["id"]
    with pytest.raises(ValueError, match="favorite"):
        lib.index.apply_tag_edits({tid: {"favorite": 1}})
    lib.index.apply_tag_edits({})


def test_mp3_raw_frames_hold_the_pair(lib: Library) -> None:
    t = lib.tracks()[0]
    path = lib.track(t["id"]).file_path
    write_track_fields(path, {"track_total": 12})
    lib.one(lib.tracks()[0], track_number=7)
    assert str(id3.ID3(str(path))["TRCK"]) == "7/12"


# ------------------------------------------------------------ detail fields

UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"
DETAILS: dict[str, Any] = {
    "track_total": 12,
    "disc_total": 2,
    "compilation": True,
    "original_date": "1969-09",
    "mb_release_id": UUID_B,
    "mb_recording_id": UUID_A,
    "mb_release_group_id": UUID_A,
    "mb_artist_ids": f"{UUID_A}; {UUID_B}",
    "composer": "One; Two",
    "sort_artist": "Artist, The",
    "sort_album_artist": "Artist, The",
    "sort_album": "Album, The",
    "sort_title": "Song, The",
    "isrc": "GBAYE0601690",
    "catalog_number": "CAT 1",
}


class TestDetailFields:
    """KAMP-850: the fields a file had and the library didn't."""

    def test_every_format_writes_reads_back_and_records_them(
        self, lib: Library
    ) -> None:
        body = lib.post(*(lib.edit(t, **DETAILS) for t in lib.tracks()))

        assert body["written"] == 4, body
        for result in body["results"]:
            tid = result["track_id"]
            assert set(result["written_fields"]) == set(DETAILS)
            assert {n: result["track"][n] for n in DETAILS} == DETAILS
            assert {n: getattr(lib.disk(tid), n) for n in DETAILS} == DETAILS
            assert lib.users(tid) == set(DETAILS)
        lib.rescan()
        for t in lib.tracks():
            assert {n: t[n] for n in DETAILS} == DETAILS
            assert lib.users(t["id"]) == set(DETAILS)

    def test_a_save_that_changes_nothing_records_nothing(self, lib: Library) -> None:
        for track in lib.tracks():
            write_fields_to_file(lib.track(track["id"]).file_path, DETAILS)
        lib.rescan()
        before = [p.read_bytes() for p in lib.files()]

        body = lib.post(*(lib.edit(t, **DETAILS) for t in lib.tracks()))

        assert body["written"] == 4
        assert [p.read_bytes() for p in lib.files()] == before
        assert all(lib.users(t["id"]) == set() for t in lib.tracks())

    def test_they_can_be_cleared(self, lib: Library) -> None:
        kept = {"track_total", "disc_total"}  # a total is changed, never removed
        blank: dict[str, Any] = {n: "" for n in DETAILS if n not in kept}
        blank["compilation"] = False
        lib.post(*(lib.edit(t, **DETAILS) for t in lib.tracks()))

        body = lib.post(*(lib.edit(t, **blank) for t in lib.tracks()))

        assert body["written"] == 4, body
        lib.rescan()
        for t in lib.tracks():
            assert {n: t[n] for n in blank} == blank
            assert lib.users(t["id"]) == set(DETAILS)

    def test_the_album_row_follows_a_new_release_id(self, lib: Library) -> None:
        lib.post(*(lib.edit(t, mb_release_id=UUID_B) for t in lib.tracks()))
        row = lib.index._conn.execute("SELECT mb_release_id FROM albums").fetchone()
        assert row[0] == UUID_B

    def test_one_bad_value_fails_its_row_only(self, lib: Library) -> None:
        first, second, third, fourth = lib.tracks()
        body = lib.post(
            lib.edit(first, mb_recording_id="nope"),
            lib.edit(second, track_total=1),
            lib.edit(third, compilation="yes"),
            lib.edit(fourth, composer="Fine"),
        )
        assert [(r["status"], r["reason"], r["field"]) for r in body["results"]] == [
            ("failed", "invalid_value", "mb_recording_id"),
            ("failed", "number_exceeds_total", "track_total"),
            ("failed", "invalid_value", "compilation"),
            ("written", None, None),
        ]

    def test_a_total_needs_a_number_in_the_file(
        self, lib: Library, make_audio: MakeAudio
    ) -> None:
        folder = lib.root / "Artist" / "2024 - Album"
        path = make_audio(folder / "x.flac")
        write_fields_to_file(
            path, {"title": "X", "album": "Album", "album_artist": "Artist"}
        )
        lib.scan()
        track = next(t for t in lib.tracks() if t["title"] == "X")
        # The library says disc 1, as it does for any file without a disc tag.
        assert track["disc_number"] == 1
        result = lib.one(track, disc_total=2)
        assert (result["reason"], result["field"]) == (
            "total_needs_number",
            "disc_total",
        )
        assert lib.one(track, disc_number=1, disc_total=2)["status"] == "written"
        assert read_track_tags(path).disc_total == 2

    def test_a_playing_track_gets_them_when_playback_lets_go(
        self, lib: Library
    ) -> None:
        first = lib.tracks()[0]
        path = lib.track(first["id"]).file_path
        before = path.read_bytes()
        lib.play(first["id"])

        result = lib.one(first, **DETAILS)

        assert result["status"] == "deferred"
        assert path.read_bytes() == before
        assert {n: result["track"][n] for n in DETAILS} == DETAILS
        assert lib.users(first["id"]) == set(DETAILS)
        lib.drain(first["id"])
        assert {n: getattr(lib.disk(first["id"]), n) for n in DETAILS} == DETAILS
        lib.rescan()
        assert lib.users(first["id"]) == set(DETAILS)

    def test_a_queued_total_is_the_total(self, lib: Library) -> None:
        first = lib.tracks()[0]
        lib.one(first, track_total=12)
        lib.play(first["id"])
        raised = lib.one(lib.tracks()[0], track_total=20)
        assert raised["track"]["track_total"] == 20
        assert lib.tracks()[0]["track_total"] == 20  # the grid checks against it

        assert lib.one(lib.tracks()[0], track_number=15)["status"] == "deferred"
        # Track 15 sorts last now.
        (again,) = [t for t in lib.tracks() if t["id"] == first["id"]]
        past = lib.one(again, track_number=21)
        assert past["reason"] == "number_exceeds_total"
        lib.drain(first["id"])
        tags = read_track_tags(lib.track(first["id"]).file_path)
        assert (tags.track_number, tags.track_total) == (15, 20)

    def test_a_streaming_track_is_refused(self, lib: Library) -> None:
        _stream(lib.index)
        track, *_rest = lib.tracks(album_artist="Band", album="Streamed")
        result = lib.one(track, composer="X")
        assert result["reason"] == "streaming_track"

    def test_an_unknown_total_is_null(self, lib: Library) -> None:
        plain = lib.client.get("/api/v1/tracks", params=KEY).json()
        assert {(t["track_total"], t["disc_total"]) for t in plain} == {(None, None)}
        assert {(t["compilation"], t["composer"]) for t in plain} == {(False, "")}

    def test_every_listing_has_the_totals_the_library_knows(self, lib: Library) -> None:
        lib.one(lib.tracks()[0], track_total=12)
        plain = lib.client.get("/api/v1/tracks", params=KEY).json()
        assert plain[0]["track_total"] == 12
