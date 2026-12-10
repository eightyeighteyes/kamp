"""Tests for the relay host rules in kamp_core.proxy_hosts (KAMP-638)."""

from __future__ import annotations

import pytest

from kamp_core.proxy_hosts import (
    ALLOWED_PROXY_HOSTS,
    proxy_host_allowed,
    strict_https_host,
)


class TestStrictHttpsHost:
    @pytest.mark.parametrize(
        "url, host",
        [
            ("https://bandcamp.com/api/x", "bandcamp.com"),
            ("https://Music.ACampbellPayne.com/album/a", "music.acampbellpayne.com"),
            ("https://f4.bcbits.com/img/a0_10.jpg?x=1#y", "f4.bcbits.com"),
        ],
    )
    def test_accepts_plain_https_hosts(self, url: str, host: str) -> None:
        assert strict_https_host(url) == host

    @pytest.mark.parametrize(
        "url",
        [
            "http://bandcamp.com/",  # cookies and content on a plaintext hop
            "https://bandcamp.com:8443/",  # explicit port
            "https://user@bandcamp.com/",  # userinfo
            "https://bandcamp.com@evil.com/",
            # Python reads this host as bandcamp.com; Chromium treats '\' as a
            # path separator and requests evil.com. The relay must never accept
            # a URL the two parsers disagree on.
            "https://evil.com\\@bandcamp.com/",
            "https://bandcamp.com\\evil.com/",
            "https://bandcamp%2ecom/",  # percent-encoded host
            "https://bandcamp.com./",  # trailing dot
            "https://[::1]/",
            "https:///no-host",
            "ftp://bandcamp.com/",
            "",
            "not a url",
        ],
    )
    def test_rejects_anything_ambiguous(self, url: str) -> None:
        assert strict_https_host(url) is None


class TestProxyHostAllowed:
    def test_static_hosts_keep_subdomain_rule(self) -> None:
        assert proxy_host_allowed("bandcamp.com", ALLOWED_PROXY_HOSTS, frozenset())
        assert proxy_host_allowed(
            "artist.bandcamp.com", ALLOWED_PROXY_HOSTS, frozenset()
        )
        assert not proxy_host_allowed(
            "evilbandcamp.com", ALLOWED_PROXY_HOSTS, frozenset()
        )

    def test_collection_hosts_are_exact_match_only(self) -> None:
        # An apex in the collection must not admit every subdomain of a domain
        # the artist controls.
        collection = frozenset({"snappedankles.com"})
        assert proxy_host_allowed("snappedankles.com", ALLOWED_PROXY_HOSTS, collection)
        assert not proxy_host_allowed(
            "evil.snappedankles.com", ALLOWED_PROXY_HOSTS, collection
        )

    def test_unknown_host_rejected(self) -> None:
        collection = frozenset({"music.acampbellpayne.com"})
        assert not proxy_host_allowed(
            "evil.example.com", ALLOWED_PROXY_HOSTS, collection
        )
