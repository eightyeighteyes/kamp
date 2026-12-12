"""KAMP-812: a wishlisted album that gets bought becomes one owned album.

KAMP-804's probe showed the naive order forks: the stream sync upserts the
owned URIs, and the materialized wishlist tracks sit beside them with their
play counts. Promoting the wishlist tracks onto the owned URIs first makes the
upsert update them in place. Every test syncs twice, because the sync does:
a one-pass test can't see a second-pass fork (the KAMP-759 lesson).
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from kamp_core.library import LibraryIndex, Track

SID = "9088"  # the purchase's sale_item_id
TID = "88"  # the release's tralbum_id
MATERIALIZED = time.time() - 30 * 86400
PURCHASED = time.time() - 86400


def _owned_page(n: int = 3) -> list[Track]:
    """Tracks as fetch_album_tracks builds them for the bought album."""
    return [
        Track(
            file_path=Path(f"bandcamp://{SID}/{i}"),
            title=f"Owned {i}",
            artist="The Band",
            album_artist="The Band",
            album="The Record",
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
        for i in range(1, n + 1)
    ]


@pytest.fixture
def index(tmp_path: Path) -> Iterator[LibraryIndex]:
    idx = LibraryIndex(tmp_path / "library.db")
    yield idx
    idx.close()


@pytest.fixture
def wished(index: LibraryIndex) -> dict[str, object]:
    """A played wishlist album with a track in a playlist, materialized a month ago."""
    ids = index.materialize_wishlist_tracks(
        {
            "tralbum_id": TID,
            "tralbum_type": "a",
            "band_name": "The Band",
            "item_title": "The Record",
        },
        [
            {
                "position": p,
                "track_num": p,
                "title": f"Wish {p}",
                "duration": 180.0,
                "status": "playable",
                "stream_url": f"https://t4.bcbits.com/s/{p}?ts=1",
                "stream_url_expires_at": 1.0,
            }
            for p in range(1, 4)
        ],
    )
    marks = ",".join("?" * len(ids))
    index._conn.execute(
        f"UPDATE tracks SET date_added = ? WHERE id IN ({marks})", (MATERIALIZED, *ids)
    )
    index._conn.commit()
    first = index.get_track_by_id(ids[0])
    assert first is not None
    index.record_played(first.file_path)
    pl = index.create_playlist("Mine")["id"]
    second = index.get_track_by_id(ids[1])
    assert second is not None
    index.add_track_to_playlist(pl, str(second.file_path))
    return {"ids": ids, "playlist": pl}


def _buy(index: LibraryIndex) -> None:
    index.upsert_collection_item(
        SID,
        mode="remote",
        band_name="The Band",
        item_title="The Record",
        album_url="https://theband.bandcamp.com/album/the-record",
        tralbum_id=TID,
    )


def _sync(index: LibraryIndex, *, promote: bool = True) -> None:
    """What sync_collection_stream does for the new sale item, twice."""
    for _ in range(2):
        if promote:
            index.promote_wishlist_tracks(SID, TID, "a", PURCHASED)
        index.update_remote_track_date_added(SID, PURCHASED)
        index.upsert_many(_owned_page())


def _album_rows(index: LibraryIndex) -> int:
    return int(
        index._conn.execute(
            "SELECT COUNT(*) FROM albums WHERE album = 'The Record'"
        ).fetchone()[0]
    )


def _track_ids(index: LibraryIndex) -> list[int]:
    return [int(r[0]) for r in index._conn.execute("SELECT id FROM tracks ORDER BY id")]


def test_without_promotion_the_purchase_forks(
    index: LibraryIndex, wished: dict[str, object]
) -> None:
    """The positive control: the bug this ticket fixes."""
    _buy(index)
    _sync(index, promote=False)
    assert len(_track_ids(index)) == 6


def test_a_purchase_keeps_the_wishlist_track_ids(
    index: LibraryIndex, wished: dict[str, object]
) -> None:
    ids = wished["ids"]
    _buy(index)
    _sync(index)
    assert _track_ids(index) == ids
    assert _album_rows(index) == 1
    tracks = [index.get_track_by_id(i) for i in ids]  # type: ignore[union-attr]
    assert all(t is not None and t.album_id for t in tracks)
    # The owned page's names win (KAMP-804 Purchase transition, step 5).
    assert [t.title for t in tracks if t] == ["Owned 1", "Owned 2", "Owned 3"]


def test_plays_and_playlist_entries_survive(
    index: LibraryIndex, wished: dict[str, object]
) -> None:
    ids = wished["ids"]
    _buy(index)
    _sync(index)
    first = index.get_track_by_id(ids[0])  # type: ignore[index]
    assert first is not None and first.play_count == 1
    entries = index.get_playlist_tracks(wished["playlist"])  # type: ignore[arg-type]
    assert [e["id"] for e in entries] == [ids[1]]  # type: ignore[index]


def test_they_are_owned_tracks_now(
    index: LibraryIndex, wished: dict[str, object]
) -> None:
    ids = wished["ids"]
    _buy(index)
    _sync(index)
    flags = [
        r[0]
        for r in index._conn.execute(
            "SELECT is_wishlist FROM tracks_with_stats ORDER BY id"
        )
    ]
    assert flags == [0, 0, 0]
    left = index._conn.execute(
        "SELECT COUNT(*) FROM track_sources WHERE provider = 'bandcamp_wishlist'"
    ).fetchone()[0]
    assert left == 0
    first = index.get_track_by_id(ids[0])  # type: ignore[index]
    assert first is not None and first.sale_item_id == SID


def test_the_album_is_dated_by_the_purchase_not_the_first_play(
    index: LibraryIndex, wished: dict[str, object]
) -> None:
    """update_remote_track_date_added is MIN-wins, so without the reset the
    album would sort by the date it was first played (the probe's finding)."""
    _buy(index)
    _sync(index)
    row = index._conn.execute(
        "SELECT date_added FROM albums WHERE album = 'The Record'"
    ).fetchone()
    assert row[0] == pytest.approx(PURCHASED)


def test_a_prune_before_the_sync_still_hands_off(
    index: LibraryIndex, wished: dict[str, object]
) -> None:
    """The walk can see the purchase (and prune the row) before the sync
    runs. KAMP-810's retire skips an owned release, so the tracks survive."""
    ids = wished["ids"]
    index.upsert_wishlist_items(
        [{"tralbum_id": TID, "tralbum_type": "a", "item_url": "https://x"}],
        walked_at=1.0,
    )
    _buy(index)
    index.prune_wishlist(before=2.0)
    _sync(index)
    assert _track_ids(index) == ids


def test_a_single_track_purchase_does_not_take_an_albums_tracks(
    index: LibraryIndex, wished: dict[str, object]
) -> None:
    """An album and a track can share a tralbum_id number (KAMP-666)."""
    assert index.promote_wishlist_tracks(SID, TID, "t", PURCHASED) == 0


def test_promotion_is_a_no_op_with_nothing_wished(index: LibraryIndex) -> None:
    _buy(index)
    assert index.promote_wishlist_tracks(SID, TID, "a", PURCHASED) == 0


class TestReupgradeHeal:
    """A purchase synced by an older build (no promotion) forked. Opening the
    library on this build merges each pair, keeping the wishlist track's id
    (the queue and playlists point at it) and its stats."""

    def test_a_fork_is_merged_onto_the_wishlist_ids(
        self, index: LibraryIndex, wished: dict[str, object], tmp_path: Path
    ) -> None:
        ids = wished["ids"]
        _buy(index)
        _sync(index, promote=False)  # what the older build did
        assert len(_track_ids(index)) == 6
        assert index.heal_forked_wishlist_purchases() == 3
        assert _track_ids(index) == ids
        assert _album_rows(index) == 1
        first = index.get_track_by_id(ids[0])  # type: ignore[index]
        assert first is not None and first.play_count == 1 and first.album_id
        # Idempotent: a second open finds nothing.
        assert index.heal_forked_wishlist_purchases() == 0

    def test_it_runs_when_the_library_opens(
        self, index: LibraryIndex, wished: dict[str, object], tmp_path: Path
    ) -> None:
        _buy(index)
        _sync(index, promote=False)
        index.close()
        reopened = LibraryIndex(tmp_path / "library.db")
        try:
            assert _track_ids(reopened) == wished["ids"]
        finally:
            reopened.close()
