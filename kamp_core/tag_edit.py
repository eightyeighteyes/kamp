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
from pathlib import Path
from typing import Any

from .album_tags import TrackTags

# Why a row was not written. The API's ``reason`` values: add, never rename.
NOT_FOUND = "not_found"
STREAMING_TRACK = "streaming_track"
FILE_MISSING = "file_missing"
STALE_FILE = "stale_file"
INVALID_VALUE = "invalid_value"
UNKNOWN_FIELD = "unknown_field"
NUMBER_EXCEEDS_TOTAL = "number_exceeds_total"
WRITE_REFUSED = "write_refused"
WRITE_FAILED = "write_failed"
TARGET_EXISTS = "target_exists"
ALBUM_INCOMPLETE = "album_incomplete"

#: An MP4 ``trkn``/``disk`` atom stores 16-bit numbers, so a larger one can't
#: be written to every format.
MAX_NUMBER = 65535

_DATE = re.compile(r"(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?", re.ASCII)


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
            label = name.replace("_", " ").capitalize()
            return {}, Problem(INVALID_VALUE, f"{label} {exc}", name)
    return out, None


def check_totals(fields: Mapping[str, Any], tags: TrackTags) -> Problem | None:
    """A number past the total its own file states ("13/12"), if any."""
    for name, total, what in (
        ("track_number", tags.track_total, "tracks"),
        ("disc_number", tags.disc_total, "discs"),
    ):
        number = fields.get(name)
        if number is not None and total and number > total:
            return Problem(
                NUMBER_EXCEEDS_TOTAL,
                f"{number} is past the file's {total} {what}",
                name,
            )
    return None
