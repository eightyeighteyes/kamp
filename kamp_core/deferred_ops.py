"""Deferred tag/rename operation queue (KAMP-309).

When a PATCH arrives for a track that is currently playing (or in mpv's
gapless-lookahead slot), the endpoint inserts a row into ``deferred_ops``
instead of performing the tag write and file move immediately.  The ops are
executed (drained) at three points:

  * track-end — when the finished track's lock naturally releases
  * daemon startup — catches ops that survived a crash or clean quit
  * app quit — synchronous flush with a 5-second cap
"""

from __future__ import annotations

import json
import logging
import shutil
import time
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from kamp_core.library import DeferredOp, LibraryIndex, Track
    from kamp_daemon.watcher import LibraryWatcher

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3


# ---------------------------------------------------------------- payloads
#
# deferred_ops is UNIQUE(track_id), so one payload holds everything a track
# still owes its file. Its keys, each optional:
#
#   old_path, new_path, is_case_only   the rename, present for the two below
#   title                              a title edit
#   new_album, new_album_artist, new_artist   an album edit
#   artist                             a per-track artist edit, over new_artist
#   fields                             tag-only edits by column name (KAMP-848)
#
# Older builds drain this table too, so the keys they wrote keep their names
# and ``op_type`` stays the one they would have used.

OP_TYPES = ("track_retag", "album_retag", "track_artist_retag", "track_fields_retag")


