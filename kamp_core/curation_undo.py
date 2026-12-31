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


def guarded_write(
    path: Path, mtime: float | None, writes: Mapping[str, Any]
) -> tuple[str | None, Any]:
    """Write *writes* to one file behind the write-phase guards.

    Returns (failure code or None, the file re-read after a write that may
    have landed). Shared by undo and accept (KAMP-845), so both refuse the
    same files for the same reasons: gone, changed since the scan (the
    DB's mtime), a 0-byte placeholder, or a damaged header.
    """
    if not path.is_file():
        return cr.FILE_MISSING, None
    # The plan was checked against the DB's mtime, but the file may have
    # changed since (review F9). Never write a file the DB hasn't read.
    if _get_mtime(path) != mtime:
        return cr.FILE_CHANGED, None
    # A 0-byte file is a sync placeholder: the lenient MP3 writers would put
    # a tag block into it. Refuse before anything opens it.
    if path.stat().st_size == 0:
        return cr.WRITE_REFUSED, None
    try:
        write_files(path, writes)
    except FileNotFoundError:
        return cr.FILE_MISSING, None
    except TagWriteRefused:
        return cr.WRITE_REFUSED, None
    except (OSError, MutagenError, ValueError):
        logger.warning("writing %s failed", path, exc_info=True)
        # A write may have landed before the error: read the file back so
        # the DB says what is on disk.
        return cr.WRITE_FAILED, read_indexable_track(path)
    return None, read_indexable_track(path)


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
    reread = None
    if plan.writes:
        code, reread = guarded_write(path, plan.mtime, plan.writes)
        if code is not None:
            return _failed(plan, code, reread)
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


def _landed(reread: Any, writes: Mapping[str, Any]) -> tuple[str, ...]:
    """The fields of *writes* the re-read file holds exactly."""
    if reread is None:
        return ()
    return tuple(f for f, v in writes.items() if getattr(reread, f, None) == v)


def accept_track(plan: cr.ApplyTrackPlan) -> cr.AcceptTrackResult:
    """Write one track's proposal; never raises for a file problem.

    ``written`` comes from reading the file back, never from what was meant
    (the KAMP-862 rule), so a write that landed only partly records only
    what landed. A field that does not read back as written fails the
    track: the item must not resolve while the file disagrees with it.
    """
    path = Path(plan.path)
    code, reread = guarded_write(path, plan.mtime, plan.writes)
    written = _landed(reread, plan.writes)
    if code is None and len(written) < len(plan.writes):
        code = cr.WRITE_FAILED
    if code is not None:
        return cr.AcceptTrackResult(
            track_id=plan.track_id,
            path=plan.path,
            status=cr.ACCEPT_FAILED,
            code=code,
            message=cr.ACCEPT_FAILURE_TEXT[code],
            written=written,
            failed=tuple(f for f in plan.writes if f not in written),
            reread=reread,
        )
    return cr.AcceptTrackResult(
        track_id=plan.track_id,
        path=plan.path,
        status=cr.ACCEPT_WRITTEN,
        written=written,
        reread=reread,
    )


def write_accept(plan: cr.ApplyPlan) -> list[cr.AcceptTrackResult]:
    """Phase two of accept (KAMP-845): every track's result, failures included.

    Its own function, not ``write_undo`` with another plan: undo's results
    speak undo (``restored``, ``already``, conflicts, ``cannot_clear_number``),
    and accept's must say what was written and what failed.
    """
    results = [
        cr.AcceptTrackResult(
            track_id=tid,
            path="",
            status=cr.ACCEPT_FAILED,
            code=code,
            message=cr.ACCEPT_FAILURE_TEXT[code],
        )
        for tid, code in sorted(plan.missing.items())
    ]
    results.extend(accept_track(t) for t in plan.tracks if t.writes)
    return results
