"""Wishlist track identity and host trust, shared by daemon and server (KAMP-809)."""

from __future__ import annotations

from pathlib import Path
from typing import Iterator

import pytest

from kamp_core.library import LibraryIndex
from kamp_core.wishlist_identity import (
    WISHLIST_PROVIDER,
    parse_wishlist_uri,
    provider_item_id,
    wishlist_track_uri,
    wishlist_url_allowed,
)


@pytest.fixture()
def index(tmp_path: Path) -> Iterator[LibraryIndex]:
    idx = LibraryIndex(tmp_path / "library.db")
    yield idx
    idx.close()


def test_the_uri_round_trips() -> None:
    uri = wishlist_track_uri("a", "1003242287", 4)
    assert uri == "bandcamp://wishlist/a1003242287/4"
    assert parse_wishlist_uri(uri) == ("a", "1003242287", 4)


def test_the_type_is_part_of_the_identity() -> None:
    assert parse_wishlist_uri(wishlist_track_uri("t", "5", 1)) == ("t", "5", 1)
    assert provider_item_id("t", "5") != provider_item_id("a", "5")


def test_the_provider_item_id_is_never_numeric() -> None:
    """The view derives sale_item_id from provider_item_id regardless of
    provider. A non-numeric id can never equal a real sale_item_id, which the
    scan's loose-single reconcile and the v46 collapse key on."""
    assert not provider_item_id("a", "380710164").isdigit()
    assert WISHLIST_PROVIDER == "bandcamp_wishlist"


@pytest.mark.parametrize(
    "uri",
    [
        "bandcamp://380710164/2",  # a collection stream
        "bandcamp://wishlist/x5/1",  # unknown type
        "bandcamp://wishlist/a/1",  # no id
        "bandcamp://wishlist/a5/0",  # positions start at 1
        "bandcamp://wishlist/a5/two",
        "bandcamp://wishlist/a5",
        "/Music/a.mp3",
        "",
    ],
)
def test_anything_else_is_not_a_wishlist_uri(uri: str) -> None:
    assert parse_wishlist_uri(uri) is None


def test_slash_variants_from_path_normalisation_still_parse() -> None:
    """Path() on POSIX collapses bandcamp:// to bandcamp:/ (KAMP-552)."""
    assert parse_wishlist_uri("bandcamp:/wishlist/a5/2") == ("a", "5", 2)
    assert parse_wishlist_uri("bandcamp:\\wishlist\\a5\\2") == ("a", "5", 2)


class TestHostTrust:
    def test_a_bandcamp_host_is_trusted(self, index: LibraryIndex) -> None:
        assert wishlist_url_allowed(index, "https://artist.bandcamp.com/album/x")

    def test_a_walked_custom_domain_is_trusted(self, index: LibraryIndex) -> None:
        index.upsert_wishlist_items(
            [{"tralbum_id": "1", "item_url": "https://music.custom.com/album/x"}],
            walked_at=100.0,
        )
        assert wishlist_url_allowed(index, "https://music.custom.com/album/x")

    def test_an_unwalked_custom_domain_is_not(self, index: LibraryIndex) -> None:
        index.add_wishlist_item("1", "a", item_url="https://music.custom.com/album/x")
        assert not wishlist_url_allowed(index, "https://music.custom.com/album/x")

    @pytest.mark.parametrize(
        "url",
        [
            "http://artist.bandcamp.com/album/x",
            "https://evil.com\\@artist.bandcamp.com/album/x",
            "",
        ],
    )
    def test_a_malformed_url_is_not(self, index: LibraryIndex, url: str) -> None:
        assert not wishlist_url_allowed(index, url)
