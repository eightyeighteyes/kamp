"""The tags behind a track's detail fields, for every reader and writer (KAMP-850).

Totals, compilation, original date, release-group and artist MBIDs, composer,
sort names, ISRC and catalog number. One table names the tags, so the scanner,
``tag_reader`` (the import repair and the tag-compare harness) and the edit
writer can't drift apart. The names are Picard's; ``mp3_recording_mbid`` does
the same job for the recording id.

This module works on loaded tag objects. Opening and saving files is
``tag_writer``'s, which holds the guards against creating or damaging one.

**Several values.** A composer, ISRC, catalog number or artist id can be
repeated in a file. All of them are read, joined with ``"; "``, and an edited
value is split at ``"; "`` and written as separate values, so neither a
re-read nor an edit drops any. Sort names are read the same way but written as
one value: "; " inside a sort title is punctuation, not a list.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import mutagen.id3 as id3
import mutagen.mp4

from .tag_provenance import DETAIL_FIELDS

SEPARATOR = "; "

_ITUNES = "----:com.apple.iTunes:"
_NUM = re.compile(r"^\s*(\d+)\s*(?:/\s*(\d+))?")
#: Kamp's old writer joined artist ids with "; ", ID3v2.3 taggers with "/".
#: Neither character can be part of a UUID.
_ID_SEPARATORS = re.compile(r"[;/]")
#: The largest total worth storing. A junk tag ("1/99999999999999999999")
#: must not overflow SQLite's integer and roll a whole scan back.
_MAX_TOTAL = 2**31 - 1


@dataclass(frozen=True)
class TagNames:
    """Where one text field lives in each format.

    The first name is the one written. The others are older or alternative
    spellings: read when the first is blank, and removed by a write, so a file
    never holds two values that disagree.
    """

    mp3: tuple[str, ...]
    vorbis: tuple[str, ...]
    m4a: tuple[str, ...]
    #: Every value is kept, not just the first.
    joined: bool = True
    #: An edit writes the "; "-separated parts as values of their own.
    split: bool = False


TEXT_TAGS: dict[str, TagNames] = {
    "original_date": TagNames(
        ("TDOR", "TXXX:originaldate"),
        ("ORIGINALDATE", "ORIGINALYEAR"),
        (f"{_ITUNES}ORIGINALDATE", f"{_ITUNES}ORIGINALYEAR"),
        joined=False,
    ),
    "mb_release_group_id": TagNames(
        ("TXXX:MusicBrainz Release Group Id",),
        ("MUSICBRAINZ_RELEASEGROUPID",),
        (f"{_ITUNES}MusicBrainz Release Group Id",),
        joined=False,
    ),
    "mb_artist_ids": TagNames(
        ("TXXX:MusicBrainz Artist Id",),
        ("MUSICBRAINZ_ARTISTID",),
        (f"{_ITUNES}MusicBrainz Artist Id",),
        split=True,
    ),
    "composer": TagNames(("TCOM",), ("COMPOSER",), ("\xa9wrt",), split=True),
    "sort_artist": TagNames(("TSOP",), ("ARTISTSORT",), ("soar",)),
    "sort_album_artist": TagNames(("TSO2",), ("ALBUMARTISTSORT",), ("soaa",)),
    "sort_album": TagNames(("TSOA",), ("ALBUMSORT",), ("soal",)),
    "sort_title": TagNames(("TSOT",), ("TITLESORT",), ("sonm",)),
    "isrc": TagNames(("TSRC",), ("ISRC",), (f"{_ITUNES}ISRC",), split=True),
    "catalog_number": TagNames(
        ("TXXX:CATALOGNUMBER",),
        ("CATALOGNUMBER",),
        (f"{_ITUNES}CATALOGNUMBER",),
        split=True,
    ),
}


@dataclass(frozen=True)
class FileDetails:
    """One file's detail fields. None is "no such tag", which a column can't say."""

    track_total: int | None = None
    disc_total: int | None = None
    compilation: bool | None = None
    texts: Mapping[str, str] = field(default_factory=dict)

    def columns(self) -> dict[str, Any]:
        """The values in the form ``tracks`` stores: no tag reads as blank."""
        values: dict[str, Any] = {
            "track_total": _storable(self.track_total),
            "disc_total": _storable(self.disc_total),
            # A file without the flag is not part of a compilation.
            "compilation": bool(self.compilation),
            **{name: self.texts.get(name, "") for name in TEXT_TAGS},
        }
        return {name: values[name] for name in DETAIL_FIELDS}


def _storable(total: int | None) -> int:
    return total if total is not None and total <= _MAX_TOTAL else 0


def num_pair(value: str) -> tuple[int | None, int | None]:
    """``"5/12"`` -> (5, 12); ``"5"`` -> (5, None); junk -> (None, None)."""
    m = _NUM.match(value or "")
    if not m:
        return None, None
    return int(m.group(1)), (int(m.group(2)) if m.group(2) else None)


def as_written(name: str, value: str) -> str:
    """*value* as it reads back once written, so a write can be checked by it."""
    return SEPARATOR.join(_values_to_write(name, value))


def _values_to_write(name: str, value: str) -> list[str]:
    parts = value.split(SEPARATOR) if TEXT_TAGS[name].split else [value]
    return [p for p in (part.strip() for part in parts) if p]


def _combine(name: str, found: Iterable[str]) -> str:
    """The values of one tag as the one string a column holds."""
    values = list(found)
    if name == "mb_artist_ids":
        values = [p for v in values for p in _ID_SEPARATORS.split(v)]
    values = [v for v in (value.strip() for value in values) if v]
    if not values:
        return ""
    return SEPARATOR.join(values) if TEXT_TAGS[name].joined else values[0]


def _same_name(keys: Iterable[str], name: str) -> list[str]:
    """The *keys* spelled like *name*, case aside, the exact one first.

    Picard matches TXXX descriptions and iTunes names that way, and keeps the
    case a file already has.
    """
    wanted = name.casefold()
    return sorted((k for k in keys if k.casefold() == wanted), key=lambda k: k != name)


# ---------------------------------------------------------------- MP3


def read_id3(tags: id3.ID3) -> FileDetails:
    def values(key: str) -> list[str]:
        return [
            str(text)
            for found in _same_name(tags.keys(), key)
            for text in getattr(tags[found], "text", [])
        ]

    def first(key: str) -> str:
        return next(iter(values(key)), "")

    flag = first("TCMP")
    return FileDetails(
        track_total=num_pair(first("TRCK"))[1],
        disc_total=num_pair(first("TPOS"))[1],
        compilation=(flag == "1") if flag else None,
        texts=_texts(values, "mp3"),
    )


def put_id3(tags: id3.ID3, name: str, value: str) -> None:
    names = TEXT_TAGS[name].mp3
    for key in names:
        for found in _same_name(list(tags.keys()), key):
            tags.delall(found)
    values = _values_to_write(name, value)
    if not values:
        return
    if names[0].startswith("TXXX:"):
        desc = names[0].removeprefix("TXXX:")
        tags.add(id3.TXXX(encoding=3, desc=desc, text=values))
    else:
        tags.add(getattr(id3, names[0])(encoding=3, text=values))


# ---------------------------------------------------------------- FLAC, Ogg


def read_vorbis(tags: Mapping[str, Any]) -> FileDetails:
    lowered = {key.lower(): value for key, value in dict(tags).items()}

    def values(key: str) -> list[str]:
        raw = lowered.get(key.lower()) or []
        return [str(v) for v in (raw if isinstance(raw, list) else [raw])]

    def first(*keys: str) -> str:
        return next((v for key in keys for v in values(key)[:1] if v), "")

    def total(number: str, *totals: str) -> int | None:
        return num_pair(first(number))[1] or num_pair(first(*totals))[0]

    flag = first("compilation")
    return FileDetails(
        track_total=total("tracknumber", "tracktotal", "totaltracks"),
        disc_total=total("discnumber", "disctotal", "totaldiscs"),
        compilation=(flag == "1") if flag else None,
        texts=_texts(values, "vorbis"),
    )


def put_vorbis(tags: Any, name: str, value: str) -> None:
    names = TEXT_TAGS[name].vorbis
    for key in names:
        if key in tags:
            del tags[key]
    values = _values_to_write(name, value)
    if values:
        tags[names[0]] = values
        if name == "original_date":
            # Year-only, for players that don't parse ORIGINALDATE, as the
            # MusicBrainz writer leaves it.
            tags["ORIGINALYEAR"] = [values[0][:4]]


# ---------------------------------------------------------------- M4A


def read_mp4(tags: Mapping[str, Any]) -> FileDetails:
    def values(key: str) -> list[str]:
        return [
            (
                bytes(v).decode("utf-8", errors="replace")
                if isinstance(v, (bytes, bytearray))
                else str(v)
            )
            for found in _same_name(tags.keys(), key)
            for v in tags[found]
        ]

    def total(atom: str) -> int | None:
        pair = (tags.get(atom) or [()])[0]
        return (pair[1] or None) if len(pair) > 1 else None

    return FileDetails(
        track_total=total("trkn"),
        disc_total=total("disk"),
        compilation=bool(tags.get("cpil")) if "cpil" in tags else None,
        texts=_texts(values, "m4a"),
    )


def put_mp4(tags: Any, name: str, value: str) -> None:
    names = TEXT_TAGS[name].m4a
    for key in names:
        for found in _same_name(list(tags.keys()), key):
            del tags[found]
    values = _values_to_write(name, value)
    if not values:
        return
    if not names[0].startswith(_ITUNES):
        tags[names[0]] = values
        return
    tags[names[0]] = [mutagen.mp4.MP4FreeForm(v.encode()) for v in values]
    if name == "original_date":
        year = values[0][:4].encode()
        tags[f"{_ITUNES}ORIGINALYEAR"] = [mutagen.mp4.MP4FreeForm(year)]


def _texts(values: Any, fmt: str) -> dict[str, str]:
    """Every text field through *values* (tag name -> its values in the file)."""
    out: dict[str, str] = {}
    for name, names in TEXT_TAGS.items():
        found = (_combine(name, values(key)) for key in getattr(names, fmt))
        out[name] = next((text for text in found if text), "")
    return out
