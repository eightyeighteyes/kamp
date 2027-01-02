"""Field-level tag writes for the import-time local repair (KAMP-836).

:func:`write_track_fields` writes only the fields that differ from what
:func:`kamp_core.tag_reader.read_track_tags` reads back, and saves only when
something changed, so a file whose fields are already right keeps its bytes
and its mtime. That is the loop guard: KAMP-835's normaliser is a fixed point
and this writer never rewrites a satisfied field, so a second pass writes
nothing.

Never creates a file (KAMP-789) and never writes a file it could not read:
a missing path raises ``FileNotFoundError``, and a 0-byte or unreadable
file raises :class:`TagWriteRefused` before anything is opened for writing.

ID3 tags are saved as v2.4, as every other Kamp writer saves them.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

import mutagen
import mutagen.flac
import mutagen.id3 as id3
import mutagen.mp4
import mutagen.oggvorbis

from . import detail_tags
from .album_normalizer import PATCH_FIELDS, PatchValue, TagPatch
from .album_tags import TrackTags
from .tag_reader import read_track_tags

logger = logging.getLogger(__name__)

#: The fields this writer knows, in write order: exactly the normaliser's.
#: KAMP-837 added the disc number (from disc folders); the original date is
#: written by the MusicBrainz step only, so it is not a patch field.
WRITABLE_FIELDS: tuple[str, ...] = PATCH_FIELDS
_TEXT_FIELDS = ("album", "album_artist", "date")
_NUMBER_FIELDS = ("track_number", "track_total", "disc_number", "disc_total")


class TagWriteRefused(Exception):
    """The file exists but could not be read, so it is not written."""


@dataclass(frozen=True)
class WriteResult:
    """What one :func:`write_track_fields` call did, field by field."""

    written: tuple[str, ...] = ()
    unchanged: tuple[str, ...] = ()
    #: Asked for, but there is nothing to attach it to: a track total with
    #: no track number, a disc total with no disc number. Never invented.
    unsatisfiable: tuple[str, ...] = ()


@dataclass
class ApplyReport:
    """Per-file results of :func:`apply_patches_to_files` (KAMP-838 reads it)."""

    results: dict[str, WriteResult] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)

    @property
    def changes(self) -> int:
        return sum(len(r.written) for r in self.results.values())

    @property
    def files_written(self) -> int:
        return sum(1 for r in self.results.values() if r.written)

    @property
    def unsatisfiable(self) -> int:
        return sum(len(r.unsatisfiable) for r in self.results.values())


# ---------------------------------------------------------------- guards


def require_existing_file(path: Path) -> None:
    """Raise FileNotFoundError unless *path* is an existing file.

    KAMP-789: every tag writer starts here. The MP3 branches fall back to a
    blank ``ID3()`` when the read fails, and ``save()`` then *creates* the file
    (an ID3 header with no audio). After Picard renames an imported album the DB
    path is stale, so a writer used to mint a tag-only stub that the scanner
    indexed as a blank-album ghost. mutagen's MP4/FLAC/Ogg raise a MutagenError
    (not an OSError) on a missing file, so one explicit check gives every format
    the same FileNotFoundError contract for callers to handle.
    """
    if not path.is_file():
        raise FileNotFoundError(f"cannot write tags, no such file: {path}")


def load_id3_for_write(path: Path) -> id3.ID3:
    """Load *path*'s ID3 tags for editing; an existing file with none gets a blank set.

    Lenient on purpose: the library's quick-edit writers (title, artist,
    album, genres) start a fresh tag block over a damaged one, as they always
    have. The import repair uses :func:`_load_id3_strict` instead, because it
    runs unattended over files nobody asked it to edit.
    """
    require_existing_file(path)
    try:
        return id3.ID3(str(path))
    except Exception:
        # No/bad ID3 header on a file that exists: start a fresh tag block.
        return id3.ID3()


def _load_id3_strict(path: Path) -> id3.ID3:
    """Like :func:`load_id3_for_write`, but only a missing header is blank."""
    try:
        return id3.ID3(str(path))
    except Exception as exc:
        # ID3NoHeaderError is missing from mutagen's stubs (root CLAUDE.md).
        if type(exc).__name__ != "ID3NoHeaderError":
            raise TagWriteRefused(f"{path}: {exc}") from exc
        return id3.ID3()


# ---------------------------------------------------------------- one file


def _check(name: str, value: object) -> None:
    if name not in WRITABLE_FIELDS:
        raise ValueError(f"cannot write {name!r}; writable: {WRITABLE_FIELDS}")
    if name in _TEXT_FIELDS and not isinstance(value, str):
        raise ValueError(f"{name} must be text, got {value!r}")
    if name in _NUMBER_FIELDS and (
        isinstance(value, bool) or not isinstance(value, int) or value < 1
    ):
        raise ValueError(f"{name} must be a positive number, got {value!r}")
    if name == "compilation" and value is not None and not isinstance(value, bool):
        raise ValueError(f"compilation must be True, False or None, got {value!r}")


def plan_track_fields(
    current: TrackTags, fields: Mapping[str, PatchValue]
) -> WriteResult:
    """What :func:`write_track_fields` would do to a file that reads as *current*.

    Pure (KAMP-838): Re-check previews with it and applies with the writer,
    which calls it, so a preview can never promise a write the writer would
    not make. Raises ``ValueError`` as the writer does.
    """
    for name, value in fields.items():
        _check(name, value)
    number = fields.get("track_number", current.track_number)
    disc = fields.get("disc_number", current.disc_number)
    unsatisfiable = []
    if "track_total" in fields and not number:
        unsatisfiable.append("track_total")
    if "disc_total" in fields and not disc:
        unsatisfiable.append("disc_total")
    wanted = {
        name
        for name, value in fields.items()
        if name not in unsatisfiable and getattr(current, name) != value
    }
    order = [n for n in WRITABLE_FIELDS if n in fields]
    return WriteResult(
        written=tuple(n for n in order if n in wanted),
        unchanged=tuple(n for n in order if n not in wanted and n not in unsatisfiable),
        unsatisfiable=tuple(n for n in order if n in unsatisfiable),
    )


def write_track_fields(path: Path, fields: Mapping[str, PatchValue]) -> WriteResult:
    """Write *fields* to *path*, touching only the ones that differ.

    Raises ``FileNotFoundError`` for a missing file, :class:`TagWriteRefused`
    for an empty or unreadable one, ``ValueError`` for an unknown field or a
    value of the wrong type. Format errors while saving propagate.
    """
    require_existing_file(path)
    for name, value in fields.items():
        _check(name, value)
    if path.stat().st_size == 0:
        raise TagWriteRefused(f"{path}: empty file (a sync placeholder?)")
    current = read_track_tags(path, path.name)
    if not current.read_ok:
        raise TagWriteRefused(f"{path}: tags could not be read")
    result = plan_track_fields(current, fields)
    if not result.written:
        return result
    wanted = {name: fields[name] for name in result.written}
    suffix = path.suffix.lower()
    if suffix == ".mp3":
        _write_mp3(path, current, wanted)
    elif suffix in (".flac", ".ogg"):
        _write_vorbis(path, current, wanted)
    elif suffix == ".m4a":
        _write_m4a(path, current, wanted)
    else:  # the reader already refused it; kept for a future suffix
        raise TagWriteRefused(f"{path}: unsupported format")
    return result


def _final_numbers(
    current: TrackTags, wanted: Mapping[str, Any]
) -> tuple[int | None, int | None, int | None, int | None]:
    """(track number, track total, disc number, disc total) after this write."""
    return (
        wanted.get("track_number", current.track_number),
        wanted.get("track_total", current.track_total),
        wanted.get("disc_number", current.disc_number),
        wanted.get("disc_total", current.disc_total),
    )


def _disc_changed(wanted: Mapping[str, Any]) -> bool:
    return "disc_number" in wanted or "disc_total" in wanted


def _pair(n: int | None, total: int | None) -> str:
    return f"{n}/{total}" if total else str(n)


def _write_mp3(path: Path, current: TrackTags, wanted: Mapping[str, Any]) -> None:
    tags = _load_id3_strict(path)
    frames = {"album": id3.TALB, "album_artist": id3.TPE2, "date": id3.TDRC}
    for name, frame in frames.items():
        if name in wanted:
            key = frame.__name__
            tags.delall(key)
            if wanted[name]:
                tags.add(frame(encoding=3, text=[wanted[name]]))
    number, total, disc, disc_total = _final_numbers(current, wanted)
    if "track_number" in wanted or "track_total" in wanted:
        tags.delall("TRCK")
        tags.add(id3.TRCK(encoding=3, text=[_pair(number, total)]))
    if _disc_changed(wanted):
        tags.delall("TPOS")
        tags.add(id3.TPOS(encoding=3, text=[_pair(disc, disc_total)]))
    if "compilation" in wanted:
        tags.delall("TCMP")
        if wanted["compilation"] is not None:
            tags.add(id3.TCMP(encoding=3, text=["1" if wanted["compilation"] else "0"]))
    tags.save(str(path), v2_version=4)


def _write_vorbis(path: Path, current: TrackTags, wanted: Mapping[str, Any]) -> None:
    audio: mutagen.flac.FLAC | mutagen.oggvorbis.OggVorbis = (
        mutagen.flac.FLAC(str(path))
        if path.suffix.lower() == ".flac"
        else mutagen.oggvorbis.OggVorbis(str(path))
    )
    if audio.tags is None:
        audio.add_tags()
    tags: Any = audio.tags

    def put(key: str, value: str) -> None:
        if value:
            tags[key] = [value]
        elif key in tags:
            del tags[key]

    if "album" in wanted:
        put("ALBUM", wanted["album"])
    if "album_artist" in wanted:
        put("ALBUMARTIST", wanted["album_artist"])
        # The reader falls back to "ALBUM ARTIST"; keep a present one in step
        # so a player that reads that spelling agrees.
        if "ALBUM ARTIST" in tags:
            put("ALBUM ARTIST", wanted["album_artist"])
    if "date" in wanted:
        put("DATE", wanted["date"])
    number, total, disc, disc_total = _final_numbers(current, wanted)
    if "track_number" in wanted or "track_total" in wanted:
        _vorbis_pair(tags, "TRACKNUMBER", ("TRACKTOTAL", "TOTALTRACKS"), number, total)
    if _disc_changed(wanted):
        _vorbis_pair(tags, "DISCNUMBER", ("DISCTOTAL", "TOTALDISCS"), disc, disc_total)
    if "compilation" in wanted:
        comp = wanted["compilation"]
        put("COMPILATION", "" if comp is None else ("1" if comp else "0"))
    audio.save()


def _vorbis_pair(
    tags: Any,
    number_key: str,
    total_keys: tuple[str, str],
    number: int | None,
    total: int | None,
) -> None:
    """Write a number and its total in the file's own style.

    "n/N" in the number key stays "n/N"; a plain number gets the total in
    the first total key. Every total key already present is kept in step,
    so a player reading either spelling sees the same total.
    """
    raw = str((tags.get(number_key) or [""])[0])
    if "/" in raw:
        tags[number_key] = [_pair(number, total)]
    else:
        tags[number_key] = [str(number)]
        if total:
            tags[total_keys[0]] = [str(total)]
    if total:
        for key in total_keys:
            if key in tags:
                tags[key] = [str(total)]


def _write_m4a(path: Path, current: TrackTags, wanted: Mapping[str, Any]) -> None:
    mp4 = mutagen.mp4.MP4(str(path))
    if mp4.tags is None:
        mp4.add_tags()
    tags: Any = mp4.tags
    atoms = {"album": "\xa9alb", "album_artist": "aART", "date": "\xa9day"}
    for name, atom in atoms.items():
        if name in wanted:
            if wanted[name]:
                tags[atom] = [wanted[name]]
            elif atom in tags:
                del tags[atom]
    number, total, disc, disc_total = _final_numbers(current, wanted)
    if "track_number" in wanted or "track_total" in wanted:
        tags["trkn"] = [(number or 0, total or 0)]
    if _disc_changed(wanted):
        tags["disk"] = [(disc or 0, disc_total or 0)]
    if "compilation" in wanted:
        if wanted["compilation"] is None:
            if "cpil" in tags:
                del tags["cpil"]
        else:
            tags["cpil"] = bool(wanted["compilation"])
    mp4.save()


# ---------------------------------------------------------------- details


def _open_tags(path: Path) -> Any:
    """*path*'s tags for a detail read or write, or :class:`TagWriteRefused`.

    Strict for every format (KAMP-850): the deferred drain writes long after
    the edit was checked, and a lenient ID3 load would put an almost empty
    tag block over a damaged one.
    """
    require_existing_file(path)
    if path.stat().st_size == 0:
        raise TagWriteRefused(f"{path}: empty file (a sync placeholder?)")
    suffix = path.suffix.lower()
    if suffix == ".mp3":
        return _load_id3_strict(path)
    openers: dict[str, Any] = {
        ".flac": mutagen.flac.FLAC,
        ".ogg": mutagen.oggvorbis.OggVorbis,
        ".m4a": mutagen.mp4.MP4,
    }
    if suffix not in openers:
        raise TagWriteRefused(f"{path}: unsupported format")
    try:
        audio = openers[suffix](str(path))
    except Exception as exc:
        raise TagWriteRefused(f"{path}: {exc}") from exc
    if audio.tags is None:
        audio.add_tags()
    return audio


def _details_of(opened: Any) -> detail_tags.FileDetails:
    if isinstance(opened, id3.ID3):
        return detail_tags.read_id3(opened)
    if isinstance(opened, mutagen.mp4.MP4):
        return detail_tags.read_mp4(opened.tags or {})
    return detail_tags.read_vorbis(opened.tags or {})


def read_file_details(path: Path) -> detail_tags.FileDetails:
    """*path*'s detail fields (KAMP-850). Raises as :func:`write_detail_fields`."""
    return _details_of(_open_tags(path))


