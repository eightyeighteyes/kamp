"""The persisted Bandcamp wishlist table (KAMP-666).

KAMP-652 walked the wishlist into an in-memory set of album ids with an hour
TTL, so every restart cost a cold nine-page walk — ~37s on a real account —
during which the first crate had no wishlist filtering at all.

Two behaviours carry most of the risk and are tested hardest here:

* **Reads are album-only.** A wishlist holds individual tracks too, and the
  candidate side keys on ids that `normalise_item_id` has stripped to a bare
  numeral. A track id in the exclusion set would shadow an unrelated album.
* **A partial walk must delete nothing.** Pruning is keyed on the walk start
  time, and a row the user wishlisted mid-walk has a NULL `walked_at` that must
  survive rather than read as infinitely stale.
"""

from __future__ import annotations

from pathlib import Path

from kamp_core.library import LibraryIndex
from kamp_core.wishlist_identity import parse_wishlist_uri


def _seed(
    index: LibraryIndex,
    tralbum_id: str,
    *,
    tralbum_type: str = "a",
    walked_at: float | None = 100.0,
    title: str = "An Album",
) -> None:
    index.upsert_wishlist_items(
        [
            {
                "tralbum_id": tralbum_id,
                "tralbum_type": tralbum_type,
                "band_name": "A Band",
                "item_title": title,
                "item_url": f"https://b.bandcamp.com/album/{tralbum_id}",
                "item_art_id": "42",
                "band_id": "7",
                "added": "01 Jan 2025 00:00:00 GMT",
            }
        ],
        walked_at=walked_at,
    )


def test_upsert_then_read_back_album_ids(tmp_path: Path) -> None:
    index = LibraryIndex(tmp_path / "library.db")
    _seed(index, "111")
    _seed(index, "222")
    assert index.wishlist_album_ids() == {"111", "222"}
    index.close()


def test_upsert_writes_a_whole_page_at_once(tmp_path: Path) -> None:
    index = LibraryIndex(tmp_path / "library.db")
    written = index.upsert_wishlist_items(
        [{"tralbum_id": str(n)} for n in range(5)], walked_at=100.0
    )
    assert written == 5
    assert index.wishlist_album_ids() == {"0", "1", "2", "3", "4"}
    index.close()


def test_upsert_drops_rows_with_no_id_and_tolerates_an_empty_page(
    tmp_path: Path,
) -> None:
    """An id-less row would be an exclusion entry that excludes nothing."""
    index = LibraryIndex(tmp_path / "library.db")
    assert index.upsert_wishlist_items([]) == 0
    assert index.upsert_wishlist_items([{"tralbum_id": ""}, {"band_name": "x"}]) == 0
    assert index.wishlist_album_ids() == set()
    index.close()


def test_upsert_defaults_missing_metadata_rather_than_raising(tmp_path: Path) -> None:
    """A sparse row still carries its id, which is the part exclusion needs."""
    index = LibraryIndex(tmp_path / "library.db")
    index.upsert_wishlist_items([{"tralbum_id": "111"}], walked_at=100.0)
    row = index._conn.execute("SELECT * FROM bandcamp_wishlist").fetchone()
    assert row["tralbum_type"] == "a"
    assert row["band_name"] == ""
    assert row["item_title"] == ""
    index.close()


def test_a_wishlisted_track_never_shadows_an_album(tmp_path: Path) -> None:
    """Tracks are stored but excluded from the exclusion set.

    The candidate side compares against ids stripped of their album-/track-
    prefix, so a track id leaking into this set would suppress an unrelated
    album that happens to share the number. Storing both and filtering on read
    is what keeps them distinct.
    """
    index = LibraryIndex(tmp_path / "library.db")
    _seed(index, "555", tralbum_type="a", title="The Album")
    _seed(index, "555", tralbum_type="t", title="A Standalone Track")

    rows = index._conn.execute("SELECT COUNT(*) FROM bandcamp_wishlist").fetchone()[0]
    assert rows == 2  # distinct rows, not one overwriting the other

    # Only the album is offered to the filter.
    assert index.wishlist_album_ids() == {"555"}
    index.close()


def test_upsert_is_idempotent_on_the_composite_key(tmp_path: Path) -> None:
    index = LibraryIndex(tmp_path / "library.db")
    _seed(index, "111", title="First")
    _seed(index, "111", title="Second")
    row = index._conn.execute(
        "SELECT item_title, COUNT(*) AS n FROM bandcamp_wishlist"
    ).fetchone()
    assert row["n"] == 1
    assert row["item_title"] == "Second"
    index.close()


