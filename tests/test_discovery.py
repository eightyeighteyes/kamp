"""Discovery groundwork tests — schema, accessors, profile, ABC (KAMP-645).

Named to sit alongside tests/test_discovery_fixtures.py (KAMP-644), which guards the
captured Bandcamp fixtures rather than this code.

The bias throughout is toward the cases that actually break: FK interactions with an
account reset, the buffered-vs-shown distinction, boundary conditions on the recency
window, and a degenerate empty library. Happy paths are covered incidentally.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from kamp_core.library import _SCHEMA_VERSION, LibraryIndex
from kamp_daemon.discovery import (
    ALBUM_PAGE,
    DISCOVER_API,
    FANCOLLECTION,
    PREVIEW,
    SAVE_REMOTE,
    Candidate,
    DiscoverySource,
    PreviewStream,
    RequestBudget,
    SeedProfile,
    SimpleBudget,
    UnsupportedCapability,
    build_seed_profile,
    crate_budget,
)


@pytest.fixture
def index(tmp_path: Path) -> LibraryIndex:
    idx = LibraryIndex(tmp_path / "library.db")
    yield idx
    idx.close()


def _add_collection_row(
    index: LibraryIndex,
    sale_item_id: str,
    *,
    band_name: str = "Band",
    item_title: str = "Album",
    tralbum_id: str = "",
    album_url: str = "",
    keywords: list[str] | None = None,
    added_at: float = 0.0,
) -> None:
    index._conn.execute(
        "INSERT INTO bandcamp_collection"
        " (sale_item_id, band_name, item_title, tralbum_id, album_url, keywords,"
        "  added_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            sale_item_id,
            band_name,
            item_title,
            tralbum_id,
            album_url,
            json.dumps(keywords) if keywords is not None else None,
            added_at,
        ),
    )
    index._conn.commit()


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


class TestSchema:
    def test_fresh_db_is_current_with_discovery_tables(self, tmp_path: Path) -> None:
        LibraryIndex(tmp_path / "library.db").close()
        conn = sqlite3.connect(str(tmp_path / "library.db"))
        version = conn.execute("SELECT version FROM schema_version").fetchone()[0]
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        conn.close()
        # Tracks _SCHEMA_VERSION rather than pinning a number: this test is
        # about the discovery tables existing, and a pinned version makes every
        # later migration fail here for no reason.
        assert version == _SCHEMA_VERSION
        assert {"discovery_items", "discovery_events"} <= tables

    def test_fresh_db_accepts_a_retraction_without_any_migration(
        self, tmp_path: Path
    ) -> None:
        """_DDL carries the widened CHECK, so a new DB never needs the rebuild."""
        index = LibraryIndex(tmp_path / "library.db")
        try:
            item = index.add_discovery_candidate(
                provider="bandcamp", provider_item_id="1"
            )
            index.record_discovery_event(item, "unwishlisted")
        finally:
            index.close()

    def test_v61_db_migrates_to_v62_and_then_accepts_a_retraction(
        self, tmp_path: Path
    ) -> None:
        """The CHECK on discovery_events.kind cannot be ALTERed, so it is rebuilt.

        Before the rebuild an 'unwishlisted' row is an IntegrityError; after it, the
        same insert is accepted and every pre-existing event is still there with its
        id intact.
        """
        db = tmp_path / "library.db"
        index = LibraryIndex(db)
        item = index.add_discovery_candidate(provider="bandcamp", provider_item_id="1")
        index.record_discovery_event(item, "wishlisted")
        event_id = index._conn.execute("SELECT id FROM discovery_events").fetchone()[
            "id"
        ]

        # Recreate the pre-migration CHECK: _DDL already built the widened one, so
        # a synthetic v61 DB has to be rebuilt back down to it or the test proves
        # nothing about the migration.
        index._conn.executescript(
            "ALTER TABLE discovery_events RENAME TO discovery_events_old;"
            "CREATE TABLE discovery_events ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " item_id INTEGER NOT NULL REFERENCES discovery_items(id) ON DELETE RESTRICT,"
            " provider TEXT NOT NULL DEFAULT 'bandcamp',"
            " provider_item_id TEXT NOT NULL DEFAULT '',"
            " kind TEXT NOT NULL,"
            " at REAL NOT NULL DEFAULT (unixepoch()),"
            " detail TEXT,"
            " CHECK (kind IN ('shown', 'previewed', 'wishlisted', 'url_copied',"
            "                 'dismissed', 'purchased')));"
            "INSERT INTO discovery_events SELECT * FROM discovery_events_old;"
            "DROP TABLE discovery_events_old;"
        )
        index._conn.execute("UPDATE schema_version SET version = 61")
        index._conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            index._conn.execute(
                "INSERT INTO discovery_events (item_id, kind) VALUES (?, 'unwishlisted')",
                (item,),
            )
        index._conn.rollback()
        index.close()

        reopened = LibraryIndex(db)
        try:
            version = reopened._conn.execute(
                "SELECT version FROM schema_version"
            ).fetchone()["version"]
            surviving = reopened._conn.execute(
                "SELECT id, kind FROM discovery_events"
            ).fetchall()
            # The retraction the old CHECK rejected is now accepted.
            reopened.record_discovery_event(item, "unwishlisted")
            state = reopened._conn.execute(
                "SELECT state FROM discovery_items WHERE id = ?", (item,)
            ).fetchone()["state"]
        finally:
            reopened.close()

        # A v61 DB runs the whole remaining ladder, not just v61 -> v62, so this
        # tracks _SCHEMA_VERSION. What the test is really asserting is below:
        # the widened CHECK now accepts the retraction.
        assert version == _SCHEMA_VERSION
        # id copied verbatim -- nothing downstream keys on an event id today, but a
        # renumbering rebuild would be a silent trap for whatever does first.
        assert [(r["id"], r["kind"]) for r in surviving] == [(event_id, "wishlisted")]
        assert state == "fresh"

    def test_v62_rebuild_keeps_the_indexes(self, tmp_path: Path) -> None:
        """DROP TABLE takes its indexes with it; they must be put back."""
        db = tmp_path / "library.db"
        index = LibraryIndex(db)
        index._conn.execute("UPDATE schema_version SET version = 61")
        index._conn.commit()
        index.close()

        reopened = LibraryIndex(db)
        try:
            names = {
                r["name"]
                for r in reopened._conn.execute(
                    "SELECT name FROM sqlite_master"
                    " WHERE type='index' AND tbl_name='discovery_events'"
                )
            }
        finally:
            reopened.close()
        assert {"discovery_events_item_idx", "discovery_events_kind_at_idx"} <= names

    def test_v60_db_migrates_forward_preserving_data(self, tmp_path: Path) -> None:
        db = tmp_path / "library.db"
        index = LibraryIndex(db)
        _add_collection_row(index, "sale-1")
        index._conn.execute("UPDATE schema_version SET version = 60")
        index._conn.commit()
        index.close()

        reopened = LibraryIndex(db)
        try:
            version = reopened._conn.execute(
                "SELECT version FROM schema_version"
            ).fetchone()["version"]
            surviving = reopened._conn.execute(
                "SELECT COUNT(*) AS c FROM bandcamp_collection"
            ).fetchone()["c"]
        finally:
            reopened.close()
        # Against the constant, not a literal: this test is about a v60 DB reaching
        # the current schema with its rows intact, and pinning the number here means
        # every later migration has to come back and edit it.
        assert version == _SCHEMA_VERSION
        assert surviving == 1

    def test_crate_slot_is_unique_but_buffered_rows_are_exempt(
        self, index: LibraryIndex
    ) -> None:
        """Many candidates may sit unshown; two cannot share one crate slot."""
        for n in range(3):
            index.add_discovery_candidate(
                provider="bandcamp", provider_item_id=f"buffered-{n}"
            )

        first = index.add_discovery_candidate(provider="bandcamp", provider_item_id="a")
        second = index.add_discovery_candidate(
            provider="bandcamp", provider_item_id="b"
        )
        index._conn.execute(
            "UPDATE discovery_items SET crate_no = 1, position = 0 WHERE id = ?",
            (first,),
        )
        index._conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            index._conn.execute(
                "UPDATE discovery_items SET crate_no = 1, position = 0 WHERE id = ?",
                (second,),
            )
            index._conn.commit()
        index._conn.rollback()

    def test_crate_no_and_position_must_agree(self, index: LibraryIndex) -> None:
        """A half-promoted row is a bug; the CHECK makes it unrepresentable."""
        item = index.add_discovery_candidate(provider="bandcamp", provider_item_id="x")
        with pytest.raises(sqlite3.IntegrityError):
            index._conn.execute(
                "UPDATE discovery_items SET crate_no = 1 WHERE id = ?", (item,)
            )
            index._conn.commit()
        index._conn.rollback()

    def test_events_cannot_be_orphaned(self, index: LibraryIndex) -> None:
        """ON DELETE RESTRICT keeps the stats ledger from being silently pruned."""
        item = index.add_discovery_candidate(provider="bandcamp", provider_item_id="x")
        index.record_discovery_event(item, "purchased")
        with pytest.raises(sqlite3.IntegrityError):
            index._conn.execute("DELETE FROM discovery_items WHERE id = ?", (item,))
            index._conn.commit()
        index._conn.rollback()

    def test_event_free_buffered_rows_can_be_swept(self, index: LibraryIndex) -> None:
        """The other half of RESTRICT: KAMP-657's TTL sweep must still work."""
        item = index.add_discovery_candidate(provider="bandcamp", provider_item_id="x")
        index._conn.execute("DELETE FROM discovery_items WHERE id = ?", (item,))
        index._conn.commit()
        assert index.discovery_item_id("bandcamp", "x") is None


