"""KAMP-810: wishlist tracks stay out of the surfaces that mean "your library".

Since KAMP-809 a played or queued wishlist release has real ``tracks`` rows
(KAMP-804 model C). Album surfaces never see them, since there is no ``albums``
row. These are the track-level readers that would otherwise treat them as
owned. Every test puts an owned control next to the wishlist track, so a
filter that hides everything can't pass.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from kamp_core.library import Condition, Group, LibraryIndex, MagicCriteria, Track


def _owned(tmp_path: Path) -> Track:
    path = tmp_path / "ownsong.mp3"
    path.write_bytes(b"")
    return Track(
        file_path=path,
        title="Ownsong",
        artist="Harness Band",
        album_artist="Harness Band",
        album="Owned Record",
        release_date="2024",
        track_number=1,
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
def ids(index: LibraryIndex, tmp_path: Path) -> dict[str, int]:
    """One owned local track and one materialized wishlist track, both played."""
    owned = _owned(tmp_path)
    index.upsert_track(owned)
    stored = index.get_track_by_path(owned.file_path)
    assert stored is not None and stored.id is not None
    (wish_id,) = index.materialize_wishlist_tracks(
        {
            "tralbum_id": "55",
            "tralbum_type": "a",
            "band_name": "Harness Band",
            "item_title": "Wished Record",
        },
        [
            {
                "position": 1,
                "track_num": 1,
                "title": "Wishsong",
                "duration": 100.0,
                "status": "playable",
                "stream_url": "https://t4.bcbits.com/s/1?ts=1",
                "stream_url_expires_at": 1.0,
            }
        ],
    )
    wish = index.get_track_by_id(wish_id)
    assert wish is not None
    index.record_played(stored.file_path)
    index.record_played(wish.file_path)
    index.record_played(wish.file_path)  # more plays than the owned track
    return {"owned": stored.id, "wish": wish_id}


def test_the_view_flags_wishlist_only_tracks(
    index: LibraryIndex, ids: dict[str, int]
) -> None:
    rows = {
        r["id"]: r["is_wishlist"]
        for r in index._conn.execute("SELECT id, is_wishlist FROM tracks_with_stats")
    }
    assert rows == {ids["owned"]: 0, ids["wish"]: 1}


def test_a_wishlist_track_has_no_sale_item_id(
    index: LibraryIndex, ids: dict[str, int]
) -> None:
    """The view derived it from provider_item_id whatever the provider, so a
    wishlist track read sale_item_id='a55', which looks like a purchase."""
    wish = index.get_track_by_id(ids["wish"])
    assert wish is not None
    assert not wish.sale_item_id


def test_search_finds_only_owned_tracks_after_an_fts_rebuild(
    index: LibraryIndex, ids: dict[str, int]
) -> None:
    index._rebuild_fts()  # the scanner does this after every scan
    index._conn.commit()
    assert [t.id for t in index.search("Ownsong")] == [ids["owned"]]
    assert index.search("Wishsong") == []
    # A query that matches both returns only the owned one.
    assert [t.id for t in index.search("Harness Band")] == [ids["owned"]]


def test_top_tracks_are_owned_tracks(index: LibraryIndex, ids: dict[str, int]) -> None:
    assert [t.id for t in index.top_tracks(10)] == [ids["owned"]]


def test_the_track_count_is_owned_tracks_but_plays_still_count(
    index: LibraryIndex, ids: dict[str, int]
) -> None:
    stats = index.get_stats()
    assert stats.track_count == 1
    # KAMP-804: wishlist plays count. Total plays includes them.
    assert stats.total_track_plays == 3


def test_an_untitled_wishlist_release_is_not_a_missing_album_card(
    index: LibraryIndex, ids: dict[str, int]
) -> None:
    """Missing-album cards are tracks with an empty album tag and no albums
    row. A wishlist release with no title has exactly that shape."""
    index.materialize_wishlist_tracks(
        {"tralbum_id": "77", "tralbum_type": "t", "band_name": "Someone"},
        [{"position": 1, "track_num": 1, "title": "Untitled", "status": "playable"}],
    )
    # A missing-album card shows the track title in .album.
    assert [a.album for a in index.albums() if a.missing_album] == []


def test_purchase_matchers_ignore_a_wishlist_source_with_the_same_id(
    index: LibraryIndex, ids: dict[str, int]
) -> None:
    """Wishlist ids ('a55') and sale ids (numeric) don't collide today, but by
    convention only. Force a collision: the purchase matchers must still
    ignore the wishlist source (the KAMP-804 overlapping-id-range lesson)."""
    index._conn.execute(
        "UPDATE track_sources SET provider_item_id = '9001' WHERE track_id = ?",
        (ids["wish"],),
    )
    index._conn.commit()
    assert index._tracks_by_sale_item("9001") == {}


def test_smart_playlists_never_match_wishlist_tracks(
    index: LibraryIndex, ids: dict[str, int]
) -> None:
    # "Not a favorite" matches every track, owned or not.
    criteria = MagicCriteria(
        groups=[
            Group(
                conditions=[Condition(field="track.favorite", op="is", value="false")],
                match="all",
                negate=False,
            )
        ],
        match="all",
    )
    pid = index.create_magic_playlist("Everything", criteria)
    assert index.count_magic_criteria(criteria) == 1
    assert [t["id"] for t in index.get_magic_playlist_tracks(pid)] == [ids["owned"]]
