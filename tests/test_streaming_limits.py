"""KAMP-814: Bandcamp's streaming limit, enforced by Kamp.

Bandcamp's web player counts complete plays and refuses a capped track; the
CDN serves the file to anyone (KAMP-805). Kamp plays through mpv, so it applies
the same rule itself: limits on, not a free download, complete plays >= limit.
A capped track reads as unavailable, which every existing availability filter
already refuses. These tests check the rule, and the two backstops that don't
go through those filters: auto-advance and the gapless lookahead.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from kamp_core.library import LibraryIndex
from kamp_core.playback import PlaybackQueue
from kamp_core.server import resolve_lookahead_uri


@pytest.fixture
def index(tmp_path: Path) -> Iterator[LibraryIndex]:
    idx = LibraryIndex(tmp_path / "library.db")
    yield idx
    idx.close()


def _release(
    index: LibraryIndex, cap: int | None, *, free: tuple[int, ...] = ()
) -> list[int]:
    index.upsert_wishlist_items(
        [
            {
                "tralbum_id": "55",
                "tralbum_type": "a",
                "band_name": "B",
                "item_title": "R",
                "item_url": "https://b.bandcamp.com/album/r",
            }
        ],
        walked_at=100.0,
    )
    if cap is not None:
        index.set_wishlist_play_cap("55", "a", cap)
    item = index.wishlist_item("55", "a")
    assert item is not None
    return index.materialize_wishlist_tracks(
        item,
        [
            {
                "position": p,
                "track_num": p,
                "title": f"T{p}",
                "status": "playable",
                "stream_url": f"https://t4.bcbits.com/s/{p}?ts=4102444800",
                "stream_url_expires_at": 4102444800.0 + 86400,
                "free_download": p in free,
            }
            for p in (1, 2)
        ],
    )


def _play(index: LibraryIndex, track_id: int, times: int) -> None:
    track = index.get_track_by_id(track_id)
    assert track is not None
    for _ in range(times):
        index.record_played(track.file_path)


def _available(index: LibraryIndex, track_id: int) -> bool:
    track = index.get_track_by_id(track_id)
    assert track is not None
    return track.is_available


def test_a_track_is_capped_at_the_limit_not_before(index: LibraryIndex) -> None:
    one, _ = _release(index, 2)
    _play(index, one, 1)
    assert _available(index, one)
    state = index.wishlist_play_state(one)
    # The play that reaches the limit is the nudge: plays + 1 >= limit.
    assert state is not None and state["plays"] + 1 >= state["limit"]
    assert state["capped"] is False
    _play(index, one, 1)
    assert not _available(index, one)
    capped = index.wishlist_play_state(one)
    assert capped is not None and capped["capped"] is True


def test_a_free_download_is_never_capped(index: LibraryIndex) -> None:
    one, _ = _release(index, 1, free=(1,))
    _play(index, one, 5)
    assert _available(index, one)
    assert index.wishlist_play_state(one) is None


@pytest.mark.parametrize("cap", [0, None])
def test_limits_off_or_unknown_never_cap(index: LibraryIndex, cap: int | None) -> None:
    one, _ = _release(index, cap)
    _play(index, one, 5)
    assert _available(index, one)
    assert index.wishlist_play_state(one) is None


def test_the_artist_raising_the_limit_uncaps(index: LibraryIndex) -> None:
    """Read per page fetch, never hard-coded: a raise takes effect next fetch."""
    one, _ = _release(index, 1)
    _play(index, one, 1)
    assert not _available(index, one)
    index.set_wishlist_play_cap("55", "a", 3)
    assert _available(index, one)


def test_a_purchase_ends_the_cap(index: LibraryIndex) -> None:
    one, _ = _release(index, 1)
    _play(index, one, 1)
    index.upsert_collection_item("9055", mode="remote", tralbum_id="55")
    index.promote_wishlist_tracks("9055", "55", "a", None)
    assert _available(index, one)


def test_the_lookahead_never_arms_a_capped_track(index: LibraryIndex) -> None:
    """mpv would play slot 1 gaplessly, past every queue-side check."""
    one, two = _release(index, 1)
    _play(index, two, 1)
    track = index.get_track_by_id(two)
    assert track is not None
    assert resolve_lookahead_uri(track, index, None) is None
    ok = index.get_track_by_id(one)
    assert ok is not None
    assert resolve_lookahead_uri(ok, index, None) is not None


def test_the_album_page_marks_a_capped_track(index: LibraryIndex) -> None:
    """The page from Bandcamp says playable; Kamp's overlay says capped."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from kamp_core.wishlist_api import register_wishlist_routes

    _one, two = _release(index, 1)
    _play(index, two, 1)
    page = {
        "status": "ok",
        "item_url": "https://b.bandcamp.com/album/r",
        "tracks": [
            {"position": p, "track_num": p, "title": f"T{p}", "status": "playable"}
            for p in (1, 2)
        ],
    }
    app = FastAPI()
    register_wishlist_routes(
        app, index=index, broadcast=lambda _e: None, tracks=lambda *_: page
    )
    body = (
        TestClient(app)
        .get("/api/v1/wishlist/tracks", params={"tralbum_id": "55"})
        .json()
    )
    assert [t["status"] for t in body["tracks"]] == ["playable", "capped"]


def test_a_page_fetch_stores_the_cap(index: LibraryIndex) -> None:
    from kamp_daemon.bandcamp import AlbumTrack
    from kamp_daemon.wishlist import WishlistTracklists

    _release(index, None)

    class Source:
        def album_tracklist(self, url: str, **_k: Any) -> list[AlbumTrack]:
            return [AlbumTrack(1, "T1", 1.0, "https://t4/x?ts=1", "playable", 1, 4)]

    WishlistTracklists(index, Source).get("55", "a")
    row = index._conn.execute(
        "SELECT play_cap FROM bandcamp_wishlist WHERE tralbum_id = '55'"
    ).fetchone()
    assert row[0] == 4


def test_auto_advance_skips_a_capped_track(index: LibraryIndex) -> None:
    from kamp_daemon.track_end import make_queue_advance

    one, two = _release(index, 1)
    owned = index.get_track_by_id(one)
    capped_track = index.get_track_by_id(two)
    assert owned is not None and capped_track is not None
    # Queued while still playable; capped since (the snapshot is stale).
    queue = PlaybackQueue()
    queue.load([owned, capped_track])
    _play(index, two, 1)
    engine: Any = MagicMock()
    engine.last_end_reason = "eof"
    advance = make_queue_advance(
        engine=engine, queue=queue, index=index, uri_for=lambda t: "uri"
    )
    advance(False)
    engine.play.assert_not_called()  # nothing playable left: stop
    engine.stop.assert_called_once()