# ---------------------------------------------------------------------------
# The FK that reintroduces KAMP-528 if it is wrong
# ---------------------------------------------------------------------------


class TestAccountResetWithPurchasedPick:
    def test_clear_bandcamp_collection_survives_a_purchased_discovery_item(
        self, index: LibraryIndex
    ) -> None:
        """An account reset must not crash once a crate pick has been purchased.

        clear_bandcamp_collection() nulls the child FKs it knows about before deleting
        the ledger, because foreign_keys=ON turns a dangling child into an
        IntegrityError -- the crash KAMP-528 fixed. discovery_items is a child it does
        NOT know about, so purchased_sale_item_id is declared ON DELETE SET NULL. If
        that action is ever dropped, this test fails with the original KAMP-528 crash.
        """
        _add_collection_row(index, "sale-1", tralbum_id="777")
        item = index.add_discovery_candidate(
            provider="bandcamp", provider_item_id="777"
        )
        index._conn.execute(
            "UPDATE discovery_items SET purchased_sale_item_id = ?, purchased_at = ?"
            " WHERE id = ?",
            ("sale-1", time.time(), item),
        )
        index._conn.commit()
        index.record_discovery_event(item, "purchased")

        index.clear_bandcamp_collection()

        row = index._conn.execute(
            "SELECT purchased_sale_item_id, state FROM discovery_items WHERE id = ?",
            (item,),
        ).fetchone()
        assert row is not None, "the discovery item must survive an account reset"
        assert row["purchased_sale_item_id"] is None
        # The event ledger is the ground truth for attribution and is untouched.
        assert row["state"] == "purchased"
        assert (
            index._conn.execute(
                "SELECT COUNT(*) AS c FROM discovery_events WHERE kind = 'purchased'"
            ).fetchone()["c"]
            == 1
        )


# ---------------------------------------------------------------------------
# Purchase attribution (KAMP-654)
# ---------------------------------------------------------------------------


class TestPurchaseAttribution:
    """Linking a new bandcamp_collection row back to the crate pick it came from.

    Most of these guard a *silent wrong answer* rather than a crash: attribution
    that fires for an album owned since before kamp existed reads, to the user,
    as the app congratulating itself for their own record collection.
    """

    def _pick(
        self,
        index: LibraryIndex,
        provider_item_id: str = "777",
        *,
        first_seen_at: float = 1000.0,
        crate_no: int | None = 1,
    ) -> int:
        item = index.add_discovery_candidate(
            provider="bandcamp",
            provider_item_id=provider_item_id,
            artist="Artist",
            title="Album",
        )
        index._conn.execute(
            "UPDATE discovery_items SET first_seen_at = ? WHERE id = ?",
            (first_seen_at, item),
        )
        index._conn.commit()
        if crate_no is not None:
            index.place_in_crate(item, crate_no, 0)
        return item

    def _row(self, index: LibraryIndex, item: int) -> Any:
        return index._conn.execute(
            "SELECT purchased_sale_item_id, purchased_at, state"
            " FROM discovery_items WHERE id = ?",
            (item,),
        ).fetchone()

    def _events(self, index: LibraryIndex, kind: str = "purchased") -> list[Any]:
        return index._conn.execute(
            "SELECT item_id, at FROM discovery_events WHERE kind = ? ORDER BY id",
            (kind,),
        ).fetchall()

    # -- the happy path --------------------------------------------------

    def test_a_bought_pick_is_attributed(self, index: LibraryIndex) -> None:
        item = self._pick(index)
        _add_collection_row(index, "sale-1", tralbum_id="777", added_at=2000.0)

        attributed = index.attribute_crate_purchases()

        assert [a["id"] for a in attributed] == [item]
        row = self._row(index, item)
        assert row["purchased_sale_item_id"] == "sale-1"
        assert row["state"] == "purchased"

    def test_the_event_is_back_dated_to_the_sale(self, index: LibraryIndex) -> None:
        """Not the sync time. _state_from_ledger orders by `at`, and KAMP-655 needs
        it to answer how long passed between digging and buying."""
        item = self._pick(index)
        _add_collection_row(index, "sale-1", tralbum_id="777", added_at=2000.0)
        index.attribute_crate_purchases()
        assert self._events(index)[0]["at"] == 2000.0

    def test_a_purchase_outranks_a_wishlist(self, index: LibraryIndex) -> None:
        """The ticket's own AC: wishlisted elsewhere, then bought."""
        item = self._pick(index)
        index.record_discovery_event(item, "wishlisted")
        _add_collection_row(index, "sale-1", tralbum_id="777", added_at=2000.0)
        index.attribute_crate_purchases()
        assert self._row(index, item)["state"] == "purchased"

    # -- idempotency -----------------------------------------------------

    def test_a_second_walk_attributes_nothing(self, index: LibraryIndex) -> None:
        """A full collection walk runs at every app start, so the join re-fires
        constantly and must be a no-op once attributed."""
        self._pick(index)
        _add_collection_row(index, "sale-1", tralbum_id="777", added_at=2000.0)
        assert len(index.attribute_crate_purchases()) == 1
        assert index.attribute_crate_purchases() == []
        assert len(self._events(index)) == 1

    def test_a_crash_before_the_event_cannot_double_count(
        self, index: LibraryIndex
    ) -> None:
        """The ledger is the idempotency key, not purchased_at.

        If the columns were written and the process died before the event, keying
        on purchased_at would either block the item forever or, on the other
        ordering, append a second event and double-count the KAMP-655 stat the
        ledger is supposed to be ground truth for.
        """
        item = self._pick(index)
        _add_collection_row(index, "sale-1", tralbum_id="777", added_at=2000.0)
        # Simulate the half-write: columns set, no event.
        index._conn.execute(
            "UPDATE discovery_items SET purchased_sale_item_id = ?, purchased_at = ?"
            " WHERE id = ?",
            ("sale-1", 2000.0, item),
        )
        index._conn.commit()

        index.attribute_crate_purchases()
        assert len(self._events(index)) == 1

    def test_an_account_reset_re_heals_the_link_without_a_second_event(
        self, index: LibraryIndex
    ) -> None:
        """clear_bandcamp_collection() nulls purchased_sale_item_id and leaves
        purchased_at set. Keying idempotency on purchased_at alone would orphan
        the FK permanently; keying it on the ledger lets the column re-heal."""
        item = self._pick(index)
        _add_collection_row(index, "sale-1", tralbum_id="777", added_at=2000.0)
        index.attribute_crate_purchases()

        index.clear_bandcamp_collection()
        assert self._row(index, item)["purchased_sale_item_id"] is None
        _add_collection_row(index, "sale-1", tralbum_id="777", added_at=2000.0)

        again = index.attribute_crate_purchases()
        assert self._row(index, item)["purchased_sale_item_id"] == "sale-1"
        # Healing a column is not a new purchase.
        assert len(self._events(index)) == 1
        assert again == [], "a re-heal must not be reported as a fresh purchase"

    # -- the guards that stop a false congratulation ---------------------

    def test_an_album_marked_synced_at_first_run_is_never_attributed(
        self, index: LibraryIndex
    ) -> None:
        """added_at == 0 is mark_collection_synced's permanent marker for "you
        already owned this". upsert_collection_item merges added_at with MIN(),
        so once 0 it can never become non-zero -- the test is exact, not a
        heuristic.

        Without this guard, upgrading and syncing would retroactively congratulate
        the user on records they have owned for years, the moment a lazily
        backfilled tralbum_id happened to match.

        first_seen_at is pinned to 0 here **so that this guard is the only thing
        that can reject the row**. In production the added_at >= first_seen_at
        comparison would also catch it, since first_seen_at defaults to
        unixepoch(); with a realistic fixture this test passed even with the guard
        deleted, which is exactly the vacuous test falsification exists to find.
        The guard stays as defence in depth: it protects against congratulating
        someone on their own collection, and that is worth not having depend on a
        second clause continuing to be written the way it is today.
        """
        self._pick(index, first_seen_at=0.0)
        _add_collection_row(index, "sale-1", tralbum_id="777", added_at=0.0)
        assert index.attribute_crate_purchases() == []

    def test_an_album_bought_before_the_pick_was_seen_is_never_attributed(
        self, index: LibraryIndex
    ) -> None:
        """The ownership exclusion at gather time is not airtight -- it reads
        collection_purchase_dates(), which itself filters out blank tralbum_ids --
        so an already-owned album can reach a crate. Buying it earlier than we
        showed it is proof we did not sell it."""
        self._pick(index, first_seen_at=5000.0)
        _add_collection_row(index, "sale-1", tralbum_id="777", added_at=4000.0)
        assert index.attribute_crate_purchases() == []

    def test_a_purchase_at_the_same_instant_still_counts(
        self, index: LibraryIndex
    ) -> None:
        """Boundary: >= rather than >, so a same-timestamp row is not lost."""
        self._pick(index, first_seen_at=2000.0)
        _add_collection_row(index, "sale-1", tralbum_id="777", added_at=2000.0)
        assert len(index.attribute_crate_purchases()) == 1

    def test_an_empty_tralbum_id_matches_nothing(self, index: LibraryIndex) -> None:
        """tralbum_id is NOT NULL DEFAULT '' and is lazily backfilled, and
        normalise_item_id returns '' for falsy input. One empty-id discovery row
        would otherwise attribute every un-backfilled collection row to it."""
        self._pick(index, provider_item_id="")
        _add_collection_row(index, "sale-1", tralbum_id="", added_at=2000.0)
        _add_collection_row(index, "sale-2", tralbum_id="", added_at=3000.0)
        assert index.attribute_crate_purchases() == []

    def test_a_different_album_is_not_attributed(self, index: LibraryIndex) -> None:
        self._pick(index, provider_item_id="777")
        _add_collection_row(index, "sale-1", tralbum_id="888", added_at=2000.0)
        assert index.attribute_crate_purchases() == []

    def test_a_non_bandcamp_provider_is_not_attributed(
        self, index: LibraryIndex
    ) -> None:
        item = index.add_discovery_candidate(provider="other", provider_item_id="777")
        index.place_in_crate(item, 1, 0)
        _add_collection_row(index, "sale-1", tralbum_id="777", added_at=2000.0)
        assert index.attribute_crate_purchases() == []

    # -- determinism and the buffered case --------------------------------

    def test_two_collection_rows_sharing_an_id_pick_deterministically(
        self, index: LibraryIndex
    ) -> None:
        """tralbum_id is not unique -- a gift or a re-purchase yields two rows --
        so an unaggregated join would attribute a nondeterministic sale_item_id."""
        item = self._pick(index)
        _add_collection_row(index, "sale-late", tralbum_id="777", added_at=3000.0)
        _add_collection_row(index, "sale-early", tralbum_id="777", added_at=2000.0)
        index.attribute_crate_purchases()
        assert self._row(index, item)["purchased_sale_item_id"] == "sale-early"

    def test_a_buffered_candidate_is_attributed_but_not_celebrated(
        self, index: LibraryIndex
    ) -> None:
        """The schema depends on this: a buffered candidate that gains a purchased
        event becomes unsweepable by KAMP-657's TTL sweep, so the attribution
        outlives the candidate. But congratulating someone on a record we never
        showed them is nonsense, so it is not offered for a toast.
        """
        item = self._pick(index, crate_no=None)
        _add_collection_row(index, "sale-1", tralbum_id="777", added_at=2000.0)

        attributed = index.attribute_crate_purchases()

        assert self._row(index, item)["state"] == "purchased"
        assert len(self._events(index)) == 1
        assert [a["id"] for a in attributed if a["shown"]] == []