class TestPrune:
    def test_prune_removes_rows_an_older_walk_did_not_see(self, tmp_path: Path) -> None:
        """An album un-wishlisted upstream disappears on the next walk."""
        index = LibraryIndex(tmp_path / "library.db")
        _seed(index, "stale", walked_at=100.0)
        _seed(index, "fresh", walked_at=200.0)

        removed = index.prune_wishlist(before=150.0)

        assert removed == 1
        assert index.wishlist_album_ids() == {"fresh"}
        index.close()

    def test_prune_keeps_a_row_the_user_added_mid_walk(self, tmp_path: Path) -> None:
        """NULL walked_at means "no walk has seen this", not "infinitely old".

        This is why walked_at is nullable rather than NOT NULL DEFAULT 0 like
        bandcamp_collection.added_at — a 0 default would read as stale and the
        prune would silently delete what the user just wishlisted.
        """
        index = LibraryIndex(tmp_path / "library.db")
        _seed(index, "fresh", walked_at=200.0)
        _seed(index, "just-added", walked_at=None)

        removed = index.prune_wishlist(before=150.0)

        assert removed == 0
        assert index.wishlist_album_ids() == {"fresh", "just-added"}
        index.close()

    def test_prune_also_removes_stale_tracks(self, tmp_path: Path) -> None:
        """Tracks are invisible to reads but still have to be pruned."""
        index = LibraryIndex(tmp_path / "library.db")
        _seed(index, "999", tralbum_type="t", walked_at=100.0)

        assert index.prune_wishlist(before=150.0) == 1
        assert (
            index._conn.execute("SELECT COUNT(*) FROM bandcamp_wishlist").fetchone()[0]
            == 0
        )
        index.close()


class TestSingleWrites:
    def test_add_then_remove_one_item(self, tmp_path: Path) -> None:
        """kamp's own wishlist writes land immediately (KAMP-653).

        Without the removal half, an album the user just un-wishlisted stays
        excluded from every crate until the next walk, with nothing to explain
        why.
        """
        index = LibraryIndex(tmp_path / "library.db")
        index.add_wishlist_item("777")
        assert index.wishlist_album_ids() == {"777"}

        index.remove_wishlist_item("777")
        assert index.wishlist_album_ids() == set()
        index.close()

    def test_add_leaves_walked_at_null(self, tmp_path: Path) -> None:
        """So an in-flight walk's prune cannot delete it."""
        index = LibraryIndex(tmp_path / "library.db")
        index.add_wishlist_item("777")
        walked_at = index._conn.execute(
            "SELECT walked_at FROM bandcamp_wishlist"
        ).fetchone()["walked_at"]
        assert walked_at is None
        index.close()

    def test_add_does_not_clobber_a_walked_row(self, tmp_path: Path) -> None:
        """Re-adding something the walk already knows keeps its metadata."""
        index = LibraryIndex(tmp_path / "library.db")
        _seed(index, "777", title="Real Title", walked_at=100.0)
        index.add_wishlist_item("777")
        row = index._conn.execute("SELECT item_title FROM bandcamp_wishlist").fetchone()
        assert row["item_title"] == "Real Title"
        index.close()