def merge_payloads(prior: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    """*new* on top of a track's still-pending *prior* payload (KAMP-848).

    Every enqueue goes through this. Replacing the row instead dropped the
    earlier edit: a playing track renamed and then renumbered kept its old
    file name forever. A pending rename keeps its destination, ``fields`` is
    a union, and the newest value of a key wins.
    """
    merged = {
        **prior,
        **{k: v for k, v in new.items() if v is not None or k not in prior},
    }
    fields = dict(prior.get("fields") or {})
    # A rename supersedes an earlier in-place write of the same tag.
    if "title" in new:
        fields.pop("title", None)
    if "new_album" in new:
        fields.pop("album", None)
        fields.pop("album_artist", None)
    if new.get("new_artist") is not None and "artist" not in new:
        merged.pop("artist", None)
    fields.update(new.get("fields") or {})
    if fields:
        merged["fields"] = fields
    else:
        merged.pop("fields", None)
    return merged


def op_type_for(payload: Mapping[str, Any]) -> str:
    """The op type of a payload, from what it holds.

    An older build acts on the type alone, so it is the one that loses the
    least there: the rename first, then the artist write it knows.
    """
    if "new_album" in payload:
        return "album_retag"
    if "title" in payload:
        return "track_retag"
    if payload.get("fields"):
        return "track_fields_retag"
    return "track_artist_retag"


def without_written(
    payload: Mapping[str, Any], names: Collection[str], path: Path
) -> dict[str, Any] | None:
    """*payload* after *names* were written directly to the file, now at *path*.

    A pending value is older than a direct write of the same field, so the
    drain would put the old one back (KAMP-848). None when nothing is left.
    *names* are column names; the review writers say ``genre`` for ``genres``.
    """
    names = {"genres" if n == "genre" else n for n in names}
    left = dict(payload)
    fields = {
        k: v for k, v in (left.pop("fields", None) or {}).items() if k not in names
    }
    if fields:
        left["fields"] = fields
    if "artist" in names:
        left.pop("artist", None)
        if left.get("new_artist") is not None:
            left["new_artist"] = None
    if "title" in names and left.pop("title", None) is not None:
        # The direct edit rendered its path from the current album tags, so
        # the file already is where an album edit still pending wants it.
        left["new_path"] = str(path)
    if {"album", "album_artist"} <= names and "new_album" in left:
        for key in ("new_album", "new_album_artist", "new_artist"):
            left.pop(key, None)
        # A pending title still names the file, in the album's folder now.
        left["new_path"] = str(path.parent / Path(left["new_path"]).name)
    if "title" in left or "new_album" in left:
        left["old_path"] = str(path)
        left["is_case_only"] = _is_case_only(path, Path(left["new_path"]))
    else:
        for key in ("old_path", "new_path", "is_case_only"):
            left.pop(key, None)
    return left or None


def _is_case_only(old: Path, new: Path) -> bool:
    return str(old) != str(new) and str(old).lower() == str(new).lower()


# ---------------------------------------------------------------- drain


def _file_tags(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Every tag a payload still owes the file, by column name."""
    artist = payload.get("artist")
    renames = {
        "title": payload.get("title"),
        "album": payload.get("new_album"),
        "album_artist": payload.get("new_album_artist"),
        # KAMP-582: the per-track artist edit wins over the album's.
        "artist": artist if artist is not None else payload.get("new_artist"),
    }
    # ``fields`` can hold these names too (a file put right without a rename),
    # so an absent rename must not blank them.
    return {
        **(payload.get("fields") or {}),
        **{name: value for name, value in renames.items() if value is not None},
    }


def _rename_source(
    op: "DeferredOp", index: "LibraryIndex", known: Path, new_path: Path
) -> Path:
    """Where the file of a pending rename is now.

    *known* is the DB's path. It is stale only when an earlier attempt moved
    the file and died before recording that: the file is then at the
    destination already, and no other track's.
    """
    if not known.exists() and new_path.exists():
        owner = index.get_track_by_path(new_path)
        if owner is None or owner.id == op.track_id:
            return new_path
    return known


def execute_op(
    op: "DeferredOp",
    index: "LibraryIndex",
    lib_watcher: "LibraryWatcher | None",
    on_completed: Callable[[int, int], None],
    notify_library_changed: Callable[[], None],
) -> None:
    """Execute one deferred op: tag write + optional file move + DB update.

    Raises on failure: callers are responsible for calling fail_deferred_op
    and deciding whether to retry. A retry is safe after any step (KAMP-848):
    the file is found through the DB, not the payload's ``old_path``, which
    is wrong once an earlier attempt or another edit has moved it.
    """
    if op.op_type not in OP_TYPES:
        raise ValueError(f"unknown deferred op type: {op.op_type!r}")
    from kamp_core.library import write_fields_to_file

    payload = json.loads(op.payload_json)
    # KAMP-840: the track as it is before this drain writes anything. The
    # record is decided from it, and the payload stays as older builds wrote
    # it (they drain this queue too).
    before = index.get_track_by_id(op.track_id)
    current = index.local_file_path(op.track_id)

    if "new_path" in payload:
        new_path = Path(payload["new_path"])
        known = current or Path(payload["old_path"])
        source = _rename_source(op, index, known, new_path)
        # One pass over every owed tag, before the move: a write that fails
        # leaves the file where it was, so the retry starts from the beginning.
        write_fields_to_file(source, _file_tags(payload))
        moved = str(source) != str(new_path)
        if moved:
            _move_file(source, new_path, lib_watcher)
        _record_rename(op, index, payload, before, known, new_path)
        if lib_watcher is not None and moved:
            lib_watcher.scan_now()
    elif before is None:
        logger.warning(
            "deferred op %d: track %d no longer exists, skipping tag write",
            op.id,
            op.track_id,
        )
    else:
        # Tag-only (KAMP-582, KAMP-848): the DB was updated when the op was
        # queued, and only the file write is outstanding.
        write_fields_to_file(current or before.file_path, _file_tags(payload))

    index.complete_deferred_op(op.id)
    # Broadcast deferred_op.completed BEFORE library.changed so the frontend
    # clears the pip before the library reload re-renders the track list.
    on_completed(op.track_id, op.id)
    notify_library_changed()


def _move_file(
    source: Path, new_path: Path, lib_watcher: "LibraryWatcher | None"
) -> None:
    new_path.parent.mkdir(parents=True, exist_ok=True)
    if lib_watcher is not None:
        lib_watcher.suppress_paths({source, new_path})
    if _is_case_only(source, new_path):
        tmp = source.with_suffix(f".kamp_rename{source.suffix}")
        shutil.move(str(source), tmp)
        shutil.move(str(tmp), new_path)
    else:
        shutil.move(str(source), new_path)


def _record_rename(
    op: "DeferredOp",
    index: "LibraryIndex",
    payload: Mapping[str, Any],
    before: "Track | None",
    known: Path,
    new_path: Path,
) -> None:
    """The DB half of a drained rename: names, path and provenance."""
    from kamp_core.tag_provenance import user_edits

    if "new_album" in payload:
        album: str = payload["new_album"]
        album_artist: str = payload["new_album_artist"]
        artist = _file_tags(payload).get("artist")
        # The endpoint already updated (and recorded) the DB row when it queued
        # this op, so this usually finds nothing changed; it records whatever did.
        edits = None
        if before is not None:
            old_vals = {"album": before.album, "album_artist": before.album_artist}
            new_vals = {"album": album, "album_artist": album_artist}
            if artist is not None:
                old_vals["artist"] = before.artist
                new_vals["artist"] = artist
            edits = user_edits(before.id, old_vals, new_vals)
        index.update_track_after_album_drain(
            op.track_id,
            new_path,
            album,
            album_artist,
            artist,
            time.time(),
            tag_sources=edits,
        )
        known = new_path
    if "title" in payload:
        title: str = payload["title"]
        index.move_track(
            known,
            new_path,
            title,
            time.time(),
            tag_sources=(
                user_edits(before.id, {"title": before.title}, {"title": title})
                if before is not None
                else None
            ),
        )


def _handle_failure(
    op: "DeferredOp",
    index: "LibraryIndex",
    exc: Exception,
) -> None:
    """Increment attempts; delete the row if max attempts reached."""
    next_attempts = op.attempts + 1
    logger.error(
        "deferred op %d (track_id=%d, type=%s) failed (attempt %d/%d): %s",
        op.id,
        op.track_id,
        op.op_type,
        next_attempts,
        MAX_ATTEMPTS,
        exc,
    )
    if next_attempts >= MAX_ATTEMPTS:
        logger.error(
            "deferred op %d: max attempts reached, dropping to prevent infinite retry",
            op.id,
        )
        index.complete_deferred_op(op.id)
    else:
        index.fail_deferred_op(op.id, str(exc))


def drain_for_track(
    track_id: int,
    index: "LibraryIndex",
    lib_watcher: "LibraryWatcher | None",
    on_completed: Callable[[int, int], None],
    notify_library_changed: Callable[[], None],
) -> None:
    """Execute all pending ops for *track_id* (called after track-end event)."""
    for op in index.pending_deferred_ops_for_track(track_id):
        try:
            execute_op(op, index, lib_watcher, on_completed, notify_library_changed)
        except Exception as exc:
            _handle_failure(op, index, exc)


def drain_all(
    index: "LibraryIndex",
    lib_watcher: "LibraryWatcher | None",
    on_completed: Callable[[int, int], None],
    notify_library_changed: Callable[[], None],
    *,
    timeout_secs: float | None = None,
    is_locked: Callable[[int], bool] | None = None,
) -> None:
    """Execute all pending ops (startup drain or shutdown flush).

    *timeout_secs* caps total execution time; ops skipped by the deadline
    remain in the table for the next drain cycle.

    *is_locked* is called per-op when provided; ops for locked tracks (e.g. a
    track resumed after a crash restart) are skipped and retried at track-end.
    This is critical on Windows where open files cannot be renamed.
    """
    deadline = time.monotonic() + timeout_secs if timeout_secs is not None else None
    for op in index.all_pending_deferred_ops():
        if deadline is not None and time.monotonic() >= deadline:
            logger.warning(
                "deferred drain timed out after %.1f s; remaining ops will retry",
                timeout_secs,
            )
            break
        if is_locked is not None and is_locked(op.track_id):
            logger.debug(
                "deferred op %d: track %d is locked, skipping until track ends",
                op.id,
                op.track_id,
            )
            continue
        try:
            execute_op(op, index, lib_watcher, on_completed, notify_library_changed)
        except Exception as exc:
            _handle_failure(op, index, exc)
