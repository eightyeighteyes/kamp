"""Wishlist REST + WS surface tests (KAMP-806).

Like the Crate's, these register the routes on a bare FastAPI app with a
recording broadcast, so the WS snapshot is inspectable. One test goes through
``create_app`` to prove the routes are wired and covered by the auth
middleware, and that a read never reaches the walk.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kamp_core.library import LibraryIndex
from kamp_core.wishlist_api import WISHLIST_EVENT, register_wishlist_routes


@pytest.fixture
def index(tmp_path: Path) -> Iterator[LibraryIndex]:
    idx = LibraryIndex(tmp_path / "library.db")
    yield idx
    idx.close()


def _seed(index: LibraryIndex, *rows: dict[str, Any], walked_at: float = 100.0) -> None:
    index.upsert_wishlist_items(list(rows), walked_at=walked_at)


def _row(
    tralbum_id: str, added: str = "01 Feb 2026 10:00:00 GMT", **kw: str
) -> dict[str, Any]:
    return {
        "tralbum_id": tralbum_id,
        "tralbum_type": kw.get("tralbum_type", "a"),
        "band_name": "A Band",
        "item_title": f"Title {tralbum_id}",
        "item_url": f"https://b.bandcamp.com/album/{tralbum_id}",
        "item_art_id": kw.get("item_art_id", "1234"),
        "added": added,
    }


class _Harness:
    def __init__(
        self,
        index: LibraryIndex,
        art_cache_dir: Path | None = None,
        art_bytes: bytes | None = b"JPEGDATA",
    ) -> None:
        self.events: list[dict[str, Any]] = []
        self.fetched: list[str] = []
        self.art_bytes = art_bytes
        self.app = FastAPI()

        def _fetch(url: str) -> bytes | None:
            self.fetched.append(url)
            return self.art_bytes

        register_wishlist_routes(
            self.app,
            index=index,
            broadcast=self.events.append,
            art_cache_dir=art_cache_dir,
            fetch_bytes=_fetch,
        )
        self.client = TestClient(self.app)


class TestRead:
    def test_rows_newest_first_with_type_and_art_url(self, index: LibraryIndex) -> None:
        _seed(
            index,
            _row("1", "15 Jan 2026 10:00:00 GMT"),
            _row("2", "01 Feb 2026 10:00:00 GMT", tralbum_type="t"),
        )
        body = _Harness(index).client.get("/api/v1/wishlist").json()
        ids = [i["tralbum_id"] for i in body["items"]]
        assert ids == ["2", "1"]
        first = body["items"][0]
        assert first["tralbum_type"] == "t"
        assert first["band_name"] == "A Band"
        assert first["item_url"] == "https://b.bandcamp.com/album/2"
        assert first["added_at"] is not None
        assert first["art_url"] == "/api/v1/wishlist/art?tralbum_id=2&tralbum_type=t"

    def test_an_item_with_no_art_id_has_no_art_url(self, index: LibraryIndex) -> None:
        _seed(index, _row("1", item_art_id=""))
        (item,) = _Harness(index).client.get("/api/v1/wishlist").json()["items"]
        assert item["art_url"] is None

    def test_owned_releases_are_not_listed(self, index: LibraryIndex) -> None:
        _seed(index, _row("1"), _row("2"))
        index.upsert_collection_item("900", mode="remote", tralbum_id="2")
        items = _Harness(index).client.get("/api/v1/wishlist").json()["items"]
        assert [i["tralbum_id"] for i in items] == ["1"]

    def test_walked_at_reports_staleness(self, index: LibraryIndex) -> None:
        """None means never walked; the view tells that apart from "empty"."""
        h = _Harness(index)
        assert h.client.get("/api/v1/wishlist").json() == {
            "items": [],
            "walked_at": None,
        }
        index.set_wishlist_walked_at(1234.5)
        assert h.client.get("/api/v1/wishlist").json()["walked_at"] == 1234.5


class TestSnapshot:
    def test_publish_broadcasts_the_same_shape_as_the_read(
        self, index: LibraryIndex
    ) -> None:
        _seed(index, _row("1"))
        h = _Harness(index)
        h.app.state.wishlist_publish()
        (event,) = h.events
        assert event["type"] == WISHLIST_EVENT
        rest = {k: v for k, v in event.items() if k != "type"}
        assert rest == h.client.get("/api/v1/wishlist").json()


class TestArt:
    def test_art_comes_from_the_cdn_by_art_id_and_is_cached(
        self, index: LibraryIndex, tmp_path: Path
    ) -> None:
        _seed(index, _row("1", item_art_id="987"))
        h = _Harness(index, art_cache_dir=tmp_path / "art")
        url = "/api/v1/wishlist/art?tralbum_id=1&tralbum_type=a"
        first = h.client.get(url)
        assert first.status_code == 200
        assert first.content == b"JPEGDATA"
        assert h.fetched == ["https://f4.bcbits.com/img/a987_10.jpg"]
        # Second read is served from disk.
        assert h.client.get(url).status_code == 200
        assert len(h.fetched) == 1

    def test_the_full_size_rendition_can_be_asked_for(
        self, index: LibraryIndex, tmp_path: Path
    ) -> None:
        _seed(index, _row("1", item_art_id="987"))
        h = _Harness(index, art_cache_dir=tmp_path / "art")
        h.client.get("/api/v1/wishlist/art?tralbum_id=1&tralbum_type=a&s=0")
        assert h.fetched == ["https://f4.bcbits.com/img/a987_0.jpg"]

    def test_an_unknown_size_is_refused(
        self, index: LibraryIndex, tmp_path: Path
    ) -> None:
        _seed(index, _row("1"))
        h = _Harness(index, art_cache_dir=tmp_path / "art")
        r = h.client.get("/api/v1/wishlist/art?tralbum_id=1&tralbum_type=a&s=5")
        assert r.status_code == 400
        assert h.fetched == []

    def test_an_unknown_item_is_404_without_a_fetch(
        self, index: LibraryIndex, tmp_path: Path
    ) -> None:
        h = _Harness(index, art_cache_dir=tmp_path / "art")
        r = h.client.get("/api/v1/wishlist/art?tralbum_id=1&tralbum_type=a")
        assert r.status_code == 404
        assert h.fetched == []

    def test_a_non_numeric_art_id_is_never_fetched(
        self, index: LibraryIndex, tmp_path: Path
    ) -> None:
        """item_art_id is remote data spliced into a URL the daemon fetches."""
        _seed(index, _row("1", item_art_id="1/../../evil"))
        h = _Harness(index, art_cache_dir=tmp_path / "art")
        r = h.client.get("/api/v1/wishlist/art?tralbum_id=1&tralbum_type=a")
        assert r.status_code == 404
        assert h.fetched == []

    def test_a_cdn_miss_is_404(self, index: LibraryIndex, tmp_path: Path) -> None:
        _seed(index, _row("1"))
        h = _Harness(index, art_cache_dir=tmp_path / "art", art_bytes=None)
        r = h.client.get("/api/v1/wishlist/art?tralbum_id=1&tralbum_type=a")
        assert r.status_code == 404


class TestThroughCreateApp:
    def test_the_routes_are_wired_and_authenticated(self, index: LibraryIndex) -> None:
        from unittest.mock import MagicMock

        from kamp_core.playback import PlaybackQueue
        from kamp_core.server import create_app

        _seed(index, _row("1"))
        app = create_app(
            library_path=None,
            index=index,
            engine=MagicMock(),
            queue=PlaybackQueue(),
            auth_token="secret",
        )
        client = TestClient(app)
        assert client.get("/api/v1/wishlist").status_code == 401
        r = client.get("/api/v1/wishlist", headers={"X-Kamp-Token": "secret"})
        assert r.status_code == 200
        assert [i["tralbum_id"] for i in r.json()["items"]] == ["1"]

    def test_reading_the_wishlist_never_walks_it(
        self, index: LibraryIndex, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The walk hits the fancollection family behind the KAMP-637/639 429
        cascade. A read must never start one -- including a stale read, which
        is exactly when it would be tempting."""
        from unittest.mock import MagicMock

        import kamp_daemon.wishlist as wishlist_mod
        from kamp_core.playback import PlaybackQueue
        from kamp_core.server import create_app

        walks: list[Any] = []
        monkeypatch.setattr(
            wishlist_mod, "walk_wishlist", lambda *a, **k: walks.append(a)
        )
        monkeypatch.setattr(
            wishlist_mod.WishlistWalker,
            "refresh",
            lambda *a, **k: walks.append(a),
        )
        _seed(index, _row("1"))
        index.set_wishlist_walked_at(1.0)  # ancient: as stale as it gets
        app = create_app(
            library_path=None, index=index, engine=MagicMock(), queue=PlaybackQueue()
        )
        client = TestClient(app)
        for _ in range(3):
            assert client.get("/api/v1/wishlist").status_code == 200
        assert walks == []
