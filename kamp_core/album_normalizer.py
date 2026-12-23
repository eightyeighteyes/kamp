"""One album, one set of album-level tags (KAMP-835). STUB for the red step."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Mapping, Sequence

from .album_tags import TrackTags

PatchField = Literal[
    "album",
    "album_artist",
    "date",
    "track_number",
    "track_total",
    "disc_total",
    "compilation",
]
PATCH_FIELDS: tuple[PatchField, ...] = (
    "album",
    "album_artist",
    "date",
    "track_number",
    "track_total",
    "disc_total",
    "compilation",
)
Basis = Literal["consensus", "heuristic"]
FilenameNumbering = Literal["matches", "conflicts", "partial", "absent"]
PatchValue = str | int | bool | None

DOMINANT_MIN_SHARE = 0.5
ALBUM_ARTIST_MAJORITY = 0.5
VARIOUS_ARTISTS = "Various Artists"


@dataclass(frozen=True)
class TagPatch:
    rel_path: str
    field: PatchField
    old: PatchValue
    new: PatchValue
    rule: str
    basis: Basis


@dataclass(frozen=True)
class Undecidable:
    code: str
    field: str | None
    detail: str


@dataclass(frozen=True)
class FieldStat:
    dominant: str
    support: int
    known: int
    deviating: int


@dataclass(frozen=True)
class AlbumNormalization:
    patches: tuple[TagPatch, ...] = ()
    undecidable: tuple[Undecidable, ...] = ()
    exempt: str | None = None
    field_stats: Mapping[str, FieldStat] = field(default_factory=dict)
    filename_numbering: FilenameNumbering = "absent"


def date_refines(fine: str, coarse: str) -> bool:
    return False


def assess_album(
    tracks: Sequence[TrackTags], *, exempt: str | None = None
) -> AlbumNormalization:
    return AlbumNormalization()


def normalize_album(
    tracks: Sequence[TrackTags], *, exempt: str | None = None
) -> list[TagPatch]:
    return []


def apply_patches(
    tracks: Sequence[TrackTags], patches: Sequence[TagPatch]
) -> tuple[TrackTags, ...]:
    return tuple(tracks)


def harness_transform(
    tracks: Sequence[TrackTags],
) -> tuple[tuple[TrackTags, ...], tuple[str, ...], tuple[str, ...], str]:
    return tuple(tracks), (), (), ""
