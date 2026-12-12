"""KAMP-826: a queued wishlist album that gets bought points at the owned album.

The queue holds ``Track`` snapshots for the session (KAMP-790). KAMP-812's
promotion gives a bought wishlist album's tracks an ``album_id`` (and the owned
album's names) in the DB, but the snapshots still carried ``album_id`` NULL, so
"Go to Album" opened a single-track card and the transport's title link did
nothing. The serializers now read a track's album link from the DB, as they
already did its sources. These drive the real app over a real index and queue,
with only the engine mocked.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from kamp_core.library import LibraryIndex, Track
from kamp_core.playback import PlaybackQueue, PlaybackState
from kamp_core.server import create_app

SID = "9088"  # the purchase's sale_item_id
TID = "88"  # the release's tralbum_id


@pytest.fixture
def index(tmp_path: Path) -> Iterator[LibraryIndex]:
    idx = LibraryIndex(tmp_path / "library.db")
    yield idx
    idx.close()


def _owned_page() -> list[Track]:
    """The bought album as the stream sync builds it, under its owned title."""
    return [
        Track(
            file_path=Path(f"bandcamp://{SID}/{i}"),
            title=f"Owned {i}",
            artist="The Band",
            album_artist="The Band",
            album="The Record (Deluxe)",
            release_date="2026-01-01",
            track_number=i,
            disc_number=1,
            ext="mp3",
            embedded_art=False,
            mb_release_id="",
            mb_recording_id="",
            source="bandcamp",
            date_added=time.time(),
            is_available=True,
            duration=180.0,
        )
        for i in (1, 2, 3)
    ]


class _World:
    """A wishlist album in the queue, played from its wishlist shape."""

    def __init__(self, index: LibraryIndex) -> None:
        self.index = index
        index.upsert_wishlist_items(
            [
                {
                    "tralbum_id": TID,
                    "tralbum_type": "a",
                    "band_name": "The Band",
                    "item_title": "The Record",
                    "item_url": "https://theband.bandcamp.com/album/the-record",
                }
            ],
            walked_at=100.0,
        )
        item = index.wishlist_item(TID, "a")
        assert item is not None
        self.ids = index.materialize_wishlist_tracks(
            item,
            [
                {
                    "position": p,
                    "track_num": p,
                    "title": f"Wish {p}",
                    "status": "playable",
                    "stream_url": f"https://t4.bcbits.com/s/{p}?ts=4102444800",
                    "stream_url_expires_at": 4102444800.0 + 86400,
                }
                for p in (1, 2, 3)
            ],
        )
        snapshots = [index.get_track_by_id(i) for i in self.ids]
        assert all(t is not None for t in snapshots)
        self.queue = PlaybackQueue()
        self.queue.load([t for t in snapshots if t is not None], start_index=0)
        engine = MagicMock()
        engine.state = PlaybackState()  # the snapshot compares its numbers
        engine.current_position.return_value = 0.0
        self.client = TestClient(
            create_app(library_path=None, index=index, engine=engine, queue=self.queue)
        )

    def buy(self) -> None:
        """What the stream sync does for the new sale item (KAMP-812)."""
        self.index.upsert_collection_item(
            SID,
            mode="remote",
            band_name="The Band",
            item_title="The Record (Deluxe)",
            album_url="https://theband.bandcamp.com/album/the-record",
            tralbum_id=TID,
        )
        self.index.promote_wishlist_tracks(SID, TID, "a", time.time())
        self.index.upsert_many(_owned_page())

    def owned_album_id(self) -> int:
        row = self.index._conn.execute(
            "SELECT id FROM albums WHERE album = 'The Record (Deluxe)'"
        ).fetchone()
        assert row is not None, "the sync made no album row"
        return int(row["id"])


@pytest.fixture
def world(index: LibraryIndex) -> _World:
    return _World(index)


def _queue(world: _World) -> list[dict[str, Any]]:
    return list(world.client.get("/api/v1/player/queue").json()["tracks"])


def test_before_the_purchase_the_queue_shows_the_wishlist_shape(
    world: _World,
) -> None:
    """The positive control: these tracks start with no album."""
    tracks = _queue(world)
    assert [t["album_id"] for t in tracks] == [None, None, None]
    assert all(
        t["sources"][0]["uri"].startswith("bandcamp://wishlist/") for t in tracks
    )


def test_the_queue_carries_the_owned_album_after_the_purchase(world: _World) -> None:
    world.buy()
    album_id = world.owned_album_id()
    tracks = _queue(world)
    assert [t["id"] for t in tracks] == world.ids  # the same tracks, not twins
    assert [t["album_id"] for t in tracks] == [album_id] * 3
    assert {t["canonical_album"] for t in tracks} == {"The Record (Deluxe)"}
    # The tag fields the transport matches on follow the DB too.
    assert {t["album"] for t in tracks} == {"The Record (Deluxe)"}


def test_the_player_state_carries_the_owned_album_after_the_purchase(
    world: _World,
) -> None:
    """The transport's title link reads current_track from the state frames."""
    world.buy()
    album_id = world.owned_album_id()
    state = world.client.get("/api/v1/player/state").json()
    assert state["current_track"]["album_id"] == album_id
    assert state["current_track"]["album"] == "The Record (Deluxe)"
    assert state["next_track"]["album_id"] == album_id


def test_a_restore_stub_still_serializes(world: _World) -> None:
    """An id-0 stub has no DB row to read, and keeps its own fields."""
    stub = Track(
        file_path=Path("/gone.mp3"),
        title="Gone",
        artist="A",
        album_artist="A",
        album="Lost",
        release_date="",
        track_number=1,
        disc_number=1,
        ext="mp3",
        embedded_art=False,
        mb_release_id="",
        mb_recording_id="",
    )
    world.queue.load([stub], start_index=0)
    tracks = _queue(world)
    assert tracks[0]["album"] == "Lost"
    assert tracks[0]["album_id"] is None
