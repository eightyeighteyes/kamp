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


class TestRetireOnPrune:
    """A release that leaves the wishlist: "keep, dim" (the KAMP-804 review).

    Its tracks stop being playable. Any that something still points at (the
    queue, a playlist, a play or a favorite) stay, dimmed, so the reference
    keeps resolving and a re-wishlist revives the same ids. The rest go.
    """

    def _release(self, index: LibraryIndex, tid: str, n: int = 3) -> list[int]:
        index.upsert_wishlist_items(
            [
                {
                    "tralbum_id": tid,
                    "tralbum_type": "a",
                    "band_name": "B",
                    "item_title": f"R{tid}",
                    "item_url": f"https://b.bandcamp.com/album/{tid}",
                }
            ],
            walked_at=100.0,
        )
        item = index.wishlist_item(tid, "a")
        assert item is not None
        return index.materialize_wishlist_tracks(
            item,
            [
                {
                    "position": p,
                    "track_num": p,
                    "title": f"T{p}",
                    "status": "playable",
                    "stream_url": f"https://t4.bcbits.com/s/{p}?ts=1",
                }
                for p in range(1, n + 1)
            ],
        )

    def _available(self, index: LibraryIndex, track_id: int) -> bool | None:
        row = index._conn.execute(
            "SELECT is_available FROM tracks_with_stats WHERE id = ?", (track_id,)
        ).fetchone()
        return None if row is None else bool(row[0])

    def test_unreferenced_tracks_go_and_referenced_ones_stay_dimmed(
        self, index: LibraryIndex
    ) -> None:
        played, listed, loose = self._release(index, "70")
        track = index.get_track_by_id(played)
        assert track is not None
        index.record_played(track.file_path)
        pl = index.create_playlist("Keep")["id"]
        listed_track = index.get_track_by_id(listed)
        assert listed_track is not None
        index.add_track_to_playlist(pl, str(listed_track.file_path))

        # A complete walk that no longer sees release 70.
        assert index.prune_wishlist(before=200.0) == 1

        assert self._available(index, loose) is None  # deleted
        assert self._available(index, played) is False  # kept, dimmed
        assert self._available(index, listed) is False
        # KAMP-811: a kept track loses its cached link too.
        kept = index.get_track_by_id(played)
        assert kept is not None and kept.stream_url is None

    def test_a_queued_track_stays(self, index: LibraryIndex) -> None:
        queued, _, _ = self._release(index, "71")
        index.save_queue_state([queued], [0], 0, False, "off")
        index.prune_wishlist(before=200.0)
        assert self._available(index, queued) is False

    def test_a_release_still_listed_is_untouched(self, index: LibraryIndex) -> None:
        ids = self._release(index, "72")
        index.upsert_wishlist_items(
            [
                {
                    "tralbum_id": "72",
                    "tralbum_type": "a",
                    "item_url": "https://b.bandcamp.com/album/72",
                }
            ],
            walked_at=300.0,
        )
        index.prune_wishlist(before=200.0)
        assert all(self._available(index, i) for i in ids)

    def test_a_bought_release_is_left_for_the_purchase_handoff(
        self, index: LibraryIndex
    ) -> None:
        ids = self._release(index, "73")
        index.upsert_collection_item("9073", mode="remote", tralbum_id="73")
        index.prune_wishlist(before=200.0)
        # KAMP-812 promotes these; retiring them here would strand the queue.
        assert all(self._available(index, i) for i in ids)

    def test_rewishlisting_revives_the_kept_ids(self, index: LibraryIndex) -> None:
        played, _, _ = self._release(index, "74")
        track = index.get_track_by_id(played)
        assert track is not None
        index.record_played(track.file_path)
        index.prune_wishlist(before=200.0)
        assert self._available(index, played) is False
        again = self._release(index, "74")
        assert again[0] == played
        assert self._available(index, played) is True

    def test_playlist_references_count_tracks_and_playlists(
        self, index: LibraryIndex
    ) -> None:
        """KAMP-811's confirm prompt: 'N tracks are in M playlists'."""
        a, b, _ = self._release(index, "76")
        assert index.wishlist_playlist_references("76", "a") == (0, 0)
        p1 = index.create_playlist("One")["id"]
        p2 = index.create_playlist("Two")["id"]
        for pl, tid in ((p1, a), (p1, b), (p2, a)):
            t = index.get_track_by_id(tid)
            assert t is not None
            index.add_track_to_playlist(pl, str(t.file_path))
        assert index.wishlist_playlist_references("76", "a") == (2, 2)
        # The same id as a single track is a different release.
        assert index.wishlist_playlist_references("76", "t") == (0, 0)

    def test_an_unwishlist_in_kamp_retires_too(self, index: LibraryIndex) -> None:
        _, _, loose = self._release(index, "75")
        index.remove_wishlist_item("75", "a")
        assert self._available(index, loose) is None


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
