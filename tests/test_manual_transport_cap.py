"""KAMP-821: no manual transport action starts a track that can't play now.

KAMP-814 refused capped wishlist tracks on the endpoints that build a queue
and in auto-advance, but the endpoints that move within an existing queue
started whatever the queue's snapshot held. A double-click in the queue panel
replayed a capped track. These drive the real app over a real index and queue,
with only the engine mocked.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from kamp_core.library import LibraryIndex, Track
from kamp_core.playback import PlaybackQueue, PlaybackState
from kamp_core.server import create_app


@pytest.fixture
def index(tmp_path: Path) -> Iterator[LibraryIndex]:
    idx = LibraryIndex(tmp_path / "library.db")
    yield idx
    idx.close()


class _World:
    """Three wishlist tracks with a limit of 1; the middle one is capped."""

    def __init__(self, index: LibraryIndex) -> None:
        self.index = index
        index.upsert_wishlist_items(
            [
                {
                    "tralbum_id": "77",
                    "tralbum_type": "a",
                    "band_name": "B",
                    "item_title": "R",
                    "item_url": "https://b.bandcamp.com/album/r",
                }
            ],
            walked_at=100.0,
        )
        index.set_wishlist_play_cap("77", "a", 1)
        item = index.wishlist_item("77", "a")
        assert item is not None
        self.ids = index.materialize_wishlist_tracks(
            item,
            [
                {
                    "position": p,
                    "track_num": p,
                    "title": f"T{p}",
                    "status": "playable",
                    "stream_url": f"https://t4.bcbits.com/s/{p}?ts=4102444800",
                    "stream_url_expires_at": 4102444800.0 + 86400,
                }
                for p in (1, 2, 3)
            ],
        )
        # Snapshots taken while every track was playable, as a queue holds them.
        self.tracks: list[Track] = []
        for i in self.ids:
            t = index.get_track_by_id(i)
            assert t is not None
            self.tracks.append(t)
        self.capped = self.ids[1]
        index.record_played(self.tracks[1].file_path)
        self.queue = PlaybackQueue()
        self.engine = MagicMock()
        # A real state: the snapshot compares its numbers (KAMP-806).
        self.engine.state = PlaybackState()
        self.engine.current_position.return_value = 0.0
        self.client = TestClient(
            create_app(
                library_path=None,
                index=index,
                engine=self.engine,
                queue=self.queue,
            )
        )

    def load(self, start: int, repeat: str = "off") -> None:
        self.queue.load(list(self.tracks), start_index=start)
        self.queue.set_repeat_mode(repeat)  # type: ignore[arg-type]
        self.engine.reset_mock()
        self.engine.current_position.return_value = 0.0

    def played(self) -> list[str]:
        return [str(c.args[0]) for c in self.engine.play.call_args_list]

    def current_id(self) -> Any:
        cur = self.queue.current()
        return cur.id if cur is not None else None


@pytest.fixture
def world(index: LibraryIndex) -> _World:
    return _World(index)


def _plays(world: _World, pos: int) -> bool:
    return any(f"/s/{pos}?" in u for u in world.played())


def test_skip_to_a_capped_track_is_refused_and_changes_nothing(world: _World) -> None:
    world.load(0)
    r = world.client.post("/api/v1/player/queue/skip-to", json={"position": 1})
    assert r.status_code == 409
    assert r.json()["detail"] == "unavailable"
    world.engine.play.assert_not_called()
    assert world.current_id() == world.ids[0]


def test_skip_to_a_playable_track_still_plays(world: _World) -> None:
    world.load(0)
    r = world.client.post("/api/v1/player/queue/skip-to", json={"position": 2})
    assert r.status_code == 200
    assert _plays(world, 3)
    assert world.current_id() == world.ids[2]


def test_next_walks_past_a_capped_track(world: _World) -> None:
    world.load(0)
    world.client.post("/api/v1/player/next")
    assert not _plays(world, 2)
    assert _plays(world, 3)
    assert world.current_id() == world.ids[2]


def test_next_under_repeat_single_never_restarts_a_capped_track(
    world: _World,
) -> None:
    """The cap stopped playback on this track (KAMP-820), and Next under
    repeat single used to restart it: queue.next() returns the same track."""
    world.load(1, repeat="single")
    world.client.post("/api/v1/player/next")
    world.engine.play.assert_not_called()
    world.engine.stop.assert_called_once()
    assert world.current_id() == world.capped


def test_previous_walks_back_past_a_capped_track(world: _World) -> None:
    world.load(2)
    world.client.post("/api/v1/player/prev")
    assert not _plays(world, 2)
    assert _plays(world, 1)
    assert world.current_id() == world.ids[0]


def test_previous_with_only_capped_tracks_behind_stays_put(
    world: _World, index: LibraryIndex
) -> None:
    """Under the restart threshold with nothing playable behind: no-op, and
    the queue still points at the track mpv is playing."""
    index.record_played(world.tracks[0].file_path)  # first capped too
    world.load(2)
    world.client.post("/api/v1/player/prev")
    world.engine.play.assert_not_called()
    assert world.current_id() == world.ids[2]


def test_previous_does_not_restart_a_capped_current_track(world: _World) -> None:
    """Repeat single always restarts; a capped track must not get a new play."""
    world.load(1, repeat="single")
    world.client.post("/api/v1/player/prev")
    world.engine.restart.assert_not_called()
    assert not _plays(world, 2)


def test_resuming_a_finished_queue_skips_a_capped_first_track(
    world: _World, index: LibraryIndex
) -> None:
    index.record_played(world.tracks[0].file_path)  # now the first is capped too
    world.load(2)
    world.queue.next()  # play past the end: finished (KAMP-794)
    assert world.queue.is_finished
    world.client.post("/api/v1/player/resume")
    assert not _plays(world, 1) and not _plays(world, 2)
    assert _plays(world, 3)


def test_play_playlist_never_starts_a_capped_track(
    world: _World, index: LibraryIndex
) -> None:
    pl = index.create_playlist("P")
    for t in world.tracks:
        index.add_track_to_playlist(int(pl["id"]), str(t.file_path))
    r = world.client.post(
        "/api/v1/player/play-playlist",
        json={"playlist_id": pl["id"], "start_index": 2},
    )
    assert r.status_code == 200
    queued = [t.id for t in world.queue._tracks]
    assert world.capped not in queued
    # start_index addresses the playlist as shown: track 3, not whatever
    # slid into slot 2 after the capped one was dropped.
    assert world.current_id() == world.ids[2]
    r = world.client.post(
        "/api/v1/player/play-playlist",
        json={"playlist_id": pl["id"], "start_index": 1},
    )
    assert r.status_code == 409


def test_play_files_start_index_addresses_the_list_as_sent(world: _World) -> None:
    """Dropping an unavailable track mustn't shift which track starts."""
    world.load(0)
    r = world.client.post(
        "/api/v1/player/play-files", json={"ids": world.ids, "start_index": 2}
    )
    assert r.status_code == 200
    assert world.current_id() == world.ids[2]
    r = world.client.post(
        "/api/v1/player/play-files", json={"ids": world.ids, "start_index": 1}
    )
    assert r.status_code == 409


def test_play_by_id_refuses_a_capped_track(world: _World) -> None:
    r = world.client.post(
        "/api/v1/player/play",
        json={"album_artist": "", "album": "", "id": world.capped},
    )
    assert r.status_code == 409
    world.engine.play.assert_not_called()
