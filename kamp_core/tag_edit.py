"""What a batch tag edit may hold, checked before anything is written (KAMP-848).

Pure apart from :func:`file_version`'s one stat: no DB, no tag reads, no
writes. Values are checked by hand rather than by the request model, so one
bad value fails its own row instead of turning the whole batch into a 422.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from functools import partial
from pathlib import Path
from typing import Any

from . import detail_tags
from .album_tags import TrackTags

# Why a row was not written. The API's ``reason`` values: add, never rename.
NOT_FOUND = "not_found"
STREAMING_TRACK = "streaming_track"
FILE_MISSING = "file_missing"
STALE_FILE = "stale_file"
INVALID_VALUE = "invalid_value"
UNKNOWN_FIELD = "unknown_field"
NUMBER_EXCEEDS_TOTAL = "number_exceeds_total"
TOTAL_NEEDS_NUMBER = "total_needs_number"
WRITE_REFUSED = "write_refused"
WRITE_FAILED = "write_failed"
TARGET_EXISTS = "target_exists"
ALBUM_INCOMPLETE = "album_incomplete"

#: An MP4 ``trkn``/``disk`` atom stores 16-bit numbers, so a larger one can't
#: be written to every format.
MAX_NUMBER = 65535

_DATE = re.compile(r"(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?", re.ASCII)
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


@dataclass(frozen=True)
class Problem:
    """One reason a row can't be written, in the API's words."""

    reason: str
    message: str
    field: str | None = None


class _Invalid(ValueError):
    pass


def file_version(path: Path) -> str | None:
    """A token for *path*'s current bytes, or None when there is no file.

    Mtime and size, so a tagger that rewrites a file is noticed without
    reading it. Not the DB's ``file_mtime``: a rename stores the time of the
    rename there, not the file's.
    """
    try:
        st = path.stat()
    except OSError:
        return None
    return f"{st.st_mtime_ns}-{st.st_size}"


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise _Invalid("must be text")
    # NUL separates values inside an ID3 text frame, so "a\0b" reads back as "a".
    if "\0" in value:
        raise _Invalid("must not contain a NUL character")
    return value.strip()


def _name(value: object) -> str:
    text = _text(value)
    if not text:
        raise _Invalid("must not be empty")
    return text


def _date(value: object) -> str:
    text = _text(value)
    if not text:
        return text
    m = _DATE.fullmatch(text)
    if m is None:
        raise _Invalid("must be YYYY, YYYY-MM or YYYY-MM-DD")
    try:
        date(int(m[1]), int(m[2] or 1), int(m[3] or 1))
    except ValueError:
        raise _Invalid("is not a date in the calendar") from None
    return text


def _genres(value: object) -> list[str]:
    if not isinstance(value, list):
        raise _Invalid("must be a list of names")
    seen: dict[str, str] = {}
    for item in value:
        name = _text(item)
        if name:
            seen.setdefault(name.casefold(), name)
    return list(seen.values())


def _number(value: object) -> int:
    # bool is an int, and 3.0 == 3: only a real JSON integer is a number here.
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Invalid("must be a whole number")
    if not 1 <= value <= MAX_NUMBER:
        raise _Invalid(f"must be between 1 and {MAX_NUMBER}")
    return value


def _flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise _Invalid("must be true or false")
    return value


def _mbid(value: object) -> str:
    text = _text(value)
    if text and not _UUID.fullmatch(text):
        raise _Invalid("must be a MusicBrainz ID (a UUID) or empty")
    return text


def _mbids(value: object) -> str:
    ids = [_mbid(part) for part in _text(value).split(";")]
    return detail_tags.SEPARATOR.join(i for i in ids if i)


def _detail(name: str, value: object) -> str:
    """Free text, in the form the file reads back, or the edit would look lost."""
    _text(value)
    # The untrimmed value: a trailing "; " is an empty last entry, not text.
    return detail_tags.as_written(name, str(value))


_RULES: dict[str, Callable[[object], Any]] = {
    "title": _name,
    "artist": _text,
    "album": _name,
    "album_artist": _name,
    "release_date": _date,
    "label": _text,
    "genres": _genres,
    "track_number": _number,
    "disc_number": _number,
    "mb_release_id": _mbid,
    "mb_recording_id": _mbid,
    # KAMP-850. A total can be changed but not removed: no writer takes the
    # "/12" off a number.
    "track_total": _number,
    "disc_total": _number,
    "compilation": _flag,
    "original_date": _date,
    "mb_release_group_id": _mbid,
    "mb_artist_ids": _mbids,
    **{
        # An ISRC is free text on purpose: files carry odd ones, and refusing
        # one would block the rest of its row.
        name: partial(_detail, name)
        for name in (
            "composer",
            "sort_artist",
            "sort_album_artist",
            "sort_album",
            "sort_title",
            "isrc",
            "catalog_number",
        )
    },
}

#: The names a message can't make from the field's own.
_LABELS = {
    "mb_release_id": "MusicBrainz release ID",
    "mb_recording_id": "MusicBrainz recording ID",
    "mb_release_group_id": "MusicBrainz release group ID",
    "mb_artist_ids": "MusicBrainz artist ID",
    "isrc": "ISRC",
}

#: Every field a batch may write.
BATCH_FIELDS: tuple[str, ...] = tuple(_RULES)
#: The ones whose change renames the file. Everything else is tag-only.
ALBUM_FIELDS = ("album", "album_artist")
RENAMING_FIELDS = ("title", *ALBUM_FIELDS)


def check_fields(raw: Mapping[str, object]) -> tuple[dict[str, Any], Problem | None]:
    """*raw* in the form it is written, or the first problem found.

    One bad field fails the row: half of an edit is not what was asked for.
    """
    if not raw:
        return {}, Problem(INVALID_VALUE, "No fields to write")
    out: dict[str, Any] = {}
    for name, value in raw.items():
        rule = _RULES.get(name)
        if rule is None:
            return {}, Problem(UNKNOWN_FIELD, f"{name} can't be edited", name)
        try:
            out[name] = rule(value)
        except _Invalid as exc:
            label = _LABELS.get(name) or name.replace("_", " ").capitalize()
            return {}, Problem(INVALID_VALUE, f"{label} {exc}", name)
    return out, None


#: (number, total, what it counts), as they pair up in a tag.
_PAIRS = (
    ("track_number", "track_total", "tracks"),
    ("disc_number", "disc_total", "discs"),
)


def check_totals(
    fields: Mapping[str, Any],
    tags: TrackTags,
    queued: Mapping[str, Any] | None = None,
) -> Problem | None:
    """Why *fields* would leave the file a bad number or total, if they would.

    The pair is judged as it will be: what is asked for, then what is *queued*
    for the file (a playing track's last edit, KAMP-850), then what *tags* hold.
    A pair the edit doesn't touch is not its problem. A total alone is refused,
    because every format stores it as part of a number.
    """

    def after(name: str) -> int | None:
        for known in (fields, queued or {}):
            if known.get(name) is not None:
                return int(known[name])
        value: int | None = getattr(tags, name)
        return value

    for number_name, total_name, what in _PAIRS:
        if number_name not in fields and total_name not in fields:
            continue
        number, total = after(number_name), after(total_name)
        if total_name in fields and not number:
            return Problem(
                TOTAL_NEEDS_NUMBER,
                f"A total needs a number beside it: set the {what[:-1]} number too",
                total_name,
            )
        if number and total and number > total:
            return Problem(
                NUMBER_EXCEEDS_TOTAL,
                f"{number} is past the file's {total} {what}",
                number_name if number_name in fields else total_name,
            )
    return None
