"""Undo's write phase: restore previous tag values through the existing writers.

Phase two of ``LibraryIndex.undo_review`` (KAMP-841). No DB here, and the
plan and results are plain dataclasses, so KAMP-845 can run this in a spawn
child (KAMP-838: whole-album tag I/O stays out of the API process). It also
re-reads each file it wrote, through the scanner's per-file read, so the DB
phase (``finish_undo``) does no file I/O of its own.

Each track is independent: one missing, empty or unwritable file fails that
track only (KAMP-789), and the others are still restored.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

# The public name is mutagen.MutagenError, but the stubs don't re-export
# it; the defining module is typed.
from mutagen._util import MutagenError

from . import curation_review as cr
from .library import (
    _get_mtime,
    read_indexable_track,
    write_artist_to_file,
    write_meta_tags_to_file,
    write_title_to_file,
    write_track_mbid_to_file,
)
from .tag_writer import TagWriteRefused, write_track_fields

logger = logging.getLogger(__name__)

#: Fields ``tag_writer.write_track_fields`` writes, by its own names. It
#: writes only what differs from the file, and an empty text value removes
#: the tag (an empty album artist or date restores "no tag").
_FIELD_WRITER_NAMES: Mapping[str, str] = {
    "album": "album",
    "album_artist": "album_artist",
    "release_date": "date",
    "track_number": "track_number",
    "disc_number": "disc_number",
}


def _write_one(path: Path, field: str, value: Any) -> None:
    writers: Mapping[str, Callable[[], None]] = {
        "title": lambda: write_title_to_file(path, str(value)),
        "artist": lambda: write_artist_to_file(path, str(value)),
        "label": lambda: write_meta_tags_to_file(path, label=str(value)),
        "mb_release_id": lambda: write_meta_tags_to_file(
            path, mb_release_id=str(value)
        ),
        "mb_recording_id": lambda: write_track_mbid_to_file(
            path, mb_recording_id=str(value)
        ),
    }
    writers[field]()


def write_files(path: Path, writes: Mapping[str, Any]) -> None:
    """Write *writes* (tracks column -> value) to one file.

    Album, album artist, date and numbers go through one
    ``write_track_fields`` call, so an album-only undo never has to invent
    an album artist to pass alongside (review F12). The rest use the
    library's per-field writers, which start with ``_require_existing_file``.
    """
    batched = {
        _FIELD_WRITER_NAMES[f]: v for f, v in writes.items() if f in _FIELD_WRITER_NAMES
    }
    if batched:
        write_track_fields(path, batched)
    for field, value in writes.items():
        if field not in _FIELD_WRITER_NAMES:
            _write_one(path, field, value)


def _failed(
    plan: cr.UndoTrackPlan, code: str, reread: Any = None
) -> cr.UndoTrackResult:
    return cr.UndoTrackResult(
        track_id=plan.track_id,
        path=plan.path,
        status=cr.UNDO_FAILED,
        code=code,
        message=cr.UNDO_FAILURE_TEXT[code],
        already=plan.already,
        conflicts=plan.conflicts,
        failed=tuple([*plan.writes, *plan.refused]),
        reread=reread,
    )


def undo_track(plan: cr.UndoTrackPlan) -> cr.UndoTrackResult:
    """Restore one track's planned fields; never raises for a file problem."""
    path = Path(plan.path)
    if plan.writes:
        if not path.is_file():
            return _failed(plan, cr.FILE_MISSING)
        # The write-phase guard (review F9): the plan was checked against the
        # DB's mtime, but the file may have changed since. Never write a file
        # the DB hasn't read.
        if _get_mtime(path) != plan.mtime:
            return _failed(plan, cr.FILE_CHANGED)
        # A 0-byte file is a sync placeholder: the lenient MP3 writers would
        # put a tag block into it. Refuse before anything opens it.
        if path.stat().st_size == 0:
            return _failed(plan, cr.WRITE_REFUSED)
        try:
            write_files(path, plan.writes)
        except FileNotFoundError:
            return _failed(plan, cr.FILE_MISSING)
        except TagWriteRefused:
            return _failed(plan, cr.WRITE_REFUSED)
        except (OSError, MutagenError, ValueError):
            logger.warning("undo: writing %s failed", path, exc_info=True)
            # A write may have landed before the error: read the file back
            # so the DB says what is on disk.
            return _failed(plan, cr.WRITE_FAILED, read_indexable_track(path))
    reread = read_indexable_track(path) if plan.writes else None
    if plan.refused:
        code = next(iter(plan.refused.values()))
        return cr.UndoTrackResult(
            track_id=plan.track_id,
            path=plan.path,
            status=cr.UNDO_FAILED,
            code=code,
            message=cr.UNDO_FAILURE_TEXT[code],
            restored=tuple(plan.writes),
            already=plan.already,
            conflicts=plan.conflicts,
            failed=tuple(plan.refused),
            reread=reread,
        )
    if plan.conflicts:
        status = cr.UNDO_CONFLICT
    elif plan.writes:
        status = cr.UNDO_RESTORED
    else:
        status = cr.UNDO_ALREADY
    return cr.UndoTrackResult(
        track_id=plan.track_id,
        path=plan.path,
        status=status,
        restored=tuple(plan.writes),
        already=plan.already,
        conflicts=plan.conflicts,
        reread=reread,
    )


def write_undo(plan: cr.UndoPlan) -> list[cr.UndoTrackResult]:
    """Phase two of undo: every track's result, failures included."""
    results = [
        cr.UndoTrackResult(
            track_id=tid,
            path="",
            status=cr.UNDO_FAILED,
            code=code,
            message=cr.UNDO_FAILURE_TEXT[code],
        )
        for tid, code in sorted(plan.missing.items())
    ]
    results.extend(undo_track(t) for t in plan.tracks)
    return results
