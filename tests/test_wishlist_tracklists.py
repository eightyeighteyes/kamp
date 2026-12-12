"""WishlistTracklists: a wishlist album's track list, fetched on demand (KAMP-808).

Against a real LibraryIndex, so the owned-release filter and the walked-row
host trust are the real SQL. The source is a fake: the network boundary.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from kamp_core.library import LibraryIndex
from kamp_daemon.bandcamp import AlbumTrack
from kamp_daemon.discovery_sources import RateLimitedError, TracklistUnavailable
from kamp_daemon.wishlist import WishlistTracklists

BC_URL = "https://artist.bandcamp.com/album/x"
CUSTOM_URL = "https://music.artist-domain.com/album/x"


def _track(
    n: int, stream: str | None = "https://t4.bcbits.com/s?ts=10000"
) -> AlbumTrack:
    return AlbumTrack(
        track_num=n,
        title=f"T{n}",
        duration=60.0,
        stream_url=stream,
        status="playable" if stream else "not_streamable",
        position=n,
    )


class FakeSource:
    def __init__(self, result: Any = None) -> None:
        self.calls: list[str] = []
        self.result = result if result is not None else [_track(1), _track(2)]
        self.gate: threading.Event | None = None
        self.allowed: list[bool] = []

    def album_tracklist(
        self, url: str, *, url_allowed: Callable[[str], bool]
    ) -> list[AlbumTrack]:
        self.calls.append(url)
        self.allowed.append(url_allowed(url))
        if self.gate is not None:
            self.gate.wait(5)
        if isinstance(self.result, BaseException):
            raise self.result
        return list(self.result)


@pytest.fixture()
def index(tmp_path: Path) -> Iterator[LibraryIndex]:
    idx = LibraryIndex(tmp_path / "library.db")
    yield idx
    idx.close()


def _seed(
    index: LibraryIndex,
    tralbum_id: str = "1",
    *,
    url: str = BC_URL,
    walked_at: float | None = 100.0,
    tralbum_type: str = "a",
) -> None:
    index.upsert_wishlist_items(
        [{"tralbum_id": tralbum_id, "tralbum_type": tralbum_type, "item_url": url}],
        walked_at=walked_at,
    )


def _lists(
    index: LibraryIndex,
    source: FakeSource | None,
    clock: list[float] | None = None,
) -> WishlistTracklists:
    t = clock if clock is not None else [1000.0]
    return WishlistTracklists(index, lambda: source, now=lambda: t[0])


class TestLookupComesFirst:
    def test_an_unknown_pair_is_not_found_without_a_request(self, index: Any) -> None:
        source = FakeSource()
        assert _lists(index, source).get("404", "a").status == "not_found"
        assert source.calls == []

    def test_a_bought_release_is_not_found_even_with_a_warm_cache(
        self, index: Any
    ) -> None:
        """The purchase lands in the collection; the album page must not
        outlive it, whatever was cached."""
        _seed(index)
        source = FakeSource()
        lists = _lists(index, source)
        assert lists.get("1", "a").status == "ok"
        index.upsert_collection_item("900", mode="remote", tralbum_id="1")
        assert lists.get("1", "a").status == "not_found"
        assert len(source.calls) == 1

    def test_a_row_without_a_url_has_no_link(self, index: Any) -> None:
        index.add_wishlist_item("2", "a")  # a Crate add carries no URL here
        source = FakeSource()
        assert _lists(index, source).get("2", "a").status == "no_link"
        assert source.calls == []


class TestHostPolicy:
    def test_a_bandcamp_host_is_fetched(self, index: Any) -> None:
        _seed(index)
        source = FakeSource()
        assert _lists(index, source).get("1", "a").status == "ok"
        assert source.allowed == [True]

    def test_a_walked_custom_domain_is_fetched(self, index: Any) -> None:
        """KAMP-813: the custom domain of a walked row is trusted."""
        _seed(index, url=CUSTOM_URL, walked_at=100.0)
        source = FakeSource()
        assert _lists(index, source).get("1", "a").status == "ok"

    def test_an_unwalked_custom_domain_is_blocked_without_a_request(
        self, index: Any
    ) -> None:
        """A row no walk stamped may carry a scraped URL (KAMP-806)."""
        _seed(index, url=CUSTOM_URL, walked_at=None)
        source = FakeSource()
        assert _lists(index, source).get("1", "a").status == "host_blocked"
        assert source.calls == []

    def test_a_malformed_url_is_blocked(self, index: Any) -> None:
        _seed(index, url="https://evil.com\\@artist.bandcamp.com/album/x")
        source = FakeSource()
        assert _lists(index, source).get("1", "a").status == "host_blocked"
        assert source.calls == []


class TestCache:
    def test_a_reopen_is_served_from_the_cache(self, index: Any) -> None:
        _seed(index)
        source = FakeSource()
        lists = _lists(index, source)
        first = lists.get("1", "a")
        second = lists.get("1", "a")
        assert [t.track_num for t in second.tracks] == [1, 2]
        assert first.tracks == second.tracks
        assert len(source.calls) == 1

    def test_the_cache_expires_after_an_hour(self, index: Any) -> None:
        _seed(index)
        source = FakeSource([_track(1, stream=None)])  # no stream: TTL governs
        clock = [1000.0]
        lists = _lists(index, source, clock)
        lists.get("1", "a")
        clock[0] += 3600 + 1
        lists.get("1", "a")
        assert len(source.calls) == 2

    def test_the_cache_never_outlives_a_stream_url(self, index: Any) -> None:
        """KAMP-809 reads these stream URLs; a cached dead one is a silent
        playback failure. ts=1000 means it expires at 1000 + 86400."""
        _seed(index)
        source = FakeSource([_track(1, stream="https://t4.bcbits.com/s?ts=1000")])
        clock = [1000.0 + 86400 - 10]
        lists = _lists(index, source, clock)
        lists.get("1", "a")
        clock[0] += 20  # past the stream's expiry, well inside the hour
        lists.get("1", "a")
        assert len(source.calls) == 2

    def test_a_new_url_from_a_walk_is_a_new_entry(self, index: Any) -> None:
        _seed(index)
        source = FakeSource()
        lists = _lists(index, source)
        lists.get("1", "a")
        _seed(index, url="https://artist.bandcamp.com/album/renamed")
        lists.get("1", "a")
        assert source.calls == [BC_URL, "https://artist.bandcamp.com/album/renamed"]

    def test_failures_are_not_cached(self, index: Any) -> None:
        _seed(index)
        source = FakeSource(TracklistUnavailable("http_500"))
        lists = _lists(index, source)
        assert lists.get("1", "a").status == "unavailable"
        source.result = [_track(1)]
        assert lists.get("1", "a").status == "ok"
        assert len(source.calls) == 2

    def test_the_cache_is_bounded(self, index: Any) -> None:
        source = FakeSource()
        lists = _lists(index, source)
        for i in range(WishlistTracklists.MAX_ENTRIES + 5):
            _seed(index, str(i), url=f"https://a.bandcamp.com/album/{i}")
            lists.get(str(i), "a")
        assert len(lists._cache) == WishlistTracklists.MAX_ENTRIES
        # The oldest went first: asking for it again costs a request.
        before = len(source.calls)
        lists.get("0", "a")
        assert len(source.calls) == before + 1


class TestOutcomes:
    def test_no_source_is_not_connected(self, index: Any) -> None:
        _seed(index)
        assert _lists(index, None).get("1", "a").status == "not_connected"

    def test_a_rate_limit_carries_its_retry_after(self, index: Any) -> None:
        _seed(index)
        source = FakeSource(RateLimitedError("429", retry_after=42.0))
        result = _lists(index, source).get("1", "a")
        assert (result.status, result.retry_after) == ("rate_limited", 42.0)

    def test_an_unusable_page_is_unavailable_with_its_reason(self, index: Any) -> None:
        _seed(index)
        source = FakeSource(TracklistUnavailable("no_tralbum"))
        result = _lists(index, source).get("1", "a")
        assert (result.status, result.reason) == ("unavailable", "no_tralbum")

    def test_an_unexpected_error_is_unavailable_not_raised(self, index: Any) -> None:
        _seed(index)
        result = _lists(index, FakeSource(ValueError("boom"))).get("1", "a")
        assert result.status == "unavailable"

    def test_the_result_carries_the_item_url(self, index: Any) -> None:
        _seed(index)
        assert _lists(index, FakeSource()).get("1", "a").item_url == BC_URL


class TestMaterialize:
    def test_ok_writes_rows_and_returns_their_ids(self, index: Any) -> None:
        _seed(index)
        result = _lists(index, FakeSource()).materialize("1", "a")
        assert result["status"] == "ok"
        assert [t["position"] for t in result["tracks"]] == [1, 2]
        ids = [t["id"] for t in result["tracks"]]
        track = index.get_track_by_id(ids[0])
        assert track is not None and track.is_available
        assert track.stream_url == "https://t4.bcbits.com/s?ts=10000"

    def test_uses_the_cached_page_not_a_second_fetch(self, index: Any) -> None:
        _seed(index)
        source = FakeSource()
        lists = _lists(index, source)
        lists.get("1", "a")  # the album page opened
        lists.materialize("1", "a")  # then Play
        assert len(source.calls) == 1

    def test_a_refusal_passes_through_and_writes_nothing(self, index: Any) -> None:
        _seed(index)
        source = FakeSource(RateLimitedError("429", retry_after=9.0))
        result = _lists(index, source).materialize("1", "a")
        assert (result["status"], result["retry_after"]) == ("rate_limited", 9.0)
        assert index._conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 0

    def test_not_found_writes_nothing(self, index: Any) -> None:
        result = _lists(index, FakeSource()).materialize("404", "a")
        assert result["status"] == "not_found"


class TestRefreshStream:
    def test_refetches_once_and_returns_that_positions_url(self, index: Any) -> None:
        _seed(index)
        source = FakeSource()
        lists = _lists(index, source)
        lists.get("1", "a")
        source.result = [
            _track(1, stream="https://t4.bcbits.com/new1?ts=20000"),
            _track(2, stream="https://t4.bcbits.com/new2?ts=20000"),
        ]
        refreshed = lists.refresh_stream("1", "a", 2)
        assert refreshed == ("https://t4.bcbits.com/new2?ts=20000", 20000 + 86400)
        assert len(source.calls) == 2  # the cached page was dropped, not reused

    def test_a_bought_album_still_refreshes(self, index: Any) -> None:
        """Queued before the purchase, played after it: same page, same URL."""
        _seed(index)
        index.upsert_collection_item("900", mode="remote", tralbum_id="1")
        assert _lists(index, FakeSource()).refresh_stream("1", "a", 1) is not None

    def test_a_cooldown_fails_safe(self, index: Any) -> None:
        _seed(index)
        source = FakeSource(RateLimitedError("429", retry_after=30.0))
        assert _lists(index, source).refresh_stream("1", "a", 1) is None

    def test_an_unwalked_custom_domain_is_refused_unfetched(self, index: Any) -> None:
        _seed(index, url=CUSTOM_URL, walked_at=None)
        source = FakeSource()
        assert _lists(index, source).refresh_stream("1", "a", 1) is None
        assert source.calls == []

    def test_a_position_with_no_stream_is_none(self, index: Any) -> None:
        _seed(index)
        source = FakeSource([_track(1, stream=None)])
        assert _lists(index, source).refresh_stream("1", "a", 1) is None

    def test_a_gone_row_is_none(self, index: Any) -> None:
        assert _lists(index, FakeSource()).refresh_stream("404", "a", 1) is None


class TestPayload:
    def test_the_plain_dict_carries_no_stream_url(self, index: Any) -> None:
        """Defence in depth: the endpoint whitelists fields too, but the
        adapter never hands the stream URL across in the first place."""
        _seed(index)
        payload = _lists(index, FakeSource()).get("1", "a").to_dict()
        assert payload["status"] == "ok"
        assert payload["item_url"] == BC_URL
        assert payload["tracks"][0] == {
            "position": 1,
            "track_num": 1,
            "title": "T1",
            "duration": 60.0,
            "status": "playable",
        }
        assert "bcbits" not in repr(payload)


class TestInFlightDedupe:
    def test_concurrent_opens_share_one_request(self, index: Any) -> None:
        """StrictMode mounts twice; a quick reopen races the first fetch. Both
        must land on one request to the endpoint that limits hardest."""
        _seed(index)
        source = FakeSource()
        source.gate = threading.Event()
        lists = _lists(index, source)
        results: list[str] = []

        def open_page() -> None:
            results.append(lists.get("1", "a").status)

        threads = [threading.Thread(target=open_page) for _ in range(4)]
        for th in threads:
            th.start()
        # Let every thread reach the fetch or the wait before releasing it.
        for _ in range(100):
            if source.calls:
                break
            threading.Event().wait(0.01)
        threading.Event().wait(0.1)
        source.gate.set()
        for th in threads:
            th.join(5)
        assert results == ["ok"] * 4
        assert len(source.calls) == 1

    def test_a_failed_leader_is_shared_by_its_followers(self, index: Any) -> None:
        _seed(index)
        source = FakeSource(RateLimitedError("429", retry_after=30.0))
        source.gate = threading.Event()
        lists = _lists(index, source)
        results: list[str] = []

        def open_page() -> None:
            results.append(lists.get("1", "a").status)

        threads = [threading.Thread(target=open_page) for _ in range(3)]
        for th in threads:
            th.start()
        for _ in range(100):
            if source.calls:
                break
            threading.Event().wait(0.01)
        threading.Event().wait(0.1)
        source.gate.set()
        for th in threads:
            th.join(5)
        assert results == ["rate_limited"] * 3
        assert len(source.calls) == 1
