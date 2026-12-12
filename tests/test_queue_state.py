"""Tests for kamp_daemon.queue_state: queue persistence across restarts.

KAMP-794: a queue that played to its end keeps every track as history, and
must come back that way after a restart. Every test persists through a real
LibraryIndex and restores into a fresh PlaybackQueue, as a restart does.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from kamp_core.library import LibraryIndex, Track
from kamp_core.playback import PlaybackQueue
from kamp_core.server import resolve_playback_uri
from kamp_daemon.queue_state import QueueStateWriter, restore_saved_queue


class _Engine:
    def __init__(self) -> None:
        self.cued: list[tuple[str, float]] = []

    def load_paused(self, uri: str, position: float) -> None:
        self.cued.append((uri, position))


def _track(tmp_path: Path, n: int) -> Track:
    path = tmp_path / f"{n:02d}.mp3"
    path.write_bytes(b"")
    return Track(
        file_path=path,
        title=f"Track {n}",
        artist="Artist",
        album_artist="Artist",
        album="Album",
        release_date="2024",
        track_number=n,
        disc_number=1,
        ext="mp3",
        embedded_art=False,
        mb_release_id="",
        mb_recording_id="",
    )


@pytest.fixture
def index(tmp_path: Path) -> Iterator[LibraryIndex]:
    idx = LibraryIndex(tmp_path / "library.db")
    yield idx
    idx.close()


@pytest.fixture
def tracks(tmp_path: Path, index: LibraryIndex) -> list[Track]:
    out = []
    for n in range(3):
        index.upsert_track(_track(tmp_path, n))
        stored = index.get_track_by_path(tmp_path / f"{n:02d}.mp3")
        assert stored is not None
        out.append(stored)
    return out


def _restart(
    index: LibraryIndex, resolve: Callable[[Track], str] | None = None
) -> tuple[PlaybackQueue, _Engine]:
    queue, engine = PlaybackQueue(), _Engine()
    restore_saved_queue(
        index,
        queue,
        engine,
        resolve=resolve or (lambda t: resolve_playback_uri(t, index, None)),
    )
    return queue, engine


def _ids(queue: PlaybackQueue) -> list[int]:
    return [t.id for t in queue.queue_tracks()[0]]


class TestRestoreFinished:
    def _finish(self, index: LibraryIndex, tracks: list[Track]) -> None:
        q = PlaybackQueue()
        q.load(tracks)
        while q.next() is not None:
            pass
        QueueStateWriter(index, q).tick()

    def test_finished_queue_comes_back_finished(
        self, index: LibraryIndex, tracks: list[Track]
    ) -> None:
        self._finish(index, tracks)
        queue, engine = _restart(index)
        assert _ids(queue) == [t.id for t in tracks]
        assert queue.is_finished
        assert engine.cued == []  # nothing is cued, so nothing can autoplay

    def test_stale_player_state_does_not_resurrect_a_track(
        self, index: LibraryIndex, tracks: list[Track]
    ) -> None:
        # The saver thread can re-save the last track's position after the end
        # of the queue cleared it; a finished queue must still win.
        self._finish(index, tracks)
        index.save_player_state(tracks[2].id, 237.0)
        queue, engine = _restart(index)
        assert queue.is_finished
        assert queue.current() is None
        assert engine.cued == []

    def test_finished_queue_with_a_deleted_track_stays_finished(
        self, index: LibraryIndex, tracks: list[Track]
    ) -> None:
        q = PlaybackQueue()
        q.load(tracks)
        while q.next() is not None:
            pass
        ids, order, pos, shuffle, repeat = q.get_state()
        index.save_queue_state(ids + [99999], order + [3], pos + 1, shuffle, repeat)
        queue, _ = _restart(index)
        assert _ids(queue) == [t.id for t in tracks]
        assert queue.is_finished


class TestRestorePlaying:
    """The existing behaviour, now covered: a mid-queue restart cues the
    current track paused at its saved position."""

    def test_current_track_is_cued_at_its_position(
        self, index: LibraryIndex, tracks: list[Track]
    ) -> None:
        q = PlaybackQueue()
        q.load(tracks, start_index=1)
        QueueStateWriter(index, q).tick()
        index.save_player_state(tracks[1].id, 42.0)
        queue, engine = _restart(index)
        assert queue.current() == tracks[1]
        assert engine.cued == [(tracks[1].playback_uri, 42.0)]

    def test_unfinished_queue_without_player_state_is_not_restored(
        self, index: LibraryIndex, tracks: list[Track]
    ) -> None:
        q = PlaybackQueue()
        q.load(tracks)
        QueueStateWriter(index, q).tick()
        queue, engine = _restart(index)
        assert queue.queue_tracks() == ([], -1)
        assert engine.cued == []

    def test_deleted_current_track_falls_back_to_the_first(
        self, index: LibraryIndex, tracks: list[Track]
    ) -> None:
        index.save_queue_state([tracks[0].id, 99999], [0, 1], 1, False, "off")
        index.save_player_state(99999, 30.0)
        queue, engine = _restart(index)
        assert queue.current() == tracks[0]
        assert engine.cued == [(tracks[0].playback_uri, 30.0)]

    def test_queue_of_only_deleted_tracks_restores_nothing(
        self, index: LibraryIndex, tracks: list[Track]
    ) -> None:
        index.save_queue_state([99998, 99999], [0, 1], 2, False, "off")
        queue, engine = _restart(index)
        assert queue.queue_tracks() == ([], -1)
        assert engine.cued == []

    def test_player_state_alone_restores_a_single_track(
        self, index: LibraryIndex, tracks: list[Track]
    ) -> None:
        index.save_player_state(tracks[2].id, 5.0)
        queue, engine = _restart(index)
        assert queue.current() == tracks[2]
        assert engine.cued == [(tracks[2].playback_uri, 5.0)]

    def test_legacy_bandcamp_path_becomes_an_unreachable_stub(
        self, index: LibraryIndex, tracks: list[Track]
    ) -> None:
        index.save_queue_state([], [], 0, False, "off")
        # save_queue_state only takes ids; write a legacy path row directly.
        index._conn.execute(
            "UPDATE queue_state SET tracks = ?, order_json = ?, pos = 0",
            ('["bandcamp:999/1", %d]' % tracks[0].id, "[0, 1]"),
        )
        index._conn.commit()
        index.save_player_state(tracks[0].id, 0.0)
        queue, _ = _restart(index)
        ordered, _pos = queue.queue_tracks()
        assert len(ordered) == 2
        assert ordered[0].reachable is False


class TestRestoreResolves:
    """KAMP-809: the cued track goes through the playback resolver, so a
    stream whose cached link expired while the app was closed gets a fresh one
    instead of a dead URL mpv cannot open."""

    def _wishlist_track(self, index: LibraryIndex, expires_at: float) -> int:
        item = {
            "tralbum_id": "55",
            "tralbum_type": "a",
            "band_name": "Artist",
            "item_title": "Wish",
        }
        ids = index.materialize_wishlist_tracks(
            item,
            [
                {
                    "position": 1,
                    "track_num": 1,
                    "title": "One",
                    "duration": 100.0,
                    "stream_url": "https://cdn.test/old.mp3",
                    "stream_url_expires_at": expires_at,
                    "status": "playable",
                }
            ],
        )
        return ids[0]

    def test_expired_stream_is_refreshed_on_restore(self, index: LibraryIndex) -> None:
        tid = self._wishlist_track(index, expires_at=time.time() - 10)
        index.save_queue_state([tid], [0], 0, False, "off")
        index.save_player_state(tid, 12.0)
        calls: list[tuple[str, str, int]] = []

        def refresh(t: str, ty: str, pos: int) -> tuple[str, float]:
            calls.append((t, ty, pos))
            return "https://cdn.test/new.mp3", time.time() + 3600

        _, engine = _restart(
            index,
            lambda t: resolve_playback_uri(
                t, index, None, refresh_wishlist_stream=refresh
            ),
        )
        assert calls == [("55", "a", 1)]
        assert engine.cued == [("https://cdn.test/new.mp3", 12.0)]

    def test_single_track_fallback_also_resolves(self, index: LibraryIndex) -> None:
        tid = self._wishlist_track(index, expires_at=time.time() - 10)
        index.save_player_state(tid, 3.0)
        _, engine = _restart(index, lambda t: "resolved:" + str(t.id))
        assert engine.cued == [(f"resolved:{tid}", 3.0)]

    def test_a_failing_resolver_still_restores_the_queue(
        self, index: LibraryIndex, tracks: list[Track]
    ) -> None:
        # Startup must not die on a network error: cue the stored uri instead.
        index.save_queue_state([tracks[0].id], [0], 0, False, "off")
        index.save_player_state(tracks[0].id, 1.0)

        def boom(_t: Track) -> str:
            raise RuntimeError("relay down")

        queue, engine = _restart(index, boom)
        assert queue.current() == tracks[0]
        assert engine.cued == [(tracks[0].playback_uri, 1.0)]


class TestQueueStateWriter:
    def test_unchanged_queue_writes_nothing(
        self, index: LibraryIndex, tracks: list[Track]
    ) -> None:
        q = PlaybackQueue()
        q.load(tracks)
        writer = QueueStateWriter(index, q)
        writer.tick()
        index.clear_queue_state()  # a second write would put it back
        writer.tick()
        assert index.load_queue_state() is None

    def test_edits_to_a_finished_queue_are_saved(
        self, index: LibraryIndex, tracks: list[Track]
    ) -> None:
        q = PlaybackQueue()
        q.load(tracks)
        while q.next() is not None:
            pass
        writer = QueueStateWriter(index, q)
        writer.tick()
        q.clear_remaining(0)
        writer.tick()
        queue, _ = _restart(index)
        assert _ids(queue) == [tracks[0].id]
        assert queue.is_finished

    def test_emptied_queue_clears_the_saved_state(
        self, index: LibraryIndex, tracks: list[Track]
    ) -> None:
        q = PlaybackQueue()
        q.load(tracks)
        while q.next() is not None:
            pass
        writer = QueueStateWriter(index, q)
        writer.tick()
        q.clear()
        writer.tick()
        assert index.load_queue_state() is None
