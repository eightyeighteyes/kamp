"""The reference state: what Picard's rules would tag each album as (KAMP-834).

Runs in the harness parent. Real albums are looked up through the run's
MusicBrainz cache server with musicbrainzngs (the product's own client and
parser); the control albums come from an in-memory catalogue, so they need
no network at all. Both feed the same ``kamp_core.release_match`` code.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, Protocol, Sequence

import musicbrainzngs
import musicbrainzngs.mbxml as mbxml

from kamp_core.album_tags import TrackTags
from kamp_core.release_match import cluster_metadata, pick_release, reference_tags
from kamp_core.tag_compare import ReferenceInfo

from .standin import Catalogue

#: How many release candidates a lookup scores. Picard asks for 25.
SEARCH_LIMIT = 25

#: What a full lookup includes: tracks, recordings, credits, release group.
LOOKUP_INCLUDES = ["artists", "recordings", "release-groups", "media", "artist-credits"]

_LUCENE_SPECIAL = re.compile(r'([+\-&|!(){}\[\]\^"~*?:\\/])')


class ReleaseSource(Protocol):
    def search(self, artist: str, album: str) -> list[dict[str, Any]]: ...

    def lookup(self, mbid: str) -> dict[str, Any] | None: ...


class MusicBrainzSource:
    """musicbrainzngs against the run's cache server (never the real host:
    :func:`musicbrainzngs_at` points it at loopback first)."""

    def __init__(self) -> None:
        self.errors: list[str] = []

    def search(self, artist: str, album: str) -> list[dict[str, Any]]:
        fields = {"release": album}
        if artist:
            fields["artist"] = artist
        try:
            found = musicbrainzngs.search_releases(limit=SEARCH_LIMIT, **fields)
        except musicbrainzngs.WebServiceError as exc:
            self.errors.append(f"search failed: {exc}")
            return []
        releases: list[dict[str, Any]] = found.get("release-list", [])
        return releases

    def lookup(self, mbid: str) -> dict[str, Any] | None:
        try:
            found = musicbrainzngs.get_release_by_id(mbid, includes=LOOKUP_INCLUDES)
        except musicbrainzngs.WebServiceError as exc:
            self.errors.append(f"lookup failed: {exc}")
            return None
        release: dict[str, Any] = found["release"]
        return release


class CatalogueSource:
    """An in-memory catalogue, parsed by musicbrainzngs like a response."""

    def __init__(self, catalogue: Catalogue) -> None:
        self.catalogue = catalogue

    def search(self, artist: str, album: str) -> list[dict[str, Any]]:
        def term(key: str, value: str) -> str:
            # musicbrainzngs' own escaping; no backslash inside the f-string
            # (CI runs Python 3.11).
            escaped = _LUCENE_SPECIAL.sub(r"\\\1", value).lower()
            return f"{key}:({escaped})"

        query = term("release", album) + (
            f" {term('artist', artist)}" if artist else ""
        )
        found = mbxml.parse_message(self.catalogue.search_releases_xml(query))
        releases: list[dict[str, Any]] = found.get("release-list", [])
        return releases

    def lookup(self, mbid: str) -> dict[str, Any] | None:
        # The same includes as a real lookup, so the body carries track
        # credits exactly as MusicBrainzSource's would (KAMP-866).
        body = self.catalogue.release_xml(mbid, inc=LOOKUP_INCLUDES)
        if body is None:
            return None
        release: dict[str, Any] = mbxml.parse_message(body)["release"]
        return release


@contextmanager
def musicbrainzngs_at(port: int) -> Iterator[None]:
    """Point musicbrainzngs at the loopback cache, restoring it afterwards.

    musicbrainzngs keeps its host, identity and rate limit as module
    globals; a harness run inside a test must leave them as it found them.
    The identity only reaches the cache, which uses the user's own.
    """
    mb: Any = musicbrainzngs.musicbrainz
    saved = (mb.hostname, mb.https, mb._useragent, mb.do_rate_limit)
    musicbrainzngs.set_useragent("kamp-tagcompare-reference", "0", "loopback-only")
    musicbrainzngs.set_hostname(f"127.0.0.1:{port}", use_https=False)
    musicbrainzngs.set_rate_limit(False)  # the cache limits the upstream
    try:
        yield
    finally:
        mb.hostname, mb.https, mb._useragent, mb.do_rate_limit = saved


@dataclass(frozen=True)
class AlbumReference:
    info: ReferenceInfo
    tracks: list[TrackTags]
    release_id: str = ""


def reference_for(
    original: Sequence[TrackTags], source: ReleaseSource
) -> AlbumReference:
    """Cluster, search, choose and map one album; unmatched says why."""
    cluster = cluster_metadata(original)
    if cluster.unmatched_reason:
        return AlbumReference(ReferenceInfo(False, None, cluster.unmatched_reason), [])
    candidates = source.search(cluster.albumartist, cluster.album)
    chosen, score, reason = pick_release(cluster, candidates)
    if chosen is None:
        return AlbumReference(ReferenceInfo(False, score or None, reason), [])
    release = source.lookup(str(chosen["id"]))
    if release is None:
        return AlbumReference(ReferenceInfo(False, score, "release lookup failed"), [])
    count = sum(len(m.get("track-list", [])) for m in release.get("medium-list", []))
    info = ReferenceInfo(
        True, score, "", track_count_matches=count == cluster.totaltracks
    )
    return AlbumReference(info, reference_tags(original, release), str(release["id"]))
