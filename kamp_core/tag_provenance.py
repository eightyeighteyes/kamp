"""Where each track's tag value came from, and who may overwrite it (KAMP-840).

Pure: no DB, no files. ``LibraryIndex`` stores one source per (track, field)
in ``track_tag_sources``; this module is the vocabulary and the rules every
writer and reader shares, so a writer and the evidence model (KAMP-839)
cannot disagree about what a source means.

Sources, weakest first:

- ``import``: the value the file or Bandcamp delivered, or a value changed
  outside Kamp. A missing row also reads as ``import`` (a track an older
  build added has none).
- ``heuristic``: Kamp's own local repair (the import normaliser and
  Re-check). This covers the normaliser's ``consensus`` patches too: its
  ``Basis`` (KAMP-835) says how sure a repair was, provenance only says
  that Kamp wrote it. KAMP-839 must read the two separately.
- ``mb``: written from a MusicBrainz release.
- ``user``: set by the user in Kamp. The one source MusicBrainz must not
  overwrite.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from .album_normalizer import PATCH_FIELDS

TagSource = Literal["import", "heuristic", "mb", "user"]

#: Every source, weakest first.
TAG_SOURCES: tuple[TagSource, ...] = ("import", "heuristic", "mb", "user")

#: KAMP-840's fields: the identity and catalogue columns a review compares
#: and undo restores. Review hashes stored in a library are computed over these
#: in this order (``curation_review``), so a field added here would read every
#: open review as changed. New fields go in DETAIL_FIELDS.
CORE_TAG_FIELDS: tuple[str, ...] = (
    "title",
    "artist",
    "album_artist",
    "album",
    "genre",
    "label",
    "release_date",
    "mb_release_id",
    "mb_recording_id",
    "track_number",
    "disc_number",
)

#: The catalogue details KAMP-850 stores beside them (``detail_tags`` says which
#: tag each one is), with the value of a file that has no such tag.
DETAIL_BLANKS: Mapping[str, int | str] = {
    "track_total": 0,
    "disc_total": 0,
    "compilation": 0,
    "original_date": "",
    "mb_release_group_id": "",
    "mb_artist_ids": "",
    "composer": "",
    "sort_artist": "",
    "sort_album_artist": "",
    "sort_album": "",
    "sort_title": "",
    "isrc": "",
    "catalog_number": "",
}
DETAIL_FIELDS: tuple[str, ...] = tuple(DETAIL_BLANKS)

#: Every tag field provenance is kept for: the columns of ``tracks`` that a tag
#: write or an edit can change.
TAG_FIELDS: tuple[str, ...] = CORE_TAG_FIELDS + DETAIL_FIELDS

#: (track id -> {field: source}): what a writer asks the index to record.
TagSourceChanges = Mapping[int, Mapping[str, TagSource]]

# Normaliser patch field -> the tag field it writes.
_PATCH_TO_TAG: dict[str, str] = {
    "album": "album",
    "album_artist": "album_artist",
    "date": "release_date",
    "track_number": "track_number",
    "disc_number": "disc_number",
    "track_total": "track_total",
    "disc_total": "disc_total",
    "compilation": "compilation",
}

#: Display overrides (KAMP-467/582) and the field each one overrides. A
#: streaming track's display edit is the user's value for that field.
DISPLAY_FIELDS: dict[str, str] = {
    "display_title": "title",
    "display_artist": "artist",
    "display_album": "album",
    "display_album_artist": "album_artist",
}


def parse_source(raw: str | None) -> TagSource:
    """The source a stored value means; a missing row is ``import``.

    An unknown string (written by a newer build) reads as ``user``: treating
    it as protected cannot overwrite anything, treating it as ``import``
    could overwrite what that build meant to keep.
    """
    if raw is None:
        return "import"
    # A loop, not `raw in TAG_SOURCES` + cast: mypy narrows the `in` form on
    # some versions and calls the cast redundant, which a no-cast form avoids.
    for source in TAG_SOURCES:
        if raw == source:
            return source
    return "user"


def mb_may_overwrite(source: TagSource | None) -> bool:
    """Whether a MusicBrainz match may replace a value with this source.

    Only ``user`` is protected. An earlier ``mb`` value may be corrected by a
    better match (decision 3), and ``None`` (no record) is ``import``.
    The single rule KAMP-839 (evidence model) and KAMP-842 (pipeline) call.
    """
    return parse_source(source) != "user"


def scanned_source(
    current: TagSource | None, pending: TagSource | None
) -> TagSource | None:
    """What the scanner records for a field whose value changed in a scan.

    A *pending* source is Kamp's own record of a write it just made (the
    pipeline, Re-check), so it wins, over ``user`` too: the record must say
    what is on disk. Without one, the change came from outside Kamp: it
    becomes ``import``, except that a ``user`` value keeps its protection
    (``None`` = leave the record alone).
    """
    if pending is not None:
        return pending
    if not mb_may_overwrite(current):
        return None
    return "import"


def from_patch_field(name: str) -> str | None:
    """The tag field a normaliser patch field writes, or None if it has none."""
    return _PATCH_TO_TAG.get(name)


#: Every tag field Re-check (the normaliser) can write.
RECHECK_FIELDS: tuple[str, ...] = tuple(
    dict.fromkeys(f for f in (from_patch_field(p) for p in PATCH_FIELDS) if f)
)


def from_display_field(name: str) -> str:
    """The tag field a display override column stands for. KeyError if none."""
    return DISPLAY_FIELDS[name]


def changed_fields(before: Mapping[str, Any], after: Mapping[str, Any]) -> set[str]:
    """Keys of *after* whose value differs from *before*.

    An edit endpoint passes the track it read before writing as *before*
    and the request's values as *after*. Deciding from that pre-read value,
    not from the DB after the write, keeps a scan that lands in between
    (and copies the new file value into the DB first) from hiding the edit.
    """
    return {k for k, v in after.items() if k not in before or before[k] != v}


def user_edits(
    track_id: int, before: Mapping[str, Any], after: Mapping[str, Any]
) -> dict[int, dict[str, TagSource]]:
    """``user`` for each field of *after* the edit changes; {} for a no-op save."""
    names = changed_fields(before, after)
    return {track_id: {n: "user" for n in sorted(names)}} if names else {}


def display_edits(
    track_id: int,
    before: Mapping[str, str | None],
    after: Mapping[str, str | None],
) -> dict[int, dict[str, TagSource]]:
    """The record for a display-override edit, keyed by display column.

    Setting an override is the user's value for its field. Clearing one
    restores Bandcamp's value, which is ``import``. "" clears, as the
    mutators treat it. A field whose override does not change records
    nothing (the album endpoint always sends both of its fields).
    """
    out: dict[str, TagSource] = {}
    for col, value in after.items():
        new = value or None
        if new != (before.get(col) or None):
            out[DISPLAY_FIELDS[col]] = "user" if new else "import"
    return {track_id: out} if out else {}


def genre_key(text: str) -> tuple[str, ...]:
    """A genre string ("; "-joined) as a comparable set: case and order aside."""
    return tuple(sorted({g.strip().casefold() for g in text.split(";") if g.strip()}))


def _recheck_tag_field(name: str) -> str | None:
    """The tag field a Re-check change names, local patch or MusicBrainz.

    Both use the evidence's names (KAMP-863), which KAMP-839's
    ``PROVENANCE_FIELD`` maps; read at call time, because album_evidence
    imports this module.
    """
    from .album_evidence import PROVENANCE_FIELD  # noqa: PLC0415

    return PROVENANCE_FIELD.get(name)


def recheck_written_sources(
    result: Mapping[str, Any],
) -> dict[tuple[str, str], TagSource]:
    """(rel path, tag field) -> source, for what Re-check's apply wrote.

    ``mb`` for a MusicBrainz value (``written[].mb_fields``, KAMP-863),
    ``heuristic`` for a local repair. Empty unless the unit was applied: a
    stale or skipped unit wrote nothing, whatever its plan listed.
    """
    if result.get("status") != "applied":
        return {}
    out: dict[tuple[str, str], TagSource] = {}
    for w in result.get("written", []):
        mb = set(w.get("mb_fields", []))
        for f in w.get("fields", []):
            name = _recheck_tag_field(str(f))
            if name is not None:
                out[(str(w["path"]), name)] = "mb" if f in mb else "heuristic"
    return out


def recheck_written(result: Mapping[str, Any]) -> set[tuple[str, str]]:
    """(rel path, tag field) Re-check's apply result says it wrote."""
    return set(recheck_written_sources(result))


def recheck_plan_sources(
    data: Mapping[str, Any],
) -> list[tuple[str, str, TagSource]]:
    """(rel path, tag field, source) for every change in a Re-check plan's JSON.

    The exact pending rows an apply of this plan leaves (KAMP-840): ``mb``
    for a MusicBrainz change, ``heuristic`` for a local one.
    """
    out: list[tuple[str, str, TagSource]] = []
    for f in data.get("files", []):
        for change in f.get("changes", []):
            name = _recheck_tag_field(str(change.get("field", "")))
            if name is not None:
                source: TagSource = (
                    "mb" if change.get("source") == "musicbrainz" else "heuristic"
                )
                out.append((str(f["path"]), name, source))
    return out


def recheck_plan_fields(data: Mapping[str, Any]) -> list[tuple[str, str]]:
    """(rel path, tag field) for every change in a Re-check plan's JSON."""
    return [(rel, name) for rel, name, _ in recheck_plan_sources(data)]
