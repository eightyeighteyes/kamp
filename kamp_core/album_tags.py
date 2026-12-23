"""Per-track tags and the per-album metrics a music player would show (KAMP-834).

The tag-compare harness (``scripts/harness/tagcompare``) reads every file into
a :class:`TrackTags` once per state (the original files, what Kamp wrote, and a
Picard-rule reference), then measures each album with the functions below.
KAMP-835's normaliser builds on the same type and metrics, so its
before/after numbers are measured exactly the way the baseline was.

Everything here is pure: no file or network I/O, so it runs in CI and in the
harness parent alike.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

#: The fields compared across states, in report order. Every name is a
#: :class:`TrackTags` attribute. ReplayGain, artwork and genres are left out
#: on purpose: they are not part of "does the album show up as one album".
COMPARED_FIELDS: tuple[str, ...] = (
    "album",
    "album_artist",
    "artist",
    "title",
    "track_number",
    "track_total",
    "disc_number",
    "disc_total",
    "date",
    "original_date",
    "release_mbid",
    "release_group_mbid",
    "recording_mbid",
)


@dataclass(frozen=True)
class TrackTags:
    """One file's tags as a player would read them.

    ``read_ok=False`` means the file could not be read: every other field is
    *unknown*, not blank, and the metrics skip the track instead of counting
    it as missing data (the KAMP-798 rule: a failed read never becomes an
    empty tag).

    ``compilation``, ``sale_item_id`` and ``filename_stem`` are not compared;
    they are carried for KAMP-835, which must leave Bandcamp-provenance
    albums alone and may derive a missing track number from the file name.
    """

    rel_path: str
    harness_id: str = ""
    album: str = ""
    album_artist: str = ""
    artist: str = ""
    title: str = ""
    track_number: int | None = None
    track_total: int | None = None
    disc_number: int | None = None
    disc_total: int | None = None
    date: str = ""
    original_date: str = ""
    release_mbid: str = ""
    release_group_mbid: str = ""
    recording_mbid: str = ""
    duration: float | None = None
    compilation: bool | None = None
    sale_item_id: str = ""
    filename_stem: str = ""
    read_ok: bool = True

    @property
    def shown_album_artist(self) -> str:
        """The album artist a player shows: TPE2, else the track artist."""
        return self.album_artist or self.artist


_WS = re.compile(r"\s+")
_YEAR = re.compile(r"^(\d{4})")


def normalize_text(value: str) -> str:
    """Compare-form of a tag: NFC, collapsed whitespace, case-folded.

    NFC first, so a decomposed accent (common in files tagged on macOS)
    equals its precomposed form.
    """
    return _WS.sub(" ", unicodedata.normalize("NFC", value)).strip().casefold()


def year_of(date: str) -> str:
    """The four-digit year a date starts with, or "" when it has none."""
    match = _YEAR.match(date.strip())
    return match.group(1) if match else ""


def _readable(tracks: Iterable[TrackTags]) -> list[TrackTags]:
    return [t for t in tracks if t.read_ok]


def player_split_groups(tracks: Sequence[TrackTags]) -> int:
    """How many extra albums a player shows for what should be one album.

    0 means the tracks group as a single album. A player groups on album,
    album artist, release MBID and disc total; within one disc it also splits
    tracks whose track totals disagree. Track totals are compared per disc
    because a two-disc release legitimately has a different total per disc.
    """
    groups: dict[
        tuple[str, str, str, int | None], dict[int | None, set[int | None]]
    ] = defaultdict(lambda: defaultdict(set))
    for t in _readable(tracks):
        key = (
            normalize_text(t.album),
            normalize_text(t.shown_album_artist),
            t.release_mbid.strip().lower(),
            t.disc_total,
        )
        groups[key][t.disc_number].add(t.track_total)
    if not groups:
        return 0
    extra = len(groups) - 1
    for discs in groups.values():
        for totals in discs.values():
            extra += len(totals) - 1
    return extra


def missing_track_numbers(tracks: Sequence[TrackTags]) -> int:
    """Readable tracks with no usable track number (absent or 0)."""
    return sum(1 for t in _readable(tracks) if not t.track_number)


def distinct_years(tracks: Sequence[TrackTags]) -> set[str]:
    """The release years an album's readable tracks carry (undated skipped)."""
    return {y for y in (year_of(t.date) for t in _readable(tracks)) if y}


def kamp_album_key(track: TrackTags) -> tuple[str, str] | None:
    """The key Kamp's index groups a track's album under, or None (no album).

    Mirrors ``LibraryIndex.upsert_many``: ``(album_artist.lower(),
    album.lower())``, with the scanner's fallback to the track artist when
    the file has no album artist. The ``albums`` table is ``UNIQUE
    (album_artist, album)`` COLLATE NOCASE, so two folders with the same
    tags become one Kamp album.
    """
    if not track.read_ok or not track.album:
        return None
    return (track.shown_album_artist.lower(), track.album.lower())


def folder_merges(
    albums: Mapping[str, Sequence[TrackTags]],
) -> dict[tuple[str, str], list[str]]:
    """Kamp album keys shared by more than one album folder.

    *albums* maps an album folder's key to its tracks. The result maps each
    merged Kamp key to the sorted folders that collapse into it.
    """
    owners: dict[tuple[str, str], set[str]] = defaultdict(set)
    for folder, tracks in albums.items():
        for t in tracks:
            key = kamp_album_key(t)
            if key is not None:
                owners[key].add(folder)
    return {k: sorted(v) for k, v in sorted(owners.items()) if len(v) > 1}