def write_detail_fields(path: Path, fields: Mapping[str, str]) -> tuple[str, ...]:
    """Write the text detail *fields* to *path*; the names that changed.

    A blank value removes the tag. Like :func:`write_track_fields`, it saves
    only when a field reads differently from what was asked. Totals and the
    compilation flag are that function's.
    """
    for name, value in fields.items():
        if name not in detail_tags.TEXT_TAGS:
            raise ValueError(f"{name!r} is not a text detail field")
        if not isinstance(value, str):
            raise ValueError(f"{name} must be text, got {value!r}")
    opened = _open_tags(path)
    current = _details_of(opened).texts
    changed = tuple(
        name
        for name, value in fields.items()
        if current[name] != detail_tags.as_written(name, value)
    )
    if not changed:
        return ()
    for name in changed:
        if isinstance(opened, id3.ID3):
            detail_tags.put_id3(opened, name, fields[name])
        elif isinstance(opened, mutagen.mp4.MP4):
            detail_tags.put_mp4(opened.tags, name, fields[name])
        else:
            detail_tags.put_vorbis(opened.tags, name, fields[name])
    if isinstance(opened, id3.ID3):
        opened.save(str(path), v2_version=4)
    else:
        opened.save()
    return changed


# ---------------------------------------------------------------- batch


def apply_patches_to_files(directory: Path, patches: Sequence[TagPatch]) -> ApplyReport:
    """Write KAMP-835 patches to the files under *directory*, file by file.

    A file that vanished, is locked, or can't be read is logged and
    skipped; the rest are still written (the KAMP-789 lesson: one bad file
    must not stop the album).
    """
    by_file: dict[str, dict[str, PatchValue]] = defaultdict(dict)
    for patch in patches:
        by_file[patch.rel_path][patch.field] = patch.new
    report = ApplyReport()
    for rel, fields in sorted(by_file.items()):
        try:
            report.results[rel] = write_track_fields(directory / rel, fields)
        except (OSError, TagWriteRefused, mutagen.MutagenError) as exc:
            report.failed[rel] = f"{type(exc).__name__}: {exc}"
            logger.warning("Local repair skipped %s: %s", rel, exc)
    return report