# ---------------------------------------------------------------------------
# Digging history (KAMP-655)
# ---------------------------------------------------------------------------


class TestDiggingHistory:
    """The collector's journal: what the user has dug, and erasing it.

    The counts are deliberately NOT mutually exclusive. A record you previewed,
    wishlisted and bought counts in all three, because that is the honest story
    of your digging rather than a bucket it has to be sorted into.
    """

    def _dig(
        self,
        index: LibraryIndex,
        crate_no: int,
        position: int,
        provider_item_id: str,
    ) -> int:
        item = index.add_discovery_candidate(
            provider="bandcamp", provider_item_id=provider_item_id
        )
        index.place_in_crate(item, crate_no, position)
        return item

    def test_an_untouched_library_is_all_zeroes_not_an_error(
        self, index: LibraryIndex
    ) -> None:
        stats = index.discovery_stats()
        assert stats == {
            "crates": 0,
            "records": 0,
            "previewed": 0,
            "wishlisted": 0,
            "purchased": 0,
        }

    def test_counts_crates_and_records_dug_through(self, index: LibraryIndex) -> None:
        self._dig(index, 1, 0, "a")
        self._dig(index, 1, 1, "b")
        self._dig(index, 2, 0, "c")
        stats = index.discovery_stats()
        assert stats["crates"] == 2
        assert stats["records"] == 3

    def test_a_buffered_candidate_counts_in_neither(self, index: LibraryIndex) -> None:
        """ "Has the user seen this" is crate_no IS NOT NULL, not row existence.
        A gathered-but-never-shown candidate is not part of anyone's history."""
        self._dig(index, 1, 0, "a")
        index.add_discovery_candidate(provider="bandcamp", provider_item_id="buffered")
        stats = index.discovery_stats()
        assert stats["crates"] == 1
        assert stats["records"] == 1

    def test_previewing_the_same_record_twice_counts_once(
        self, index: LibraryIndex
    ) -> None:
        """Records previewed, not previews played."""
        item = self._dig(index, 1, 0, "a")
        index.record_discovery_event(item, "previewed")
        index.record_discovery_event(item, "previewed")
        assert index.discovery_stats()["previewed"] == 1

    def test_wishlisting_and_un_wishlisting_nets_out(
        self, index: LibraryIndex, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The count is what is on your wishlist NOW.

        Counting 'wishlisted' events would score 3 for one record toggled on, off
        and on again — KAMP-653 made that reachable and this story predates it.
        """
        # discovery_stats compares MAX(at) strictly, and `at` defaults to
        # time.time(), whose tick is ~15.6 ms on Windows. Once fsync stopped
        # spacing commits out (KAMP-853) the second toggle shared a tick with
        # the first and the count read 0. A frozen clock reproduces that on any
        # OS; explicit, increasing `at=` is the fix, the assertion is unchanged.
        monkeypatch.setattr("kamp_core.library._time.time", lambda: 1000.0)
        item = self._dig(index, 1, 0, "a")
        index.record_discovery_event(item, "wishlisted", at=1.0)
        index.record_discovery_event(item, "unwishlisted", at=2.0)
        assert index.discovery_stats()["wishlisted"] == 0

        index.record_discovery_event(item, "wishlisted", at=3.0)
        assert index.discovery_stats()["wishlisted"] == 1

    def test_a_wishlisted_record_that_was_bought_still_counts_as_both(
        self, index: LibraryIndex
    ) -> None:
        """The masked-cache case, and why these are ledger-derived.

        discovery_items.state is a single-slot rank cache: 'purchased' (rank 4)
        masks 'wishlisted' (rank 3). Counting state would silently drop every
        pick the user wishlisted and then bought out of the wishlist number —
        exactly the records the feature most wants to show.
        """
        item = self._dig(index, 1, 0, "a")
        index.record_discovery_event(item, "wishlisted")
        index.record_discovery_event(item, "purchased")
        state = index._conn.execute(
            "SELECT state FROM discovery_items WHERE id = ?", (item,)
        ).fetchone()["state"]
        assert state == "purchased", "guards the premise of this test"

        stats = index.discovery_stats()
        assert stats["wishlisted"] == 1
        assert stats["purchased"] == 1

    def test_a_legacy_dismissal_does_not_reduce_what_you_dug_through(
        self, index: LibraryIndex
    ) -> None:
        """A record passed on before KAMP-674 is still a record you dug through.

        'dismissed' has no writer now, but the counts are computed on read from
        the whole ledger, so a pre-removal row must not quietly shrink anyone's
        history the first time they open the Crate after upgrading.
        """
        item = self._dig(index, 1, 0, "a")
        index.record_discovery_event(item, "dismissed")
        assert index.discovery_stats()["records"] == 1

    def test_scoping_to_one_crate(self, index: LibraryIndex) -> None:
        """The end-of-crate tally is the same query over a narrower scope, which
        is what makes it impossible for the two to disagree."""
        first = self._dig(index, 1, 0, "a")
        index.record_discovery_event(first, "previewed")
        second = self._dig(index, 2, 0, "b")
        index.record_discovery_event(second, "wishlisted")

        tally = index.discovery_stats(crate_no=2)
        assert tally["crates"] == 1
        assert tally["records"] == 1
        assert tally["previewed"] == 0
        assert tally["wishlisted"] == 1

    def test_lifetime_and_per_crate_agree_for_a_single_crate_library(
        self, index: LibraryIndex
    ) -> None:
        item = self._dig(index, 1, 0, "a")
        index.record_discovery_event(item, "previewed")
        assert index.discovery_stats() == index.discovery_stats(crate_no=1)

    # -- erasing it ------------------------------------------------------

    def test_clearing_stats_zeroes_the_numbers_but_keeps_the_records(
        self, index: LibraryIndex
    ) -> None:
        item = self._dig(index, 1, 0, "a")
        index.record_discovery_event(item, "previewed")
        index.record_discovery_event(item, "wishlisted")

        index.clear_discovery_history(forget_seen=False)

        assert index.discovery_stats() == {
            "crates": 1,
            "records": 1,
            "previewed": 0,
            "wishlisted": 0,
            "purchased": 0,
        }
        assert index.seen_before("bandcamp", "a") is True

    def test_clearing_stats_resets_the_state_cache(self, index: LibraryIndex) -> None:
        """state is a cache of discovery_events. Leaving it set after wiping the
        ledger leaves cards wearing hearts with nothing behind them."""
        item = self._dig(index, 1, 0, "a")
        index.record_discovery_event(item, "wishlisted")
        index.clear_discovery_history(forget_seen=False)
        assert index.crate_items(1)[0]["state"] == "fresh"

    def test_clearing_stats_also_clears_the_purchase_link(
        self, index: LibraryIndex
    ) -> None:
        """Left set with no event behind it, KAMP-654's guard reads "attributed
        but unrecorded" and appends a fresh event on the next sync."""
        item = self._dig(index, 1, 0, "777")
        _add_collection_row(index, "sale-1", tralbum_id="777", added_at=9e9)
        index.attribute_crate_purchases()

        index.clear_discovery_history(forget_seen=False)

        row = index._conn.execute(
            "SELECT purchased_sale_item_id, purchased_at FROM discovery_items"
            " WHERE id = ?",
            (item,),
        ).fetchone()
        assert row["purchased_sale_item_id"] is None
        assert row["purchased_at"] is None

    def test_a_stats_wipe_lets_the_purchase_be_re_derived(
        self, index: LibraryIndex
    ) -> None:
        """Pinned as intended behaviour, not a bug.

        The purchase really did happen and the ledger is ground truth, so after
        erasing the ledger kamp re-learns what it still can from the collection.
        Suppressing it would mean keeping a shadow copy of the history the user
        just asked to erase, which is the opposite of the point.
        """
        self._dig(index, 1, 0, "777")
        _add_collection_row(index, "sale-1", tralbum_id="777", added_at=9e9)
        index.attribute_crate_purchases()
        index.clear_discovery_history(forget_seen=False)

        again = index.attribute_crate_purchases()
        assert len(again) == 1
        assert index.discovery_stats()["purchased"] == 1

    def test_clearing_everything_makes_old_picks_eligible_again(
        self, index: LibraryIndex
    ) -> None:
        self._dig(index, 1, 0, "a")
        index.clear_discovery_history(forget_seen=True)
        assert index.discovery_stats()["records"] == 0
        assert index.seen_before("bandcamp", "a") is False

    def test_clearing_everything_removes_the_events_first(
        self, index: LibraryIndex
    ) -> None:
        """discovery_events.item_id is ON DELETE RESTRICT, so deleting the items
        first raises. The order is load-bearing, not incidental."""
        item = self._dig(index, 1, 0, "a")
        index.record_discovery_event(item, "previewed")

        with pytest.raises(sqlite3.IntegrityError):
            index._conn.execute("DELETE FROM discovery_items")
        index._conn.rollback()

        index.clear_discovery_history(forget_seen=True)
        assert (
            index._conn.execute(
                "SELECT COUNT(*) AS c FROM discovery_events"
            ).fetchone()["c"]
            == 0
        )

    def test_clearing_an_empty_history_is_not_an_error(
        self, index: LibraryIndex
    ) -> None:
        index.clear_discovery_history(forget_seen=True)
        index.clear_discovery_history(forget_seen=False)


# ---------------------------------------------------------------------------
# seen_before / in_library
# ---------------------------------------------------------------------------


class TestExclusionPredicates:
    def test_buffered_candidate_is_not_seen(self, index: LibraryIndex) -> None:
        """The KAMP-657 invariant: a gathered-but-unshown row stays eligible."""
        index.add_discovery_candidate(provider="bandcamp", provider_item_id="123")
        assert index.seen_before("bandcamp", "123") is False

    def test_shown_candidate_is_seen(self, index: LibraryIndex) -> None:
        item = index.add_discovery_candidate(
            provider="bandcamp", provider_item_id="123"
        )
        index._conn.execute(
            "UPDATE discovery_items SET crate_no = 1, position = 0 WHERE id = ?",
            (item,),
        )
        index._conn.commit()
        assert index.seen_before("bandcamp", "123") is True

    def test_seen_before_is_provider_scoped(self, index: LibraryIndex) -> None:
        item = index.add_discovery_candidate(
            provider="bandcamp", provider_item_id="123"
        )
        index._conn.execute(
            "UPDATE discovery_items SET crate_no = 1, position = 0 WHERE id = ?",
            (item,),
        )
        index._conn.commit()
        assert index.seen_before("discogs", "123") is False

    def test_in_library_matches_on_tralbum_id(self, index: LibraryIndex) -> None:
        _add_collection_row(index, "sale-1", tralbum_id="4242")
        assert index.in_library("4242") is True
        assert index.in_library("9999") is False

    def test_in_library_falls_back_to_nocase_artist_title(
        self, index: LibraryIndex
    ) -> None:
        """Rows whose tralbum_id was never backfilled still have to match."""
        _add_collection_row(
            index, "sale-1", band_name="Four Tet", item_title="Pink", tralbum_id=""
        )
        assert index.in_library("", artist="four tet", title="PINK") is True
        assert index.in_library("", artist="Four Tet", title="Rounds") is False

    def test_in_library_handles_custom_domain_and_dead_urls(
        self, index: LibraryIndex
    ) -> None:
        """~1% of a real collection is on a Bandcamp Pro custom domain, and a stored
        album_url can 404. Neither is an identity signal, so neither may affect
        matching."""
        _add_collection_row(
            index,
            "sale-1",
            band_name="Artist",
            item_title="Album",
            tralbum_id="555",
            album_url="https://music.example.com/album/x",
        )
        assert index.in_library("555") is True
        assert index.in_library("", artist="Artist", title="Album") is True


# ---------------------------------------------------------------------------
# Event ledger and derived state
# ---------------------------------------------------------------------------


class TestEventLedger:
    def test_state_precedence_is_highest_rank_not_last_write(
        self, index: LibraryIndex
    ) -> None:
        """previewed -> dismissed -> purchased -> a late 'shown' stays 'purchased'.

        Attribution runs on a collection sync, out of order with UI events, so a
        last-event-wins cache would quietly downgrade a purchase.
        """
        item = index.add_discovery_candidate(provider="bandcamp", provider_item_id="1")
        for kind in ("shown", "previewed", "dismissed", "purchased", "shown"):
            index.record_discovery_event(item, kind)
        state = index._conn.execute(
            "SELECT state FROM discovery_items WHERE id = ?", (item,)
        ).fetchone()["state"]
        assert state == "purchased"

    def test_dismissed_does_not_override_wishlisted(self, index: LibraryIndex) -> None:
        item = index.add_discovery_candidate(provider="bandcamp", provider_item_id="1")
        index.record_discovery_event(item, "wishlisted")
        index.record_discovery_event(item, "dismissed")
        state = index._conn.execute(
            "SELECT state FROM discovery_items WHERE id = ?", (item,)
        ).fetchone()["state"]
        assert state == "wishlisted"

    def test_every_event_is_recorded_even_when_state_is_unchanged(
        self, index: LibraryIndex
    ) -> None:
        """state is a cache; the ledger is the truth and must not lose rows."""
        item = index.add_discovery_candidate(provider="bandcamp", provider_item_id="1")
        for _ in range(3):
            index.record_discovery_event(item, "url_copied")
        assert (
            index._conn.execute(
                "SELECT COUNT(*) AS c FROM discovery_events"
            ).fetchone()["c"]
            == 3
        )

    def test_events_denormalise_provider_identity(self, index: LibraryIndex) -> None:
        item = index.add_discovery_candidate(
            provider="bandcamp", provider_item_id="abc"
        )
        index.record_discovery_event(item, "shown")
        row = index._conn.execute(
            "SELECT provider, provider_item_id FROM discovery_events"
        ).fetchone()
        assert (row["provider"], row["provider_item_id"]) == ("bandcamp", "abc")

    def test_unknown_item_raises(self, index: LibraryIndex) -> None:
        with pytest.raises(ValueError):
            index.record_discovery_event(9999, "shown")

    def _state(self, index: LibraryIndex, item: int) -> str:
        row = index._conn.execute(
            "SELECT state FROM discovery_items WHERE id = ?", (item,)
        ).fetchone()
        return str(row["state"])

    def test_unwishlisting_falls_back_to_what_the_ledger_still_says(
        self, index: LibraryIndex
    ) -> None:
        """Not to 'fresh' — the record was still previewed, and that happened.

        This is the one event that moves state *down*, so it cannot use the
        highest-rank-wins fast path. It recomputes from the ledger instead, which
        is what the schema has always claimed state is.
        """
        item = index.add_discovery_candidate(provider="bandcamp", provider_item_id="1")
        index.record_discovery_event(item, "previewed")
        index.record_discovery_event(item, "wishlisted")
        assert self._state(index, item) == "wishlisted"

        index.record_discovery_event(item, "unwishlisted")
        assert self._state(index, item) == "previewed"

    def test_unwishlisting_a_record_never_wishlisted_changes_nothing(
        self, index: LibraryIndex
    ) -> None:
        item = index.add_discovery_candidate(provider="bandcamp", provider_item_id="1")
        index.record_discovery_event(item, "previewed")
        index.record_discovery_event(item, "unwishlisted")
        assert self._state(index, item) == "previewed"

    def test_unwishlisting_does_not_undo_a_purchase(self, index: LibraryIndex) -> None:
        """Buying it is a different fact from wishlisting it, and outranks both."""
        item = index.add_discovery_candidate(provider="bandcamp", provider_item_id="1")
        index.record_discovery_event(item, "wishlisted")
        index.record_discovery_event(item, "purchased")
        index.record_discovery_event(item, "unwishlisted")
        assert self._state(index, item) == "purchased"

    def test_rewishlisting_after_a_retraction_sticks(self, index: LibraryIndex) -> None:
        item = index.add_discovery_candidate(provider="bandcamp", provider_item_id="1")
        index.record_discovery_event(item, "wishlisted")
        index.record_discovery_event(item, "unwishlisted")
        index.record_discovery_event(item, "wishlisted")
        assert self._state(index, item) == "wishlisted"

    def test_retraction_falls_back_past_a_dismissal_to_the_dismissal(
        self, index: LibraryIndex
    ) -> None:
        """A retraction falls back through a LEGACY dismissal, not past it.

        Pass was removed in KAMP-674 and nothing writes 'dismissed' any more, but
        rows written before the removal are real history on real disks. The
        vocabulary therefore stays in the ledger maps: drop it and this record
        would resolve to 'previewed' after the retraction, silently rewriting
        what the user did.
        """
        item = index.add_discovery_candidate(provider="bandcamp", provider_item_id="1")
        index.record_discovery_event(item, "previewed")
        index.record_discovery_event(item, "dismissed")
        index.record_discovery_event(item, "wishlisted")
        index.record_discovery_event(item, "unwishlisted")
        assert self._state(index, item) == "dismissed"

    def test_a_bare_retraction_on_an_untouched_record_is_fresh(
        self, index: LibraryIndex
    ) -> None:
        item = index.add_discovery_candidate(provider="bandcamp", provider_item_id="1")
        index.record_discovery_event(item, "unwishlisted")
        assert self._state(index, item) == "fresh"

    def test_the_retraction_itself_is_recorded(self, index: LibraryIndex) -> None:
        """The ledger is history: an un-wishlist is a thing the user did."""
        item = index.add_discovery_candidate(provider="bandcamp", provider_item_id="1")
        index.record_discovery_event(item, "wishlisted")
        index.record_discovery_event(item, "unwishlisted")
        kinds = [
            r["kind"]
            for r in index._conn.execute(
                "SELECT kind FROM discovery_events WHERE item_id = ? ORDER BY id",
                (item,),
            )
        ]
        assert kinds == ["wishlisted", "unwishlisted"]

    def test_retraction_recompute_respects_event_order_not_row_order(
        self, index: LibraryIndex
    ) -> None:
        """Attribution back-dates events, so `at` and insertion order can disagree.

        A wishlist added *after* the retraction in wall-clock terms must survive it,
        even though its row was inserted first.
        """
        item = index.add_discovery_candidate(provider="bandcamp", provider_item_id="1")
        index.record_discovery_event(item, "wishlisted", at=5000.0)
        index.record_discovery_event(item, "unwishlisted", at=1000.0)
        assert self._state(index, item) == "wishlisted"

    def test_unknown_event_kind_raises(self, index: LibraryIndex) -> None:
        item = index.add_discovery_candidate(provider="bandcamp", provider_item_id="1")
        with pytest.raises(ValueError):
            index.record_discovery_event(item, "teleported")

    def test_candidate_insert_is_idempotent(self, index: LibraryIndex) -> None:
        """Re-gathering an album must not duplicate it or resurrect a shown one."""
        first = index.add_discovery_candidate(
            provider="bandcamp", provider_item_id="1", artist="A"
        )
        again = index.add_discovery_candidate(
            provider="bandcamp", provider_item_id="1", artist="A"
        )
        assert first == again


# ---------------------------------------------------------------------------
# The candidate buffer (KAMP-657)
# ---------------------------------------------------------------------------


class TestCandidateBuffer:
    def _rows(self, *ids: str, **kw: Any) -> list[dict[str, Any]]:
        return [{"provider_item_id": i, "artist": f"Artist {i}", **kw} for i in ids]

    def test_surplus_is_written_and_read_back(self, index: LibraryIndex) -> None:
        assert index.buffer_candidates(self._rows("1", "2", "3")) == 3
        got = index.buffered_candidates()
        assert [c["provider_item_id"] for c in got] == ["1", "2", "3"]
        assert all(c["provider"] == "bandcamp" for c in got)

    def test_writing_the_same_album_twice_is_a_no_op(self, index: LibraryIndex) -> None:
        """The gather re-returns roughly 15% of its recommendations across seeds,
        so a conflicting write is the normal case, not an error."""
        index.buffer_candidates(self._rows("1"))
        index.buffer_candidates(self._rows("1", "2"))
        assert [c["provider_item_id"] for c in index.buffered_candidates()] == [
            "1",
            "2",
        ]

    def test_buffering_never_resurrects_a_shown_candidate(
        self, index: LibraryIndex
    ) -> None:
        """A record already in a crate must not be re-offered by the buffer, and
        the ON CONFLICT must not drag it back to crate_no NULL."""
        shown = index.add_discovery_candidate(provider="bandcamp", provider_item_id="1")
        index.place_in_crate(shown, 1, 0)

        index.buffer_candidates(self._rows("1"))
        assert index.buffered_candidates() == []
        assert index.seen_before("bandcamp", "1") is True

    def test_buffered_rows_are_read_oldest_first(self, index: LibraryIndex) -> None:
        """So the tail drains before it ages out rather than going write-only."""
        index.buffer_candidates(
            [
                {"provider_item_id": "new", "first_seen_at": 2000.0},
                {"provider_item_id": "old", "first_seen_at": 1000.0},
            ]
        )
        got = [c["provider_item_id"] for c in index.buffered_candidates()]
        assert got == ["old", "new"]

    def test_a_malformed_seed_costs_that_row_its_provenance_only(
        self, index: LibraryIndex
    ) -> None:
        """Matches crate_items: `why` is stored separately and still reads."""
        index.buffer_candidates(
            [
                {
                    "provider_item_id": "1",
                    "why": "Filed next to something.",
                    "seed_json": "{not json",
                }
            ]
        )
        (item,) = index.buffered_candidates()
        assert item["seed"] == {}
        assert item["why"] == "Filed next to something."

    def test_a_seed_that_is_not_an_object_reads_as_empty(
        self, index: LibraryIndex
    ) -> None:
        index.buffer_candidates([{"provider_item_id": "1", "seed_json": '"a string"'}])
        assert index.buffered_candidates()[0]["seed"] == {}

    def test_an_empty_write_touches_nothing(self, index: LibraryIndex) -> None:
        assert index.buffer_candidates([]) == 0

    def test_re_finding_a_buffered_record_refreshes_its_reason(
        self, index: LibraryIndex
    ) -> None:
        """KAMP-664. A record can sit in the buffer for weeks, and the sentence
        stored with it named the profile as it was THEN. When a later gather finds
        it again the fresh reason must win, or the card explains itself with a
        claim that is no longer true."""
        index.buffer_candidates(
            [
                {
                    "provider_item_id": "1",
                    "criterion": "also_like",
                    "why": "Filed next to DOGGOD, which you played recently.",
                    "seed_json": '{"kind": "album", "album_id": 7}',
                    "art_url": "https://f4.bcbits.com/img/old_16.jpg",
                }
            ]
        )

        index.add_discovery_candidate(
            provider="bandcamp",
            provider_item_id="1",
            criterion="genre_top",
            why="Near the top of the ambient pile.",
            seed_json='{"kind": "genre", "genre": "ambient"}',
            art_url="https://f4.bcbits.com/img/new_16.jpg",
        )

        (row,) = index.buffered_candidates()
        assert row["why"] == "Near the top of the ambient pile."
        assert row["criterion"] == "genre_top"
        assert row["seed"] == {"kind": "genre", "genre": "ambient"}
        # Not refreshed on purpose: the art proxy serves this immutable, so a
        # changing URL would make a year-long cache header a lie.
        assert row["art_url"] == "https://f4.bcbits.com/img/old_16.jpg"

    def test_refreshing_provenance_does_not_resurrect_a_shown_record(
        self, index: LibraryIndex
    ) -> None:
        """The refresh must not touch crate_no — a record already shown stays
        shown, and stays out of the buffer."""
        shown = index.add_discovery_candidate(
            provider="bandcamp", provider_item_id="1", why="first"
        )
        index.place_in_crate(shown, 1, 0)

        index.add_discovery_candidate(
            provider="bandcamp", provider_item_id="1", why="second"
        )
        assert index.buffered_candidates() == []
        assert index.seen_before("bandcamp", "1") is True
        assert index.crate_items(1)[0]["why"] == "second"

    # -- the sweep --

    def test_aged_buffered_rows_are_swept(self, index: LibraryIndex) -> None:
        old = time.time() - 40 * 86400
        index.buffer_candidates(
            [
                {"provider_item_id": "stale", "first_seen_at": old},
                {"provider_item_id": "fresh"},
            ]
        )
        assert index.sweep_discovery_buffer() == 1
        assert [c["provider_item_id"] for c in index.buffered_candidates()] == ["fresh"]

    def test_the_sweep_never_touches_a_shown_row(self, index: LibraryIndex) -> None:
        """Shown rows are the seen-ledger. Deleting one would re-offer a record
        the user has already been shown."""
        shown = index.add_discovery_candidate(
            provider="bandcamp", provider_item_id="1", first_seen_at=time.time() - 999e5
        )
        index.place_in_crate(shown, 1, 0)

        assert index.sweep_discovery_buffer() == 0
        assert index.seen_before("bandcamp", "1") is True

    def test_a_purchased_buffered_row_does_not_kill_the_sweep(
        self, index: LibraryIndex
    ) -> None:
        """The trap the RESTRICT FK sets. attribute_purchases records a
        'purchased' event ignoring crate_no, so buffered rows with events exist.
        A DELETE that leaned on RESTRICT would raise, SQLite would roll the whole
        statement back, and this one row -- which never ages out -- would kill
        every future sweep. It must be skipped, and its neighbours still swept."""
        old = time.time() - 40 * 86400
        bought = index.add_discovery_candidate(
            provider="bandcamp", provider_item_id="bought", first_seen_at=old
        )
        index.record_discovery_event(bought, "purchased", at=old)
        index.buffer_candidates(
            [{"provider_item_id": "ordinary", "first_seen_at": old}]
        )

        assert index.sweep_discovery_buffer() == 1
        left = [c["provider_item_id"] for c in index.buffered_candidates()]
        assert left == ["bought"]

    def test_the_cap_evicts_oldest_first(self, index: LibraryIndex) -> None:
        now = time.time()
        index.buffer_candidates(
            [{"provider_item_id": str(i), "first_seen_at": now - i} for i in range(5)]
        )
        assert index.sweep_discovery_buffer(cap=2) == 3
        # first_seen_at descends with i, so 0 and 1 are the newest two.
        assert {c["provider_item_id"] for c in index.buffered_candidates()} == {
            "0",
            "1",
        }

    def test_an_empty_buffer_sweeps_cleanly(self, index: LibraryIndex) -> None:
        assert index.sweep_discovery_buffer() == 0


# ---------------------------------------------------------------------------
# Crate assembly accessors (KAMP-648)
# ---------------------------------------------------------------------------


class TestCrateAssembly:
    def _buffered(self, index: LibraryIndex, item_id: str, **kw: object) -> int:
        return index.add_discovery_candidate(
            provider="bandcamp", provider_item_id=item_id, **kw  # type: ignore[arg-type]
        )

    def test_first_crate_is_numbered_one(self, index: LibraryIndex) -> None:
        """MAX() over an empty table is NULL, not 0 — COALESCE or crate 'None'."""
        assert index.next_crate_no() == 1
        assert index.latest_crate_no() is None

    def test_crate_numbers_increment(self, index: LibraryIndex) -> None:
        index.place_in_crate(self._buffered(index, "1"), 1, 0)
        assert index.next_crate_no() == 2
        assert index.latest_crate_no() == 1
        index.place_in_crate(self._buffered(index, "2"), 2, 0)
        assert index.next_crate_no() == 3
        assert index.latest_crate_no() == 2

    def test_placing_marks_seen_and_records_shown(self, index: LibraryIndex) -> None:
        """Promotion is what makes a candidate 'seen' — row existence is not."""
        item = self._buffered(index, "abc")
        assert index.seen_before("bandcamp", "abc") is False
        index.place_in_crate(item, 1, 3)

        assert index.seen_before("bandcamp", "abc") is True
        row = index._conn.execute(
            "SELECT crate_no, position, state FROM discovery_items WHERE id = ?",
            (item,),
        ).fetchone()
        assert (row["crate_no"], row["position"]) == (1, 3)
        # 'shown' maps to 'fresh' (rank 0), so the cached state must not move.
        assert row["state"] == "fresh"

        event = index._conn.execute(
            "SELECT kind, provider, provider_item_id FROM discovery_events"
        ).fetchone()
        # Denormalised identity is what KAMP-655's stats read after a row is pruned;
        # a hand-rolled INSERT that skipped it would leave the columns at ''.
        assert (event["kind"], event["provider"], event["provider_item_id"]) == (
            "shown",
            "bandcamp",
            "abc",
        )

    def test_unknown_item_raises(self, index: LibraryIndex) -> None:
        with pytest.raises(ValueError):
            index.place_in_crate(9999, 1, 0)

    def test_duplicate_slot_is_refused(self, index: LibraryIndex) -> None:
        """The partial unique index is all that serialises two builders.

        It fails on the UPDATE, before the event write, so nothing is stranded —
        but the promotion must not stick either.
        """
        index.place_in_crate(self._buffered(index, "1"), 1, 0)
        loser = self._buffered(index, "2")
        with pytest.raises(sqlite3.IntegrityError):
            index.place_in_crate(loser, 1, 0)

        row = index._conn.execute(
            "SELECT crate_no, position FROM discovery_items WHERE id = ?", (loser,)
        ).fetchone()
        assert (row["crate_no"], row["position"]) == (None, None)

    def test_a_failed_event_write_unpromotes_the_item(
        self, index: LibraryIndex, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The half-written state that actually matters: promoted, never recorded.

        The UPDATE lands first, so if the 'shown' insert then fails without a
        rollback the item is left in the crate with no ledger entry — invisible to
        the digging stats, and permanently suppressed by seen_before(), which keys
        on crate_no. Both writes must share one transaction.
        """
        item = self._buffered(index, "1")

        def _boom(*_a: object, **_kw: object) -> None:
            raise sqlite3.OperationalError("ledger unavailable")

        monkeypatch.setattr(index, "_append_event", _boom)
        with pytest.raises(sqlite3.OperationalError):
            index.place_in_crate(item, 1, 0)

        row = index._conn.execute(
            "SELECT crate_no, position FROM discovery_items WHERE id = ?", (item,)
        ).fetchone()
        assert (row["crate_no"], row["position"]) == (None, None)
        assert index.seen_before("bandcamp", "1") is False

    def test_crate_items_are_ordered_by_position(self, index: LibraryIndex) -> None:
        for position, item_id in ((2, "c"), (0, "a"), (1, "b")):
            index.place_in_crate(
                self._buffered(index, item_id, title=item_id.upper()), 7, position
            )
        titles = [row["title"] for row in index.crate_items(7)]
        assert titles == ["A", "B", "C"]

    def test_crate_items_carry_the_card_fields(self, index: LibraryIndex) -> None:
        """The snapshot must be renderable without a second lookup per card."""
        item = self._buffered(
            index,
            "42",
            item_url="https://band.bandcamp.com/album/x",
            artist="Band",
            title="X",
            art_url="https://f4.bcbits.com/img/a1_10.jpg",
            criterion="also_like",
            why="Filed next to something you played.",
            seed_json='{"kind": "album"}',
        )
        index.place_in_crate(item, 1, 0)
        row = index.crate_items(1)[0]
        assert row["id"] == item
        assert row["artist"] == "Band"
        assert row["criterion"] == "also_like"
        assert row["why"].startswith("Filed next to")
        assert row["state"] == "fresh"
        assert row["seed"] == {"kind": "album"}

    def test_crate_items_survive_unparseable_seed_json(
        self, index: LibraryIndex
    ) -> None:
        """A bad seed blob must cost provenance, not the whole crate snapshot."""
        item = self._buffered(index, "1")
        index._conn.execute(
            "UPDATE discovery_items SET seed_json = ? WHERE id = ?", ("{oops", item)
        )
        index._conn.commit()
        index.place_in_crate(item, 1, 0)
        assert index.crate_items(1)[0]["seed"] == {}

    def test_empty_crate_reads_as_empty(self, index: LibraryIndex) -> None:
        assert index.crate_items(99) == []

    def test_single_item_lookup_carries_the_art_fields(
        self, index: LibraryIndex
    ) -> None:
        """The art proxy resolves one item by id without loading a whole crate."""
        item = self._buffered(
            index,
            "42",
            artist="Band",
            title="X",
            art_url="https://f4.bcbits.com/img/a1_0.jpg",
        )
        row = index.discovery_item(item)
        assert row is not None
        assert row["provider"] == "bandcamp"
        assert row["provider_item_id"] == "42"
        assert row["art_url"] == "https://f4.bcbits.com/img/a1_0.jpg"

    def test_single_item_lookup_works_before_promotion(
        self, index: LibraryIndex
    ) -> None:
        """Buffered rows (crate_no NULL) must resolve too — KAMP-657 will show
        art for candidates that have never been in a crate."""
        item = self._buffered(index, "1", art_url="https://f4.bcbits.com/img/a2_0.jpg")
        assert index.discovery_item(item) is not None

    def test_unknown_item_lookup_is_none(self, index: LibraryIndex) -> None:
        assert index.discovery_item(9999) is None


# ---------------------------------------------------------------------------
# Seed profile
# ---------------------------------------------------------------------------


class TestSeedProfile:
    def _album(
        self,
        index: LibraryIndex,
        artist: str,
        title: str,
        *,
        last_played_at: float | None = None,
        favorite: int = 0,
        label: str = "",
        album_url: str | None = None,
        sale_item_id: str | None = None,
        play_time: float | None = None,
    ) -> int:
        """Insert an album, optionally linked to a collection row.

        The link matters: seed accessors only return albums with a fetchable
        Bandcamp URL, so an album created without one is deliberately invisible to
        them (a local-only album has no page to read recommendations from).

        *play_time* creates the `artists` row and wires `albums.artist_id` to it,
        which production does by name at index time. Accessors that rank by play
        time join through that FK, so without it they return nothing and a test
        proves only that the fixture is empty (KAMP-658).
        """
        if album_url is not None:
            sale_item_id = sale_item_id or f"sale-{artist}-{title}"
            _add_collection_row(
                index,
                sale_item_id,
                band_name=artist,
                item_title=title,
                album_url=album_url,
            )
        artist_id: int | None = None
        if play_time is not None:
            row = index._conn.execute(
                "SELECT id FROM artists WHERE name = ? COLLATE NOCASE", (artist,)
            ).fetchone()
            if row is None:
                cur = index._conn.execute(
                    "INSERT INTO artists (name, play_time) VALUES (?, ?)",
                    (artist, play_time),
                )
                artist_id = int(cur.lastrowid or 0)
            else:
                artist_id = int(row["id"])
                index._conn.execute(
                    "UPDATE artists SET play_time = ? WHERE id = ?",
                    (play_time, artist_id),
                )
        cur = index._conn.execute(
            "INSERT INTO albums"
            " (album_artist, album, last_played_at, favorite, label, sale_item_id,"
            "  artist_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (artist, title, last_played_at, favorite, label, sale_item_id, artist_id),
        )
        index._conn.commit()
        return int(cur.lastrowid or 0)

    def test_played_artists_rank_by_play_time_and_count_what_you_own(
        self, index: LibraryIndex
    ) -> None:
        """KAMP-658. owned_count is albums in the COLLECTION, which is what the
        "you have just the one here" copy is allowed to claim."""
        self._album(
            index,
            "Loraine James",
            "Reflection",
            album_url="https://lj.bandcamp.com/album/reflection",
            play_time=9000.0,
        )
        self._album(
            index,
            "Four Tet",
            "Rounds",
            album_url="https://fourtet.bandcamp.com/album/rounds",
            play_time=8000.0,
        )
        self._album(
            index,
            "Four Tet",
            "Pink",
            album_url="https://fourtet.bandcamp.com/album/pink",
            play_time=8000.0,
        )

        artists = index.played_artists_with_pages()
        by_name = {a.name: a for a in artists}
        assert [a.name for a in artists] == ["Loraine James", "Four Tet"]
        assert by_name["Loraine James"].owned_count == 1
        assert by_name["Four Tet"].owned_count == 2
        assert by_name["Loraine James"].artist_page == "https://lj.bandcamp.com/music"

    def test_the_anniversary_window_has_both_edges(self, index: LibraryIndex) -> None:
        """A fortnight either side of a year ago is in; a month out is not. The
        window exists because purchases are lumpy — an exact-day match would
        leave the criterion silent on most days (KAMP-658)."""
        now = time.time()
        year = 365 * 86400
        for name, bought in (
            ("OnTheDay", now - year),
            ("JustInside", now - year + 13 * 86400),
            ("WayBefore", now - year - 60 * 86400),
            ("WayAfter", now - year + 60 * 86400),
        ):
            sale = f"sale-{name}"
            _add_collection_row(
                index,
                sale,
                band_name=name,
                item_title=name,
                album_url=f"https://{name.lower()}.bandcamp.com/album/a",
                added_at=bought,
            )
            index._conn.execute(
                "INSERT INTO albums (album_artist, album, sale_item_id)"
                " VALUES (?, ?, ?)",
                (name, name, sale),
            )
        index._conn.commit()

        window = 14 * 86400
        found = index.albums_purchased_between(now - year - window, now - year + window)
        assert {a.album for a in found} == {"OnTheDay", "JustInside"}

    def test_played_artists_skip_the_never_played(self, index: LibraryIndex) -> None:
        """play_time 0 is the overwhelming majority of a real library's artists —
        returning them would make "you play them a lot" a lie."""
        self._album(
            index,
            "Silent",
            "Untouched",
            album_url="https://silent.bandcamp.com/album/untouched",
            play_time=0.0,
        )
        assert index.played_artists_with_pages() == []

    def test_recency_window_boundaries(self, index: LibraryIndex) -> None:
        """29 days ago is recent; 31 is not. The boundary is the whole point."""
        now = time.time()
        url = "https://a.bandcamp.com/album/x"
        self._album(
            index, "Fresh", "In", last_played_at=now - 29 * 86400, album_url=url
        )
        self._album(
            index, "Stale", "Out", last_played_at=now - 31 * 86400, album_url=url
        )
        self._album(index, "Never", "Played", last_played_at=None, album_url=url)

        recent = index.recently_played_albums(days=30)
        assert {s.album for s in recent} == {"In"}

    def test_seeds_without_a_fetchable_url_are_excluded(
        self, index: LibraryIndex
    ) -> None:
        """A local-only album has no Bandcamp page, so it cannot seed a criterion.

        Returning it would hand fetchers a seed they can do nothing with, which
        surfaces later as an unexplained empty criterion rather than an absent one.
        """
        now = time.time()
        self._album(index, "Local", "Only", last_played_at=now - 3600)
        self._album(
            index,
            "Streamed",
            "Album",
            last_played_at=now - 3600,
            album_url="https://b.bandcamp.com/album/y",
        )
        assert {s.album for s in index.recently_played_albums()} == {"Album"}

    def test_taste_genres_unions_keywords_regardless_of_tagging_toggle(
        self, index: LibraryIndex
    ) -> None:
        """Bandcamp keywords are a taste signal even when the tagging option is off.

        They are only promoted into track_genres when tagging.bandcamp_genres is on
        AND only on an album's first index, so gating this read on that config would
        make a user's taste invisible because of an unrelated tagging preference.
        """
        index.set_setting("tagging.bandcamp_genres", "false")
        _add_collection_row(
            index, "sale-1", tralbum_id="1", keywords=["dub techno", "ambient"]
        )
        _add_collection_row(index, "sale-2", tralbum_id="2", keywords=["dub techno"])

        genres = dict(index.taste_genres())
        assert genres.get("dub techno") == 2
        assert genres.get("ambient") == 1

    def test_taste_genres_survives_malformed_keyword_blobs(
        self, index: LibraryIndex
    ) -> None:
        """The column is free-form TEXT; a bad row must not poison the profile."""
        _add_collection_row(index, "sale-1", tralbum_id="1", keywords=["techno"])
        index._conn.execute(
            "UPDATE bandcamp_collection SET keywords = ? WHERE sale_item_id = 'sale-1'",
            ("not json at all",),
        )
        _add_collection_row(index, "sale-2", tralbum_id="2", keywords=["techno"])
        index._conn.commit()
        assert dict(index.taste_genres()).get("techno") == 1

    def test_labels_group_case_insensitively(self, index: LibraryIndex) -> None:
        """albums.label is unnormalised free text: Ghostly and ghostly are one label."""
        self._album(index, "A", "1", label="Ghostly")
        self._album(index, "B", "2", label="ghostly")
        self._album(index, "C", "3", label="Kranky")

        labels = dict(index.taste_labels(min_albums=2))
        assert len(labels) == 1
        assert next(iter(labels)).casefold() == "ghostly"
        assert next(iter(labels.values())) == 2

    def test_labels_respect_the_minimum(self, index: LibraryIndex) -> None:
        self._album(index, "A", "1", label="Solo")
        assert index.taste_labels(min_albums=2) == []

    def test_profile_on_an_empty_library_is_thin_not_broken(
        self, index: LibraryIndex
    ) -> None:
        """The most likely first-run state, and the most likely to divide by zero."""
        profile = build_seed_profile(index)
        assert profile.is_thin is True
        assert profile.recent_album_ids == set()
        assert profile.top_genres == []
        assert profile.purchase_dates == {}

    def test_profile_collects_signals(self, index: LibraryIndex) -> None:
        now = time.time()
        recent_id = self._album(
            index,
            "Recent",
            "Album",
            last_played_at=now - 3600,
            album_url="https://recent.bandcamp.com/album/a",
        )
        fav_id = self._album(
            index,
            "Fav",
            "Album",
            favorite=1,
            album_url="https://fav.bandcamp.com/album/b",
        )
        _add_collection_row(
            index, "sale-1", tralbum_id="900", keywords=["shoegaze"], added_at=now
        )

        profile = build_seed_profile(index)
        assert recent_id in profile.recent_album_ids
        assert fav_id in profile.favorite_album_ids
        assert "shoegaze" in profile.top_genres
        assert profile.purchase_dates["900"] == pytest.approx(now)
        assert profile.is_thin is False

    def test_profile_seeds_carry_fetchable_urls(self, index: LibraryIndex) -> None:
        """The whole point of the seed types: a criterion needs an address."""
        self._album(
            index,
            "Artist",
            "Album",
            last_played_at=time.time(),
            album_url="https://artist.bandcamp.com/album/thing",
        )
        seed = build_seed_profile(index).recent_albums[0]
        assert seed.album_url == "https://artist.bandcamp.com/album/thing"
        assert seed.album_artist == "Artist"

    def test_favorite_artists_derive_a_page_from_an_owned_album(
        self, index: LibraryIndex
    ) -> None:
        """bandcamp_collection stores no band URL, so the artist page comes from
        the subdomain of an album we own."""
        self._album(
            index,
            "Four Tet",
            "Pink",
            favorite=1,
            album_url="https://fourtet.bandcamp.com/album/pink",
        )
        artists = index.favorite_artists_with_pages()
        assert len(artists) == 1
        assert artists[0].artist_page == "https://fourtet.bandcamp.com/music"

    def test_custom_domain_artists_are_skipped(self, index: LibraryIndex) -> None:
        """Bandcamp Pro custom domains yield no subdomain to build from, and are
        outside the Electron relay's allowlist, so a packaged build could not fetch
        them even if we guessed a URL."""
        self._album(
            index,
            "Indie",
            "Record",
            favorite=1,
            album_url="https://music.example.com/album/record",
        )
        assert index.favorite_artists_with_pages() == []


# ---------------------------------------------------------------------------
# Provider abstraction
# ---------------------------------------------------------------------------


class _FakeSource(DiscoverySource):
    """A minimal source, standing in for what KAMP-647 will build."""

    provider_id = "fake"

    def __init__(self, *, can_save: bool = False) -> None:
        self._can_save = can_save
        self.gathered_with: RequestBudget | None = None

    @property
    def capabilities(self) -> frozenset[str]:
        # Mirrors the real shape: a capability that depends on runtime conditions
        # rather than being fixed at class-definition time.
        caps = {PREVIEW}
        if self._can_save:
            caps.add(SAVE_REMOTE)
        return frozenset(caps)

    def gather(self, profile: SeedProfile, budget: RequestBudget) -> list[Candidate]:
        self.gathered_with = budget
        if not budget.allow(ALBUM_PAGE):
            return []
        budget.consume(ALBUM_PAGE)
        return [
            Candidate(
                provider="fake",
                provider_item_id="1",
                item_url="https://example.com/a",
                criterion="also_like",
                why="because you played X",
                seed={"album_id": 1},
            )
        ]

    def resolve_preview(self, candidate: Candidate) -> PreviewStream | None:
        return PreviewStream(url="https://example.com/a.mp3")


class TestDiscoverySource:
    def test_capabilities_are_evaluated_at_call_time(self) -> None:
        """Not a class constant: capability depends on runtime state — credentials,
        the transport, what the remote service will currently accept — and a stale
        constant would render a control that silently no-ops."""
        source = _FakeSource(can_save=False)
        assert SAVE_REMOTE not in source.capabilities
        source._can_save = True
        assert SAVE_REMOTE in source.capabilities

    def test_save_remote_without_the_capability_raises(self) -> None:
        """Fails loudly rather than looking like a rejection by the remote service."""
        source = _FakeSource(can_save=False)
        candidate = Candidate(
            provider="fake", provider_item_id="1", item_url="https://example.com/a"
        )
        with pytest.raises(UnsupportedCapability):
            source.save_remote(candidate)

    def test_a_bare_source_offers_nothing_and_does_nothing(self) -> None:
        """Capabilities are opt-in. A source that declares none must not be assumed
        to preview or save just because the methods exist on the ABC."""

        class _Bare(DiscoverySource):
            provider_id = "np"

            def gather(
                self, profile: SeedProfile, budget: RequestBudget
            ) -> list[Candidate]:
                return []

        source = _Bare()
        candidate = Candidate(provider="np", provider_item_id="1", item_url="x")
        assert source.capabilities == frozenset()
        with pytest.raises(UnsupportedCapability):
            source.resolve_preview(candidate)
        with pytest.raises(UnsupportedCapability):
            source.save_remote(candidate)
        with pytest.raises(UnsupportedCapability):
            source.unsave_remote(candidate)

    def test_gather_respects_the_budget(self) -> None:
        source = _FakeSource()
        budget = SimpleBudget(limits={ALBUM_PAGE: 1})
        assert len(source.gather(SeedProfile(), budget)) == 1
        assert source.gather(SeedProfile(), budget) == []

    def test_candidate_serialises_its_seed_deterministically(self) -> None:
        candidate = Candidate(
            provider="fake",
            provider_item_id="1",
            item_url="x",
            seed={"b": 2, "a": 1},
        )
        assert candidate.seed_json() == '{"a": 1, "b": 2}'


class TestCrateBudget:
    def test_caps_carry_margin_over_the_measured_crate_cost(self) -> None:
        """KAMP-644 measured a varied crate at 3-6 requests; these are ~2x that."""
        budget = crate_budget()
        assert budget.limits[ALBUM_PAGE] >= 6
        assert budget.limits[DISCOVER_API] >= 4

    def test_collection_endpoint_is_a_tripwire_not_a_limit(self) -> None:
        """Crate building must never walk the collection endpoint — it is both the
        most expensive call and the one that rate-limits hardest. A zero cap makes
        an accidental walk fail loudly here instead of quietly earning a 429."""
        assert crate_budget().allow(FANCOLLECTION) is False

    def test_unknown_endpoint_classes_are_denied(self) -> None:
        """A new fetcher must declare its class deliberately rather than inheriting
        a permissive default."""
        assert crate_budget().allow("some_new_surface") is False

    def test_budget_is_fresh_per_crate(self) -> None:
        first = crate_budget()
        first.consume(ALBUM_PAGE, 8)
        assert first.allow(ALBUM_PAGE) is False
        assert crate_budget().allow(ALBUM_PAGE) is True


class TestSimpleBudget:
    def test_classes_are_counted_separately(self) -> None:
        """Album pages and the discover API have different real-world limits, so a
        single global counter would be wrong by construction."""
        budget = SimpleBudget(limits={ALBUM_PAGE: 1, DISCOVER_API: 3})
        budget.consume(ALBUM_PAGE)
        assert budget.allow(ALBUM_PAGE) is False
        assert budget.allow(DISCOVER_API) is True

    def test_unlisted_classes_use_the_default(self) -> None:
        budget = SimpleBudget(default_limit=2)
        budget.consume("something_new", 2)
        assert budget.allow("something_new") is False
