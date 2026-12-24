"""Structured data types for the kamp extension host.

Extensions receive and return these types exclusively — no file paths, no
database handles, no internal daemon objects.  All fields are Python primitives
so instances are picklable across the worker subprocess IPC boundary.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class TrackMetadata:
    """Canonical metadata for a single track.

    Passed to BaseTagger.tag(); the tagger returns an updated instance.
    Fields that the tagger cannot resolve should be returned unchanged.
    """

    title: str
    artist: str
    album: str
    album_artist: str
    release_date: str
    track_number: int
    mbid: str  # MusicBrainz recording MBID (per-track; used by update_metadata)
    release_mbid: str = (
        ""  # MusicBrainz release MBID (album-level; used by ArtworkQuery)
    )
    release_group_mbid: str = (
        ""  # MusicBrainz release-group MBID; Cover Art Archive fallback
    )
    genre: str = ""
    label: str = ""
    # KAMP-837: appended last and defaulted, so positional construction of
    # the fields above keeps working. 0 / "" means unknown, and the host then
    # leaves that field in the file as it is (it never forces disc 1).
    disc_number: int = 0
    total_discs: int = 0
    total_tracks: int = 0  # tracks on this track's disc (the medium)
    original_date: str = ""  # first release of the release group
    # KAMP-76: the file's length in seconds, 0.0 = unknown. Appended last and
    # defaulted like the KAMP-837 fields. The MusicBrainz tagger compares it
    # with each candidate release's track lengths.
    duration: float = 0.0


@dataclass
class ArtworkQuery:
    """Parameters passed to BaseArtworkSource.fetch().

    Provides enough context for an artwork source to locate the correct
    image without receiving any file path or internal database handle.

    ``min_dimension`` and ``max_bytes`` express the caller's quality floor:
    the source should only return images that are at least *min_dimension* ×
    *min_dimension* pixels and at most *max_bytes* in size (resizing if
    necessary).  0 means "no constraint" — sources may ignore unset bounds.
    """

    mbid: str  # MusicBrainz release MBID
    release_group_mbid: str
    album: str
    artist: str
    min_dimension: int = 0  # minimum pixel width/height; 0 = unconstrained
    max_bytes: int = 0  # maximum image size in bytes; 0 = unconstrained


@dataclass
class ArtworkResult:
    """Artwork returned by BaseArtworkSource.fetch().

    image_bytes is the raw image data; mime_type is "image/jpeg" or
    "image/png".  The host is responsible for embedding the bytes into
    audio files — the extension never touches the filesystem.
    """

    image_bytes: bytes
    mime_type: str
