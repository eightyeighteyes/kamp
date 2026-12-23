"""Tests for KAMP-307: tag-edit file rename, path rendering, and server endpoint."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import mutagen.id3 as id3
import pytest
from fastapi.testclient import TestClient

from kamp_core.library import (
    LibraryIndex,
    Track,
    write_artist_to_file,
    write_title_to_file,
)
from kamp_core.path_utils import (
    make_path_vars,
    render_destination,
    sanitize_path_component,
)
from kamp_core.playback import PlaybackState
from kamp_core.server import create_app

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_TEMPLATE = "{album_artist}/{year} - {album}/{track:02d} - {title}.{ext}"


def _make_mp3(path: Path, **tags: str) -> None:
    t = id3.ID3()
    if "album_artist" in tags:
        t["TPE2"] = id3.TPE2(encoding=3, text=tags["album_artist"])
    if "album" in tags:
        t["TALB"] = id3.TALB(encoding=3, text=tags["album"])
    if "release_date" in tags:
        t["TDRC"] = id3.TDRC(encoding=3, text=tags["release_date"])
    if "track" in tags:
        t["TRCK"] = id3.TRCK(encoding=3, text=tags["track"])
    if "title" in tags:
        t["TIT2"] = id3.TIT2(encoding=3, text=tags["title"])
    path.write_bytes(b"\xff\xfb" * 64)
    t.save(str(path))


def _sample_track(file_path: Path, **overrides: object) -> Track:
    defaults: dict[str, object] = dict(
        file_path=file_path,
        title="Old Title",
        artist="Artist",
        album_artist="Artist",
        album="Album",
        release_date="2024",
        track_number=1,
        disc_number=1,
        ext="mp3",
        embedded_art=False,
        mb_release_id="rel-1",
        mb_recording_id="rec-1",
    )
    defaults.update(overrides)
    return Track(**defaults)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# path_utils
# ---------------------------------------------------------------------------


class TestSanitizePathComponent:
    def test_replaces_slash(self) -> None:
        assert sanitize_path_component("a/b") == "a_b"

    def test_replaces_colon(self) -> None:
        assert sanitize_path_component("a:b") == "a_b"

    def test_strips_trailing_dots(self) -> None:
        assert sanitize_path_component("foo.") == "foo"

    def test_strips_trailing_spaces(self) -> None:
        assert sanitize_path_component("foo  ") == "foo"

    def test_passthrough_normal_name(self) -> None:
        assert sanitize_path_component("My Song (Remix)") == "My Song (Remix)"


class TestRenderDestination:
    def test_renders_standard_template(self, tmp_path: Path) -> None:
        tags = make_path_vars("Art", "Art", "Alb", "2024", 3, 1, "Title", "mp3")
        result = render_destination(tags, tmp_path, _TEMPLATE)
        assert result == tmp_path / "Art" / "2024 - Alb" / "03 - Title.mp3"

    def test_sanitizes_unsafe_chars_in_title(self, tmp_path: Path) -> None:
        tags = make_path_vars("Art", "Art", "Alb", "2024", 1, 1, "A/B:C", "mp3")
        result = render_destination(tags, tmp_path, _TEMPLATE)
        assert "/" not in result.name
        assert ":" not in result.name

    def test_raises_on_bad_template(self, tmp_path: Path) -> None:
        tags = make_path_vars("Art", "Art", "Alb", "2024", 1, 1, "Title", "mp3")
        with pytest.raises(ValueError):
            render_destination(tags, tmp_path, "{nonexistent_key}")

    def test_case_difference_produces_different_path(self, tmp_path: Path) -> None:
        tags_lower = make_path_vars("Art", "Art", "Alb", "2024", 1, 1, "norway", "mp3")
        tags_upper = make_path_vars("Art", "Art", "Alb", "2024", 1, 1, "Norway", "mp3")
        p_lower = render_destination(tags_lower, tmp_path, _TEMPLATE)
        p_upper = render_destination(tags_upper, tmp_path, _TEMPLATE)
        # Compare as strings: WindowsPath equality is case-insensitive, but we want
        # to verify the rendered strings actually differ in case.
        assert str(p_lower) != str(p_upper)


# ---------------------------------------------------------------------------
# write_title_to_file
# ---------------------------------------------------------------------------


class TestWriteTitleToFile:
    def test_updates_mp3_title_tag(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "track.mp3"
        _make_mp3(mp3, title="Old Title")

        write_title_to_file(mp3, "New Title")

        tags = id3.ID3(str(mp3))
        assert str(tags["TIT2"]) == "New Title"

    def test_raises_on_unsupported_format(self, tmp_path: Path) -> None:
        f = tmp_path / "track.wav"
        f.write_bytes(b"\x00" * 16)
        with pytest.raises(ValueError):
            write_title_to_file(f, "Title")


# ---------------------------------------------------------------------------
# write_artist_to_file (KAMP-582)
# ---------------------------------------------------------------------------


class TestWriteArtistToFile:
    def test_updates_mp3_artist_tag(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "track.mp3"
        _make_mp3(mp3, title="Song", album_artist="Band")

        write_artist_to_file(mp3, "Feature Act")

        tags = id3.ID3(str(mp3))
        assert str(tags["TPE1"]) == "Feature Act"

    def test_preserves_other_tags(self, tmp_path: Path) -> None:
        mp3 = tmp_path / "track.mp3"
        _make_mp3(mp3, title="Song", album="Record", album_artist="Band")

        write_artist_to_file(mp3, "Feature Act")

        tags = id3.ID3(str(mp3))
        assert str(tags["TIT2"]) == "Song"
        assert str(tags["TALB"]) == "Record"
        assert str(tags["TPE2"]) == "Band"

    def test_writes_m4a_artist_key(self, tmp_path: Path) -> None:
        m4a = tmp_path / "track.m4a"
        m4a.write_bytes(b"\x00" * 32)
        mock_audio = MagicMock()
        mock_audio.tags = {}
        with patch("kamp_core.library.mutagen.mp4.MP4", return_value=mock_audio):
            write_artist_to_file(m4a, "Feature Act")
        assert mock_audio.tags["\xa9ART"] == ["Feature Act"]
        mock_audio.save.assert_called_once()

    def test_writes_flac_artist_key(self, tmp_path: Path) -> None:
        flac = tmp_path / "track.flac"
        flac.write_bytes(b"fLaC")
        mock_audio = MagicMock()
        mock_audio.tags = {}
        with patch("kamp_core.library.mutagen.flac.FLAC", return_value=mock_audio):
            write_artist_to_file(flac, "Feature Act")
        assert mock_audio.tags["ARTIST"] == ["Feature Act"]
        mock_audio.save.assert_called_once()

    def test_writes_ogg_artist_key(self, tmp_path: Path) -> None:
        ogg = tmp_path / "track.ogg"
        ogg.write_bytes(b"OggS")
        mock_audio = MagicMock()
        mock_audio.tags = {}
        with patch(
            "kamp_core.library.mutagen.oggvorbis.OggVorbis", return_value=mock_audio
        ):
            write_artist_to_file(ogg, "Feature Act")
        assert mock_audio.tags["ARTIST"] == ["Feature Act"]
        mock_audio.save.assert_called_once()

    def test_raises_on_unsupported_format(self, tmp_path: Path) -> None:
        f = tmp_path / "track.wav"
        f.write_bytes(b"\x00" * 16)
        with pytest.raises(ValueError):
            write_artist_to_file(f, "Artist")


# ---------------------------------------------------------------------------
# LibraryIndex.get_track_by_id / move_track
# ---------------------------------------------------------------------------


class TestLibraryIndexTagEdit:
    def test_get_track_by_id_returns_track(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "db.sqlite")
        track = _sample_track(tmp_path / "01.mp3")
        index.upsert_track(track)
        row = index.get_track_by_path(tmp_path / "01.mp3")
        assert row is not None

        fetched = index.get_track_by_id(row.id)
        assert fetched is not None
        assert fetched.title == "Old Title"
        index.close()

    def test_get_track_by_id_returns_none_for_missing(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "db.sqlite")
        assert index.get_track_by_id(99999) is None
        index.close()

    def test_move_track_updates_path_and_title(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "db.sqlite")
        old_path = tmp_path / "01.mp3"
        new_path = tmp_path / "02 - New Title.mp3"
        track = _sample_track(old_path)
        index.upsert_track(track)
        original = index.get_track_by_path(old_path)
        assert original is not None

        index.move_track(old_path, new_path, "New Title", 1234567890.0)

        # Old path gone, new path present with updated title.
        assert index.get_track_by_path(old_path) is None
        updated = index.get_track_by_path(new_path)
        assert updated is not None
        assert updated.title == "New Title"
        # Stats preserved.
        assert updated.id == original.id
        assert updated.mb_recording_id == original.mb_recording_id
        # The file source uri follows the rename (KAMP-541): the scanner reads
        # indexed paths from track_sources, so a stale old uri would make the
        # next scan drop this track and re-fork the moved file.
        assert list(index.indexed_paths()) == [new_path]
        index.close()

    def test_move_track_preserves_stats(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "db.sqlite")
        old_path = tmp_path / "01.mp3"
        track = _sample_track(old_path)
        index.upsert_track(track)
        # Set favorite via the dedicated method (upsert_track doesn't persist it).
        index.set_favorite(old_path, True)
        index.record_played(old_path)
        index.record_track_started(old_path)

        new_path = tmp_path / "01 - New.mp3"
        index.move_track(old_path, new_path, "New Title", 2000.0)

        updated = index.get_track_by_path(new_path)
        assert updated is not None
        assert updated.favorite is True
        assert updated.last_played is not None
        assert updated.play_count == 1
        index.close()


# ---------------------------------------------------------------------------
# Server endpoint: PATCH /api/v1/tracks/{track_id}/tags
# ---------------------------------------------------------------------------


@pytest.fixture()
def _mock_engine() -> MagicMock:
    engine = MagicMock()
    engine.state = PlaybackState()
    return engine


@pytest.fixture()
def _mock_queue() -> MagicMock:
    queue = MagicMock()
    queue.current.return_value = None
    queue.peek_next.return_value = None
    queue.is_finished = False  # a bare MagicMock attribute is truthy
    queue.queue_tracks.return_value = ([], -1)
    queue.set_shuffle = MagicMock()
    queue.set_repeat = MagicMock()
    return queue


class TestPatchTrackTagsEndpoint:
    def _client_with_track(
        self,
        tmp_path: Path,
        track: Track,
        engine: MagicMock,
        queue: MagicMock,
    ) -> tuple[TestClient, LibraryIndex]:
        db = LibraryIndex(tmp_path / "db.sqlite")
        db.upsert_track(track)
        app = create_app(
            index=db,
            engine=engine,
            queue=queue,
            library_path=tmp_path,
        )
        return TestClient(app, raise_server_exceptions=False), db

    def test_rename_updates_file_and_db(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        mp3 = tmp_path / "Artist" / "2024 - Album" / "01 - Old Title.mp3"
        mp3.parent.mkdir(parents=True)
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album",
            release_date="2024",
            track="1",
            title="Old Title",
        )
        track = _sample_track(
            mp3,
            title="Old Title",
            album_artist="Artist",
            album="Album",
            release_date="2024",
        )
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path(mp3)
        assert row is not None

        resp = client.patch(
            f"/api/v1/tracks/{row.id}/tags", json={"title": "New Title"}
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["title"] == "New Title"
        # Old path gone, new path on disk.
        assert not mp3.exists()
        new_mp3 = tmp_path / "Artist" / "2024 - Album" / "01 - New Title.mp3"
        assert new_mp3.exists()
        # DB updated.
        updated = index.get_track_by_path(new_mp3)
        assert updated is not None
        assert updated.title == "New Title"
        assert updated.id == row.id  # id preserved
        index.close()

    def test_rename_patches_queue_in_place(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        """Renaming a queued track updates the queue immediately so mpv keeps working."""
        mp3 = tmp_path / "Artist" / "2024 - Album" / "01 - Old Title.mp3"
        mp3.parent.mkdir(parents=True)
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album",
            release_date="2024",
            track="1",
            title="Old Title",
        )
        track = _sample_track(
            mp3,
            title="Old Title",
            album_artist="Artist",
            album="Album",
            release_date="2024",
        )
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path(mp3)
        assert row is not None

        resp = client.patch(
            f"/api/v1/tracks/{row.id}/tags", json={"title": "New Title"}
        )
        assert resp.status_code == 200
        new_mp3 = tmp_path / "Artist" / "2024 - Album" / "01 - New Title.mp3"
        _mock_queue.update_track_path.assert_called_once_with(mp3, new_mp3, "New Title")
        index.close()

    def test_title_only_edit_patches_queue(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        """A same-path title edit also patches the queue title in place."""
        mp3 = tmp_path / "Artist" / "2024 - Album" / "track.mp3"
        mp3.parent.mkdir(parents=True)
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album",
            release_date="2024",
            track="1",
            title="Old",
        )
        track = _sample_track(
            mp3, title="Old", album_artist="Artist", album="Album", release_date="2024"
        )
        db = LibraryIndex(tmp_path / "db.sqlite")
        db.upsert_track(track)
        app = create_app(
            index=db,
            engine=_mock_engine,
            queue=_mock_queue,
            library_path=tmp_path,
            config_values={
                "library.path_template": "{album_artist}/{year} - {album}/track.{ext}"
            },
        )
        from fastapi.testclient import TestClient

        client = TestClient(app, raise_server_exceptions=False)
        row = db.get_track_by_path(mp3)
        assert row is not None

        resp = client.patch(f"/api/v1/tracks/{row.id}/tags", json={"title": "New"})
        assert resp.status_code == 200
        _mock_queue.update_track_path.assert_called_once_with(mp3, mp3, "New")
        db.close()

    def test_returns_404_for_unknown_track(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        db = LibraryIndex(tmp_path / "db.sqlite")
        app = create_app(
            index=db, engine=_mock_engine, queue=_mock_queue, library_path=tmp_path
        )
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.patch("/api/v1/tracks/99999/tags", json={"title": "X"})
        assert resp.status_code == 404
        db.close()

    def test_returns_202_for_currently_playing_track(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        mp3 = tmp_path / "Artist" / "2024 - Album" / "01 - Old.mp3"
        mp3.parent.mkdir(parents=True)
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album",
            release_date="2024",
            track="1",
            title="Old",
        )
        track = _sample_track(
            mp3, title="Old", album_artist="Artist", album="Album", release_date="2024"
        )
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path(mp3)
        assert row is not None
        _mock_queue.current.return_value = row

        resp = client.patch(f"/api/v1/tracks/{row.id}/tags", json={"title": "New"})
        assert resp.status_code == 202
        data = resp.json()
        assert data["deferred"] is True
        assert "op_id" in data
        # File NOT moved yet; deferred op row inserted.
        assert mp3.exists()
        ops = index.pending_deferred_ops_for_track(row.id)
        assert len(ops) == 1
        assert ops[0].op_type == "track_retag"
        import json

        payload = json.loads(ops[0].payload_json)
        assert payload["title"] == "New"
        index.close()

    def test_returns_202_for_lookahead_track(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        mp3 = tmp_path / "Artist" / "2024 - Album" / "01 - Old.mp3"
        mp3.parent.mkdir(parents=True)
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album",
            release_date="2024",
            track="1",
            title="Old",
        )
        track = _sample_track(
            mp3, title="Old", album_artist="Artist", album="Album", release_date="2024"
        )
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path(mp3)
        assert row is not None
        _mock_queue.current.return_value = None
        _mock_queue.peek_next.return_value = row

        resp = client.patch(f"/api/v1/tracks/{row.id}/tags", json={"title": "New"})
        assert resp.status_code == 202
        data = resp.json()
        assert data["deferred"] is True
        ops = index.pending_deferred_ops_for_track(row.id)
        assert len(ops) == 1
        index.close()

    def test_second_edit_while_locked_coalesces_row(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        """A second PATCH while the track is locked replaces the first deferred op."""
        mp3 = tmp_path / "Artist" / "2024 - Album" / "01 - Old.mp3"
        mp3.parent.mkdir(parents=True)
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album",
            release_date="2024",
            track="1",
            title="Old",
        )
        track = _sample_track(
            mp3, title="Old", album_artist="Artist", album="Album", release_date="2024"
        )
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path(mp3)
        assert row is not None
        _mock_queue.current.return_value = row

        client.patch(f"/api/v1/tracks/{row.id}/tags", json={"title": "Draft"})
        client.patch(f"/api/v1/tracks/{row.id}/tags", json={"title": "Final"})

        ops = index.pending_deferred_ops_for_track(row.id)
        assert len(ops) == 1
        import json

        assert json.loads(ops[0].payload_json)["title"] == "Final"
        index.close()

    def test_returns_409_on_collision_without_overwrite(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        mp3 = tmp_path / "Artist" / "2024 - Album" / "01 - Old Title.mp3"
        mp3.parent.mkdir(parents=True)
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album",
            release_date="2024",
            track="1",
            title="Old Title",
        )
        # Create a file at the destination path to force collision.
        collision_path = tmp_path / "Artist" / "2024 - Album" / "01 - New Title.mp3"
        collision_path.write_bytes(b"\xff\xfb" * 64)

        track = _sample_track(
            mp3,
            title="Old Title",
            album_artist="Artist",
            album="Album",
            release_date="2024",
        )
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path(mp3)
        assert row is not None

        resp = client.patch(
            f"/api/v1/tracks/{row.id}/tags", json={"title": "New Title"}
        )
        assert resp.status_code == 409
        body = resp.json()
        assert "target_path" in body["detail"]
        # Original file untouched.
        assert mp3.exists()
        index.close()

    def test_overwrite_replaces_existing_file(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        mp3 = tmp_path / "Artist" / "2024 - Album" / "01 - Old Title.mp3"
        mp3.parent.mkdir(parents=True)
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album",
            release_date="2024",
            track="1",
            title="Old Title",
        )
        collision_path = tmp_path / "Artist" / "2024 - Album" / "01 - New Title.mp3"
        collision_path.write_bytes(b"\xff\xfb" * 64)

        track = _sample_track(
            mp3,
            title="Old Title",
            album_artist="Artist",
            album="Album",
            release_date="2024",
        )
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path(mp3)
        assert row is not None

        resp = client.patch(
            f"/api/v1/tracks/{row.id}/tags",
            json={"title": "New Title", "overwrite": True},
        )
        assert resp.status_code == 200
        assert collision_path.exists()
        assert not mp3.exists()
        index.close()

    def test_missing_file_updates_title_without_creating_files(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        # KAMP-789: the old path is stale, so there is nothing to retag or move.
        # The title is recorded in the DB; neither old nor new path may appear.
        mp3 = tmp_path / "Artist" / "2024 - Album" / "01 - Old Title.mp3"
        mp3.parent.mkdir(parents=True)
        _make_mp3(mp3, album_artist="Artist", album="Album", title="Old Title")
        track = _sample_track(
            mp3,
            title="Old Title",
            album_artist="Artist",
            album="Album",
            release_date="2024",
        )
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path(mp3)
        assert row is not None
        mp3.unlink()

        resp = client.patch(
            f"/api/v1/tracks/{row.id}/tags", json={"title": "New Title"}
        )

        assert resp.status_code == 200
        assert resp.json()["title"] == "New Title"
        assert not mp3.exists()
        assert not (mp3.parent / "01 - New Title.mp3").exists()
        index.close()

    def test_no_rename_when_path_unchanged(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        """Title edit that doesn't change the rendered path should not move the file."""
        # Use a template that doesn't include title so the path is always the same.
        mp3 = tmp_path / "Artist" / "2024 - Album" / "track.mp3"
        mp3.parent.mkdir(parents=True)
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album",
            release_date="2024",
            track="1",
            title="Old",
        )

        track = _sample_track(
            mp3, title="Old", album_artist="Artist", album="Album", release_date="2024"
        )
        db = LibraryIndex(tmp_path / "db.sqlite")
        db.upsert_track(track)
        app = create_app(
            index=db,
            engine=_mock_engine,
            queue=_mock_queue,
            library_path=tmp_path,
            # Template that omits {title} so any title edit leaves path unchanged.
            config_values={
                "library.path_template": "{album_artist}/{year} - {album}/track.{ext}"
            },
        )
        client = TestClient(app, raise_server_exceptions=False)
        row = db.get_track_by_path(mp3)
        assert row is not None

        resp = client.patch(f"/api/v1/tracks/{row.id}/tags", json={"title": "New"})
        assert resp.status_code == 200
        assert mp3.exists()  # file not moved
        updated = db.get_track_by_path(mp3)
        assert updated is not None
        assert updated.title == "New"
        db.close()

    def test_returns_503_when_library_path_not_configured(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        db = LibraryIndex(tmp_path / "db.sqlite")
        track = _sample_track(tmp_path / "01.mp3")
        db.upsert_track(track)
        app = create_app(index=db, engine=_mock_engine, queue=_mock_queue)
        client = TestClient(app, raise_server_exceptions=False)
        row = db.get_track_by_path(tmp_path / "01.mp3")
        assert row is not None
        resp = client.patch(f"/api/v1/tracks/{row.id}/tags", json={"title": "X"})
        assert resp.status_code == 503
        db.close()

    def test_returns_422_on_invalid_template(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        mp3 = tmp_path / "Artist" / "2024 - Album" / "01 - Old.mp3"
        mp3.parent.mkdir(parents=True)
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album",
            release_date="2024",
            track="1",
            title="Old",
        )
        track = _sample_track(
            mp3, title="Old", album_artist="Artist", album="Album", release_date="2024"
        )
        db = LibraryIndex(tmp_path / "db.sqlite")
        db.upsert_track(track)
        app = create_app(
            index=db,
            engine=_mock_engine,
            queue=_mock_queue,
            library_path=tmp_path,
            config_values={"library.path_template": "{nonexistent_key}"},
        )
        client = TestClient(app, raise_server_exceptions=False)
        row = db.get_track_by_path(mp3)
        assert row is not None
        resp = client.patch(f"/api/v1/tracks/{row.id}/tags", json={"title": "New"})
        assert resp.status_code == 422
        db.close()

    def test_case_only_rename_uses_two_step(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        """Case-only rename uses two-step via temp name and does not 409."""
        mp3 = tmp_path / "Artist" / "2024 - Album" / "01 - Hello.mp3"
        mp3.parent.mkdir(parents=True)
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album",
            release_date="2024",
            track="1",
            title="Hello",
        )
        track = _sample_track(
            mp3,
            title="Hello",
            album_artist="Artist",
            album="Album",
            release_date="2024",
        )
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path(mp3)
        assert row is not None

        resp = client.patch(f"/api/v1/tracks/{row.id}/tags", json={"title": "hello"})
        assert resp.status_code == 200
        assert resp.json()["title"] == "hello"
        # DB updated to new path (case-only change is still a path change in the index).
        new_mp3 = tmp_path / "Artist" / "2024 - Album" / "01 - hello.mp3"
        updated = index.get_track_by_path(new_mp3)
        assert updated is not None
        assert updated.title == "hello"
        index.close()

    def test_on_track_file_moved_callback_is_called(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        mp3 = tmp_path / "Artist" / "2024 - Album" / "01 - Old Title.mp3"
        mp3.parent.mkdir(parents=True)
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album",
            release_date="2024",
            track="1",
            title="Old Title",
        )
        track = _sample_track(
            mp3,
            title="Old Title",
            album_artist="Artist",
            album="Album",
            release_date="2024",
        )
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path(mp3)
        assert row is not None

        calls: list[tuple[Path, Path]] = []
        from fastapi.testclient import TestClient as _TC  # noqa: F401

        # Inject the callback via app.state after client creation.
        client.app.state.on_track_file_moved = lambda old, new: calls.append((old, new))  # type: ignore[union-attr]

        resp = client.patch(
            f"/api/v1/tracks/{row.id}/tags", json={"title": "New Title"}
        )
        assert resp.status_code == 200
        assert len(calls) == 1
        assert (
            calls[0][1] == tmp_path / "Artist" / "2024 - Album" / "01 - New Title.mp3"
        )
        index.close()

    def test_on_track_file_moved_callback_exception_is_swallowed(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        mp3 = tmp_path / "Artist" / "2024 - Album" / "01 - Old Title.mp3"
        mp3.parent.mkdir(parents=True)
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album",
            release_date="2024",
            track="1",
            title="Old Title",
        )
        track = _sample_track(
            mp3,
            title="Old Title",
            album_artist="Artist",
            album="Album",
            release_date="2024",
        )
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path(mp3)
        assert row is not None

        def _bad_callback(old: Path, new: Path) -> None:
            raise RuntimeError("simulated callback failure")

        client.app.state.on_track_file_moved = _bad_callback  # type: ignore[union-attr]

        # Exception in callback must not surface as a 500 — endpoint still succeeds.
        resp = client.patch(
            f"/api/v1/tracks/{row.id}/tags", json={"title": "New Title"}
        )
        assert resp.status_code == 200
        index.close()


# ---------------------------------------------------------------------------
# Album rename with locked tracks
# ---------------------------------------------------------------------------


def _make_album_for_tag_edit(
    tmp_path: Path,
    album_artist: str,
    album: str,
    year: str,
    track_count: int,
) -> list[tuple[Path, Track]]:
    folder = tmp_path / album_artist / f"{year} - {album}"
    folder.mkdir(parents=True)
    result = []
    for i in range(1, track_count + 1):
        title = f"Track {i:02d}"
        mp3 = folder / f"{i:02d} - {title}.mp3"
        _make_mp3(
            mp3,
            album_artist=album_artist,
            album=album,
            release_date=year,
            track=str(i),
            title=title,
        )
        t = _sample_track(
            mp3,
            title=title,
            album_artist=album_artist,
            album=album,
            release_date=year,
            track_number=i,
            mb_recording_id=f"rec-{i}",
        )
        result.append((mp3, t))
    return result


class TestAlbumRenameWithLockedTrack:
    def _client_with_album(
        self,
        tmp_path: Path,
        tracks: list[Track],
        engine: MagicMock,
        queue: MagicMock,
    ) -> tuple[TestClient, LibraryIndex]:
        db = LibraryIndex(tmp_path / "db.sqlite")
        for track in tracks:
            db.upsert_track(track)
        app = create_app(index=db, engine=engine, queue=queue, library_path=tmp_path)
        return TestClient(app, raise_server_exceptions=False), db

    def test_album_rename_defers_locked_track(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        """Locked track is deferred; unlocked tracks move immediately."""
        pairs = _make_album_for_tag_edit(tmp_path, "Artist", "Old Album", "2024", 3)
        track_objects = [t for _, t in pairs]
        client, db = self._client_with_album(
            tmp_path, track_objects, _mock_engine, _mock_queue
        )
        # Lock track 1 (index 0).
        rows = db.tracks_for_album("Artist", "Old Album")
        locked_row = next(r for r in rows if r.track_number == 1)
        _mock_queue.current.return_value = locked_row

        resp = client.patch(
            "/api/v1/albums/tags",
            params={"album_artist": "Artist", "album": "Old Album"},
            json={"album": "New Album"},
        )
        assert resp.status_code == 200
        body = resp.json()
        # 2 unlocked tracks moved immediately.
        assert len(body["moved"]) == 2
        # 1 deferred.
        assert len(body["deferred"]) == 1
        assert body["deferred"][0]["track_id"] == locked_row.id
        # Locked file stays at old path.
        assert pairs[0][0].exists()
        # Deferred op row created.
        ops = db.pending_deferred_ops_for_track(locked_row.id)
        assert len(ops) == 1
        assert ops[0].op_type == "album_retag"
        db.close()

    def test_album_rename_in_place_defers_locked_track(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        """In-place rename (same dir) defers locked track without moving files."""
        # Use a template where the directory doesn't include album/artist so
        # old_album_dir == new_album_dir even when album changes.
        folder = tmp_path / "flat"
        folder.mkdir()
        pairs = []
        for i in range(1, 3):
            title = f"Track {i:02d}"
            mp3 = folder / f"{i:02d} - {title}.mp3"
            _make_mp3(
                mp3,
                album_artist="Artist",
                album="Old Album",
                release_date="2024",
                track=str(i),
                title=title,
            )
            t = _sample_track(
                mp3,
                title=title,
                album_artist="Artist",
                album="Old Album",
                release_date="2024",
                track_number=i,
                mb_recording_id=f"rec-{i}",
            )
            pairs.append((mp3, t))

        db = LibraryIndex(tmp_path / "db.sqlite")
        for _, t in pairs:
            db.upsert_track(t)
        app = create_app(
            index=db,
            engine=_mock_engine,
            queue=_mock_queue,
            library_path=tmp_path,
            config_values={"library.path_template": "flat/{track:02d} - {title}.{ext}"},
        )
        client = TestClient(app, raise_server_exceptions=False)

        rows = db.tracks_for_album("Artist", "Old Album")
        locked_row = next(r for r in rows if r.track_number == 1)
        _mock_queue.current.return_value = locked_row

        resp = client.patch(
            "/api/v1/albums/tags",
            params={"album_artist": "Artist", "album": "Old Album"},
            json={"album": "New Album"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["deferred"]) == 1
        assert body["deferred"][0]["track_id"] == locked_row.id
        # Locked file stays put.
        assert pairs[0][0].exists()
        ops = db.pending_deferred_ops_for_track(locked_row.id)
        assert len(ops) == 1
        import json

        payload = json.loads(ops[0].payload_json)
        assert payload["new_album"] == "New Album"
        db.close()

    def test_album_rename_rewrites_deferred_op_paths(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        """Existing track_retag deferred op path is updated after album rename moves the file."""
        import json as _json

        pairs = _make_album_for_tag_edit(tmp_path, "Artist", "Old Album", "2024", 2)
        track_objects = [t for _, t in pairs]
        client, db = self._client_with_album(
            tmp_path, track_objects, _mock_engine, _mock_queue
        )
        rows = db.tracks_for_album("Artist", "Old Album")
        # Queue a track_retag deferred op for track 2 (unlocked during album rename).
        track2 = next(r for r in rows if r.track_number == 2)
        old_path2 = str(track2.file_path)
        new_path2 = str(track2.file_path.parent / "02 - New Title.mp3")
        op_id = db.queue_deferred_op(
            "track_retag",
            track2.id,
            _json.dumps(
                {
                    "old_path": old_path2,
                    "new_path": new_path2,
                    "title": "New Title",
                    "is_case_only": False,
                }
            ),
        )

        # Lock track 1 only; track 2 will be moved by the album rename.
        lock_row = next(r for r in rows if r.track_number == 1)
        _mock_queue.current.return_value = lock_row

        resp = client.patch(
            "/api/v1/albums/tags",
            params={"album_artist": "Artist", "album": "Old Album"},
            json={"album": "New Album"},
        )
        assert resp.status_code == 200

        # The deferred op for track 2 should have its old_path rewritten to the new location.
        import json

        ops = db.pending_deferred_ops_for_track(track2.id)
        assert len(ops) == 1
        payload = json.loads(ops[0].payload_json)
        assert "New Album" in payload["old_path"]
        db.close()


# ---------------------------------------------------------------------------
# Server endpoint: PATCH /api/v1/tracks/{track_id}/artist (KAMP-582)
# ---------------------------------------------------------------------------


class TestPatchTrackArtistEndpoint:
    def _client_with_track(
        self,
        tmp_path: Path,
        track: Track,
        engine: MagicMock,
        queue: MagicMock,
    ) -> tuple[TestClient, LibraryIndex]:
        db = LibraryIndex(tmp_path / "db.sqlite")
        db.upsert_track(track)
        app = create_app(
            index=db,
            engine=engine,
            queue=queue,
            library_path=tmp_path,
        )
        return TestClient(app, raise_server_exceptions=False), db

    def _local_mp3_track(self, tmp_path: Path) -> tuple[Path, Track]:
        mp3 = tmp_path / "Artist" / "2024 - Album" / "01 - Song.mp3"
        mp3.parent.mkdir(parents=True)
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album",
            release_date="2024",
            track="1",
            title="Song",
        )
        track = _sample_track(
            mp3,
            title="Song",
            artist="Old Guy",
            album_artist="Artist",
            album="Album",
            release_date="2024",
        )
        return mp3, track

    def test_updates_file_and_db_without_move(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        mp3, track = self._local_mp3_track(tmp_path)
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path(mp3)
        assert row is not None

        resp = client.patch(
            f"/api/v1/tracks/{row.id}/artist", json={"artist": "New Guy"}
        )

        assert resp.status_code == 200
        assert resp.json()["artist"] == "New Guy"
        # Tag written, file NOT moved (artist edits are tag-only).
        assert mp3.exists()
        tags = id3.ID3(str(mp3))
        assert str(tags["TPE1"]) == "New Guy"
        updated = index.get_track_by_id(row.id)
        assert updated is not None
        assert updated.artist == "New Guy"
        # Queue snapshot patched so Now Playing/SMTC/scrobbler see the edit.
        _mock_queue.update_track_by_id.assert_called_once()
        index.close()

    def test_returns_404_for_unknown_track(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        mp3, track = self._local_mp3_track(tmp_path)
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        resp = client.patch("/api/v1/tracks/99999/artist", json={"artist": "X"})
        assert resp.status_code == 404
        index.close()

    def test_returns_400_for_remote_track(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        remote = _sample_track(
            Path("bandcamp://S1/1"),
            title="Stream",
            ext="",
            source="bandcamp",
        )
        client, index = self._client_with_track(
            tmp_path, remote, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path("bandcamp://S1/1")
        assert row is not None

        resp = client.patch(f"/api/v1/tracks/{row.id}/artist", json={"artist": "X"})
        assert resp.status_code == 400
        index.close()

    def test_returns_500_and_keeps_db_when_file_write_fails(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        mp3, track = self._local_mp3_track(tmp_path)
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path(mp3)
        assert row is not None

        with patch(
            "kamp_core.library.write_artist_to_file",
            side_effect=OSError("permission denied"),
        ):
            resp = client.patch(
                f"/api/v1/tracks/{row.id}/artist", json={"artist": "New Guy"}
            )

        assert resp.status_code == 500
        # File write failed before the DB update: canonical artist unchanged.
        unchanged = index.get_track_by_id(row.id)
        assert unchanged is not None
        assert unchanged.artist == "Old Guy"
        index.close()

    def test_missing_file_skips_write_but_updates_db(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        # KAMP-789: file renamed outside Kamp. The writer must not recreate it.
        mp3, track = self._local_mp3_track(tmp_path)
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path(mp3)
        assert row is not None
        mp3.unlink()

        resp = client.patch(
            f"/api/v1/tracks/{row.id}/artist", json={"artist": "New Guy"}
        )

        assert resp.status_code == 200
        assert not mp3.exists()
        updated = index.get_track_by_id(row.id)
        assert updated is not None
        assert updated.artist == "New Guy"
        index.close()

    def test_defers_file_write_when_track_is_playing(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        mp3, track = self._local_mp3_track(tmp_path)
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path(mp3)
        assert row is not None
        _mock_queue.current.return_value = row

        resp = client.patch(
            f"/api/v1/tracks/{row.id}/artist", json={"artist": "New Guy"}
        )

        assert resp.status_code == 202
        assert resp.json()["deferred"] is True
        # DB (and thus UI) updates immediately; only the file write defers.
        updated = index.get_track_by_id(row.id)
        assert updated is not None
        assert updated.artist == "New Guy"
        # File untouched while the track is locked (fixture writes no TPE1).
        tags = id3.ID3(str(mp3))
        assert "TPE1" not in tags
        ops = index.pending_deferred_ops_for_track(row.id)
        assert len(ops) == 1
        assert ops[0].op_type == "track_artist_retag"
        index.close()

    def test_title_edit_preserves_pending_artist_op(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        """The mirror of the merge below: queue_deferred_op is INSERT OR REPLACE
        on UNIQUE(track_id), so a title edit after an artist edit on a PLAYING
        track would silently drop the pending artist write (KAMP-583)."""
        import json as _json

        mp3, track = self._local_mp3_track(tmp_path)
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path(mp3)
        assert row is not None
        _mock_queue.current.return_value = row

        # Artist first this time, then title — the reverse of the Apply order.
        resp1 = client.patch(
            f"/api/v1/tracks/{row.id}/artist", json={"artist": "New Guy"}
        )
        assert resp1.status_code == 202
        resp2 = client.patch(
            f"/api/v1/tracks/{row.id}/tags", json={"title": "New Song"}
        )
        assert resp2.status_code == 202

        ops = index.pending_deferred_ops_for_track(row.id)
        assert len(ops) == 1
        assert ops[0].op_type == "track_retag"
        payload = _json.loads(ops[0].payload_json)
        assert payload["title"] == "New Song"
        assert payload["artist"] == "New Guy"
        index.close()

    def test_augments_pending_retag_op_instead_of_replacing(
        self, tmp_path: Path, _mock_engine: MagicMock, _mock_queue: MagicMock
    ) -> None:
        """UNIQUE(track_id) on deferred_ops means a naive second op would REPLACE
        a pending title rename — the artist edit must merge into it instead."""
        import json as _json

        mp3, track = self._local_mp3_track(tmp_path)
        client, index = self._client_with_track(
            tmp_path, track, _mock_engine, _mock_queue
        )
        row = index.get_track_by_path(mp3)
        assert row is not None
        _mock_queue.current.return_value = row

        # A title edit on the playing track queues a track_retag op.
        resp1 = client.patch(
            f"/api/v1/tracks/{row.id}/tags", json={"title": "New Song"}
        )
        assert resp1.status_code == 202
        # An artist edit on the same playing track must not clobber it.
        resp2 = client.patch(
            f"/api/v1/tracks/{row.id}/artist", json={"artist": "New Guy"}
        )
        assert resp2.status_code == 202

        ops = index.pending_deferred_ops_for_track(row.id)
        assert len(ops) == 1
        assert ops[0].op_type == "track_retag"
        payload = _json.loads(ops[0].payload_json)
        assert payload["title"] == "New Song"
        assert payload["artist"] == "New Guy"
        index.close()
