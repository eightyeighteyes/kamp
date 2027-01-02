"""A same-song re-import keeps a track's user-edited fields (KAMP-868).

When an import replaces a library file at the same path (the mover's
same-song rule, KAMP-837), the fields the track records as ``user`` would
otherwise be lost: the incoming file carries the import's values, and the
pipeline's pending ``mb`` rows win at the scan (KAMP-840). Here each
protected ``user`` field is written into the incoming file before the move,
with the edit endpoints' own per-field writers, read back with the
scanner's reader, and recorded ``user`` only when it reads back equal. A
``user`` record therefore never sits on a value that isn't on disk.

Protected: artist, genre, label, release date, recording MBID and the detail
fields (totals, sort names, ISRC and the rest, KAMP-850). None of their edits
renames a file, so a re-drop reaches the track's path. Not
protected: the release MBID (the import wins, the user's decision), title,
album, album artist and the two numbers (their edits rename, so a re-drop renders
the old path, KAMP-869), and artwork.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from functools import partial
from typing import TYPE_CHECKING, Any

from kamp_core.album_tags import normalize_text
from kamp_core.library import (
    Track,
    read_indexable_track,
    write_artist_to_file,
    write_fields_to_file,
    write_meta_tags_to_file,
    write_track_mbid_to_file,
)
from kamp_core.tag_provenance import DETAIL_FIELDS, TagSource, genre_key
from kamp_core.tag_reader import read_track_tags

if TYPE_CHECKING:
    from kamp_core.library import LibraryIndex

logger = logging.getLogger(__name__)

#: The fields a replacement keeps when the track records them as ``user``.
PROTECTED: tuple[str, ...] = (
    "artist",
    "genre",
    "label",
    "release_date",
    "mb_recording_id",
    *DETAIL_FIELDS,
)

#: Album-wide fields: the sibling set carries them to a bonus track, so an
#: album's genre, label and date never split. Never the release MBID. Not the
#: totals either: a bonus track makes the album longer, and its disc's total is
#: not known to be another disc's.
RELEASE_LEVEL: tuple[str, ...] = (
    "genre",
    "label",
    "release_date",
    "original_date",
    "compilation",
    "catalog_number",
    "mb_release_group_id",
    "sort_album",
    "sort_album_artist",
)


def _write_genre(path: Path, value: str) -> None:
    # The DB keeps genres as one "; "-joined string; the file wants a list.
    write_meta_tags_to_file(
        path, genres=[g.strip() for g in value.split(";") if g.strip()]
    )


def _write_detail(field: str, path: Path, value: Any) -> None:
    write_fields_to_file(path, {field: value})


#: field -> writer(path, DB value). The edit endpoints' writers, never
#: ``write_tags_from_track_metadata`` (lossy name rewrite, can't write "",
#: keeps a finer date: review 1 B2). Tests patch entries of this table.
_WRITERS: dict[str, Callable[[Path, Any], None]] = {
    "artist": write_artist_to_file,
    "genre": _write_genre,
    "label": lambda p, v: write_meta_tags_to_file(p, label=v),
    "release_date": lambda p, v: write_meta_tags_to_file(p, release_date=v),
    "mb_recording_id": lambda p, v: write_track_mbid_to_file(p, mb_recording_id=v),
    **{field: partial(_write_detail, field) for field in DETAIL_FIELDS},
}


def user_fields_at(index: "LibraryIndex", real_path: Path) -> frozenset[str]:
    """The protected fields recorded ``user`` on the track at *real_path*.

    *real_path* is the on-disk spelling (``mover.real_name``), which is the
    uri the scanner stored. Empty for no track, and for a Bandcamp-owned
    track (KAMP-838's predicate): a drop replaces that exactly as before.
    """
    track = index.get_track_by_path(str(real_path))
    if track is None or index.track_is_bandcamp_owned(track.id):
        return frozenset()
    sources = index.tag_sources(track.id)
    return frozenset(f for f in PROTECTED if sources.get(f) == "user")


def _value(track: Track, field: str) -> Any:
    """Text, except for the totals (0 is unknown) and the compilation flag."""
    return getattr(track, field)


def _same(field: str, a: Any, b: Any) -> bool:
    # Genres compare as a set, case and order aside, as the album-meta
    # endpoint decides "changed".
    return genre_key(a) == genre_key(b) if field == "genre" else a == b


def _read_back(track: Track, field: str) -> Any:
    if field == "genre":
        # The scanner stores the genre list "; "-joined (KAMP-586).
        return "; ".join(track.genres)
    return _value(track, field)


def _release_key(src: Path) -> tuple[str, ...]:
    """The incoming file's release identity: its MBID, else album + artist."""
    tags = read_track_tags(src)
    if tags.release_mbid:
        return ("mbid", tags.release_mbid.lower())
    return ("names", normalize_text(tags.album), normalize_text(tags.album_artist))


#: One replaced library track: its DB row (None when it has no user field)
#: and the protected fields it records as ``user``.
_Replaced = tuple["Track | None", frozenset[str]]


def _sibling_values(replaced: Sequence[_Replaced]) -> dict[str, Any]:
    """The release-level ``user`` values every replaced track agrees on."""
    out: dict[str, Any] = {}
    for field in RELEASE_LEVEL:
        tracks = [t for t, users in replaced if t is not None and field in users]
        if len(tracks) != len(replaced):
            continue  # some replaced track doesn't record it as the user's
        values = [_value(t, field) for t in tracks]
        if all(_same(field, values[0], v) for v in values[1:]):
            out[field] = values[0]
    return out


def _plan(
    index: "LibraryIndex",
    replacements: Sequence[tuple[Path, Path]],
    siblings: Iterable[Path],
) -> dict[Path, dict[str, Any]]:
    """{incoming file: {field: value to keep}}, decided before any write.

    Deciding the whole item first means a failure on one file can never
    leave a half-decided sibling set (review 3 m8).
    """
    plan: dict[Path, dict[str, Any]] = {}
    groups: dict[tuple[str, ...], list[_Replaced]] = {}
    for src, dest in replacements:
        users = user_fields_at(index, dest)
        track = index.get_track_by_path(str(dest)) if users else None
        if track is not None:
            plan[src] = {f: _value(track, f) for f in users}
        groups.setdefault(_release_key(src), []).append((track, users))

    sibling_groups: dict[tuple[str, ...], list[Path]] = {}
    for src in siblings:
        sibling_groups.setdefault(_release_key(src), []).append(src)
    for key, members in sibling_groups.items():
        replaced = groups.get(key, [])
        # A sibling joins only a release that is mostly a replacement: at
        # least half of the incoming release's files replace library files.
        if len(replaced) < len(members):
            continue
        values = _sibling_values(replaced)
        if values:
            for src in members:
                plan[src] = dict(values)
    return plan


def keep_user_fields(
    index: "LibraryIndex",
    replacements: Sequence[tuple[Path, Path]],
    siblings: Iterable[Path],
    *,
    sources: Mapping[Path, Mapping[str, TagSource]],
) -> dict[Path, dict[str, TagSource]]:
    """Overlay the user's protected values; the sources to record, by source path.

    *replacements* are the (incoming file, existing library file) pairs a
    move is about to replace, at the library file's on-disk spelling.
    *siblings* are the drop's other incoming files. *sources* is what the
    pipeline's steps noted per incoming file.

    A field that reads back equal is ``user``. One whose write failed or
    reads back different keeps the import's value with its usual source
    (``import`` where no step noted one, so the scan can't keep ``user`` on
    the import's value), and a WARNING names the file and field.
    """
    out: dict[Path, dict[str, TagSource]] = {}
    for src, wanted in _plan(index, replacements, siblings).items():
        for field, value in wanted.items():
            try:
                _WRITERS[field](src, value)
            except Exception as exc:
                logger.warning(
                    "Keeping the user's %s on re-import failed for %s: %s",
                    field,
                    src,
                    exc,
                )
        back = read_indexable_track(src)
        for field, value in wanted.items():
            if back is not None and _same(field, _read_back(back, field), value):
                out.setdefault(src, {})[field] = "user"
                continue
            logger.warning(
                "The user's %s did not read back from %s; the import's value" " stands",
                field,
                src,
            )
            out.setdefault(src, {})[field] = sources.get(src, {}).get(field, "import")
    return out