class TestWalkTimestamp:
    """Freshness is a settings row, not MAX(walked_at) over the table.

    MAX cannot tell an empty wishlist from a never-walked one, and the decision
    to re-walk is built on exactly that distinction.
    """

    def test_never_walked_reads_as_none(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        assert index.wishlist_walked_at() is None
        index.close()

    def test_a_walk_of_an_empty_wishlist_is_still_a_walk(self, tmp_path: Path) -> None:
        """The case MAX(walked_at) gets wrong: no rows, but walked."""
        index = LibraryIndex(tmp_path / "library.db")
        index.set_wishlist_walked_at(1000.0)
        assert index.wishlist_walked_at() == 1000.0
        assert index.wishlist_album_ids() == set()
        index.close()

    def test_a_corrupt_value_reads_as_never_walked_rather_than_raising(
        self, tmp_path: Path
    ) -> None:
        """settings.value is TEXT NOT NULL. A hand-edited or half-written value
        must not take the daemon down at startup; the worst it may cost is one
        extra walk."""
        index = LibraryIndex(tmp_path / "library.db")
        index.set_setting("bandcamp.wishlist_walked_at", "not-a-number")
        assert index.wishlist_walked_at() is None
        index.close()


class TestClear:
    """Disconnect must not leave one account's wishlist visible to the next."""

    def test_clear_empties_the_table(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        _seed(index, "111")
        _seed(index, "222", tralbum_type="t")

        index.clear_wishlist()

        assert (
            index._conn.execute("SELECT COUNT(*) FROM bandcamp_wishlist").fetchone()[0]
            == 0
        )
        index.close()

    def test_clear_also_drops_the_walk_timestamp(self, tmp_path: Path) -> None:
        """Rows and freshness are one piece of state, so one method owns both.

        Clearing only the rows leaves the next account reading "walked
        recently", skipping its walk, and filtering on an empty table for the
        rest of the TTL.
        """
        index = LibraryIndex(tmp_path / "library.db")
        _seed(index, "111")
        index.set_wishlist_walked_at(1000.0)

        index.clear_wishlist()

        assert index.wishlist_walked_at() is None
        index.close()


class TestWishlistItemsForDisplay:
    """The read behind GET /api/v1/wishlist (KAMP-806).

    Until KAMP-806 the table had exactly one reader, the album-id set for crate
    exclusion. Display needs every column, both types, newest first -- and it
    must not show what the user has since bought.
    """

    def _row(
        self, tralbum_id: str, added: str, *, tralbum_type: str = "a"
    ) -> dict[str, str]:
        return {
            "tralbum_id": tralbum_id,
            "tralbum_type": tralbum_type,
            "band_name": f"Band {tralbum_id}",
            "item_title": f"Title {tralbum_id}",
            "item_url": f"https://b.bandcamp.com/album/{tralbum_id}",
            "item_art_id": f"9{tralbum_id}",
            "band_id": "7",
            "added": added,
        }

    def test_each_row_carries_its_releases_listening(self, tmp_path: Path) -> None:
        """KAMP-819: plays and last play, summed over the release's materialized
        tracks, for the Most Played / Last Played sorts."""
        index = LibraryIndex(tmp_path / "library.db")
        index.upsert_wishlist_items(
            [
                self._row("1", "01 Feb 2026 10:00:00 GMT"),
                self._row("2", "02 Feb 2026 10:00:00 GMT"),
            ],
            walked_at=1.0,
        )
        ids = index.materialize_wishlist_tracks(
            {"tralbum_id": "1", "tralbum_type": "a"}, _album_tracks()
        )
        for i in (ids[0], ids[0], ids[2]):
            track = index.get_track_by_id(i)
            assert track is not None
            index.record_track_started(track.file_path)
            index.record_played(track.file_path)
        rows = {r["tralbum_id"]: r for r in index.wishlist_items()}
        index.close()
        assert rows["1"]["play_count"] == 3
        assert rows["1"]["last_played_at"] is not None
        # Never played: zero plays and no last play, so it sorts after.
        assert rows["2"]["play_count"] == 0 and rows["2"]["last_played_at"] is None

    def test_rows_come_back_newest_added_first(self, tmp_path: Path) -> None:
        """`added` is Bandcamp's RFC 2822 string, which does not sort as text:
        "01 Feb" < "15 Jan" lexically. The order has to come from the date."""
        index = LibraryIndex(tmp_path / "library.db")
        index.upsert_wishlist_items(
            [
                self._row("1", "15 Jan 2026 10:00:00 GMT"),
                self._row("2", "01 Feb 2026 10:00:00 GMT"),
                self._row("3", "20 Dec 2025 10:00:00 GMT"),
            ],
            walked_at=100.0,
        )
        items = index.wishlist_items()
        assert [i["tralbum_id"] for i in items] == ["2", "1", "3"]
        assert items[0]["added_at"] > items[1]["added_at"]
        index.close()

    def test_every_display_column_and_the_type_are_returned(
        self, tmp_path: Path
    ) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        index.upsert_wishlist_items(
            [self._row("5", "01 Feb 2026 10:00:00 GMT", tralbum_type="t")],
            walked_at=100.0,
        )
        (item,) = index.wishlist_items()
        assert item["tralbum_type"] == "t"
        assert item["band_name"] == "Band 5"
        assert item["item_title"] == "Title 5"
        assert item["item_url"] == "https://b.bandcamp.com/album/5"
        assert item["item_art_id"] == "95"
        index.close()

    def test_an_owned_release_is_hidden(self, tmp_path: Path) -> None:
        """A purchase disappears the moment the sync writes it, with no walk.

        Filtered at read time rather than deleted: the walk would put the row
        straight back if Bandcamp keeps bought items on the wishlist.
        """
        index = LibraryIndex(tmp_path / "library.db")
        index.upsert_wishlist_items(
            [
                self._row("1", "15 Jan 2026 10:00:00 GMT"),
                self._row("2", "01 Feb 2026 10:00:00 GMT"),
            ],
            walked_at=100.0,
        )
        index.upsert_collection_item("900", mode="remote", tralbum_id="2")
        assert [i["tralbum_id"] for i in index.wishlist_items()] == ["1"]
        # Hidden, not deleted.
        assert index.wishlist_album_ids() == {"1", "2"}
        index.close()

    def test_a_collection_row_with_no_tralbum_id_hides_nothing(
        self, tmp_path: Path
    ) -> None:
        """Two real collection rows carry an empty tralbum_id; an empty string
        must never be treated as a match."""
        index = LibraryIndex(tmp_path / "library.db")
        index.upsert_wishlist_items(
            [self._row("1", "15 Jan 2026 10:00:00 GMT")], walked_at=100.0
        )
        index.upsert_collection_item("900", mode="remote", tralbum_id="")
        assert [i["tralbum_id"] for i in index.wishlist_items()] == ["1"]
        index.close()

    def test_an_unparseable_date_sorts_last_rather_than_raising(
        self, tmp_path: Path
    ) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        index.upsert_wishlist_items(
            [
                self._row("1", "not a date"),
                self._row("2", "01 Feb 2026 10:00:00 GMT"),
            ],
            walked_at=100.0,
        )
        items = index.wishlist_items()
        assert [i["tralbum_id"] for i in items] == ["2", "1"]
        assert items[1]["added_at"] is None
        index.close()

    def test_kamps_own_add_carries_metadata_and_sorts_as_newest(
        self, tmp_path: Path
    ) -> None:
        """An add made from the Crate lands before any walk has seen it. With
        an id-only row the Wishlist view would show a blank card until the next
        walk."""
        index = LibraryIndex(tmp_path / "library.db")
        index.upsert_wishlist_items(
            [self._row("1", "01 Feb 2026 10:00:00 GMT")], walked_at=100.0
        )
        index.add_wishlist_item(
            "2",
            "a",
            band_name="Crate Band",
            item_title="Crate Title",
            item_url="https://c.bandcamp.com/album/x",
            item_art_id="77",
        )
        items = index.wishlist_items()
        assert items[0]["tralbum_id"] == "2"
        assert items[0]["band_name"] == "Crate Band"
        assert items[0]["item_art_id"] == "77"
        assert items[0]["added_at"] is not None
        index.close()

    def test_kamps_own_add_never_blanks_what_a_walk_knows(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        index.upsert_wishlist_items(
            [self._row("1", "01 Feb 2026 10:00:00 GMT")], walked_at=100.0
        )
        index.add_wishlist_item("1", "a")
        (item,) = index.wishlist_items()
        assert item["band_name"] == "Band 1"
        index.close()


class TestWishlistItemLookup:
    """One row by its (id, type) pair, for the album page (KAMP-808)."""

    def test_reads_one_row_with_its_walk_stamp(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        _seed(index, "5", walked_at=123.0)
        item = index.wishlist_item("5", "a")
        assert item is not None
        assert item["item_url"] == "https://b.bandcamp.com/album/5"
        assert item["walked_at"] == 123.0
        index.close()

    def test_the_type_is_part_of_the_identity(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        _seed(index, "5", tralbum_type="t")
        assert index.wishlist_item("5", "a") is None
        assert index.wishlist_item("5", "t") is not None
        index.close()

    def test_an_owned_release_reads_as_absent(self, tmp_path: Path) -> None:
        """The same filter the grid applies: a bought album is not a wishlist
        page, whatever is cached."""
        index = LibraryIndex(tmp_path / "library.db")
        _seed(index, "5")
        index.upsert_collection_item("900", mode="remote", tralbum_id="5")
        assert index.wishlist_item("5", "a") is None
        index.close()

    def test_an_unknown_pair_is_none(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        assert index.wishlist_item("404", "a") is None
        index.close()

    def test_the_resolver_can_still_read_a_just_bought_row(
        self, tmp_path: Path
    ) -> None:
        """A queued wishlist track must keep refreshing after the purchase lands
        and before KAMP-812 promotes it: the album page is the same."""
        index = LibraryIndex(tmp_path / "library.db")
        _seed(index, "5")
        index.upsert_collection_item("900", mode="remote", tralbum_id="5")
        item = index.wishlist_item("5", "a", include_owned=True)
        assert item is not None and item["item_url"].endswith("/5")
        index.close()


def _album_tracks(n: int = 3) -> list[dict[str, object]]:
    return [
        {
            "position": p,
            "track_num": p,
            "title": f"Song {p}",
            "duration": 100.0 + p,
            "status": "playable" if p != 2 else "not_streamable",
            "stream_url": f"https://t4.bcbits.com/s/{p}?ts=1000" if p != 2 else None,
            "stream_url_expires_at": 87400.0 if p != 2 else None,
        }
        for p in range(1, n + 1)
    ]


class TestMaterialize:
    """Wishlist tracks become real rows on play or queue (KAMP-804 model C)."""

    def _row(self) -> dict[str, object]:
        return {
            "tralbum_id": "77",
            "tralbum_type": "a",
            "band_name": "The Band",
            "item_title": "The Record",
        }

    def test_creates_one_track_per_page_position_in_order(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        ids = index.materialize_wishlist_tracks(self._row(), _album_tracks())
        assert len(ids) == 3 and len(set(ids)) == 3
        tracks = [index.get_track_by_id(i) for i in ids]
        assert [t.title for t in tracks if t] == ["Song 1", "Song 2", "Song 3"]
        first = tracks[0]
        assert first is not None
        assert (first.artist, first.album_artist, first.album) == (
            "The Band",
            "The Band",
            "The Record",
        )
        # Through the parser: Path() turns the URI's slashes into backslashes
        # on Windows, which every reader of the URI already tolerates.
        assert parse_wishlist_uri(str(first.file_path)) == ("a", "77", 1)
        assert first.stream_url == "https://t4.bcbits.com/s/1?ts=1000"
        assert first.is_available
        index.close()

    def test_no_albums_row_and_no_album_id(self, tmp_path: Path) -> None:
        """The structural guarantee KAMP-804 chose: album surfaces never see
        a wishlist album, in this build or an older one."""
        index = LibraryIndex(tmp_path / "library.db")
        ids = index.materialize_wishlist_tracks(self._row(), _album_tracks())
        assert index._conn.execute("SELECT COUNT(*) FROM albums").fetchone()[0] == 0
        row = index._conn.execute(
            "SELECT album_id FROM tracks WHERE id = ?", (ids[0],)
        ).fetchone()
        assert row[0] is None
        index.close()

    def test_an_unplayable_track_is_unavailable(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        ids = index.materialize_wishlist_tracks(self._row(), _album_tracks())
        second = index.get_track_by_id(ids[1])
        assert second is not None and not second.is_available
        index.close()

    def test_the_source_carries_the_wishlist_identity(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        ids = index.materialize_wishlist_tracks(self._row(), _album_tracks())
        src = index.preferred_source(ids[0])
        assert src is not None
        assert (src["kind"], src["provider"], src["provider_item_id"]) == (
            "stream",
            "bandcamp_wishlist",
            "a77",
        )
        index.close()

    def test_rematerializing_keeps_ids_sources_and_stats(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        ids = index.materialize_wishlist_tracks(self._row(), _album_tracks())
        index.record_played(index.get_track_by_id(ids[0]).file_path)  # type: ignore[union-attr]
        again = index.materialize_wishlist_tracks(self._row(), _album_tracks())
        assert again == ids
        count = index._conn.execute(
            "SELECT COUNT(*) FROM track_sources WHERE provider = 'bandcamp_wishlist'"
        ).fetchone()[0]
        assert count == 3
        played = index.get_track_by_id(ids[0])
        assert played is not None and played.play_count == 1
        index.close()

    def test_a_rematerialize_refreshes_titles_and_streams(self, tmp_path: Path) -> None:
        index = LibraryIndex(tmp_path / "library.db")
        ids = index.materialize_wishlist_tracks(self._row(), _album_tracks())
        newer = _album_tracks()
        newer[0]["title"] = "Song 1 (Remastered)"
        newer[0]["stream_url"] = "https://t4.bcbits.com/s/1?ts=2000"
        index.materialize_wishlist_tracks(self._row(), newer)
        track = index.get_track_by_id(ids[0])
        assert track is not None
        assert track.title == "Song 1 (Remastered)"
        assert track.stream_url == "https://t4.bcbits.com/s/1?ts=2000"
        index.close()

    def test_wishlist_rows_are_not_indexed_for_search(self, tmp_path: Path) -> None:
        """Materializing writes no FTS row. (A later full FTS rebuild still
        indexes them until KAMP-810.)"""
        index = LibraryIndex(tmp_path / "library.db")
        index.materialize_wishlist_tracks(self._row(), _album_tracks())
        assert index.search("Song") == []
        index.close()
