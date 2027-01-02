"""Write many tracks' tags in one request, with a result per track (KAMP-848).

One bad row never stops the others. A batch runs in this order, and a row
stops at its first failure with ``written_fields`` saying what already landed:

1. **Check every row** before anything is written: the track, the values, the
   file's version, the totals.
2. **Album and album artist**, for whole albums only. First, because the
   rename carries the artist of a single-artist album along, and a requested
   artist must win over that.
3. **Tag-only fields**, in place: written, read back, then recorded in one
   transaction. A number never renames a file.
4. **Titles** last, so a file renamed by its title gets its new number too.

A track that is playing or armed next is not touched (KAMP-309): its DB row
changes now and its file when playback lets go.

The renames themselves are the single-edit endpoints' own, passed in as a
:class:`BatchHost`, so a batch can't drift from them.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from . import tag_edit as te
from .album_tags import TrackTags
from .tag_provenance import TagSource, genre_key
from .tag_reader import read_track_tags
from .tag_writer import TagWriteRefused

if TYPE_CHECKING:  # pragma: no cover - types only
    from .library import LibraryIndex, Track
    from .playback import PlaybackQueue

logger = logging.getLogger(__name__)

Status = Literal["written", "deferred", "failed"]

#: One batch at a time: two over one album would each pass the version check
#: and then write the same files. It covers batches only. The single-edit
#: endpoints, a drain, an accept and a Re-check don't take it; against those a
#: row relies on its version check right before its first write.
_BATCH_LOCK = threading.Lock()


@dataclass(frozen=True)
class TrackEdit:
    """One row of the request, unchecked."""

    track_id: int
    file_version: str | None
    fields: Mapping[str, object]


@dataclass(frozen=True)
class RowResult:
    """What became of one row, in request order."""

    track_id: int
    status: Status
    written_fields: tuple[str, ...]
    problem: te.Problem | None
    track: "Track | None"


class RenameRefused(Exception):
    """A rename that changed nothing, because its target is taken."""


@dataclass
class BatchMoves:
    """The files a batch's renames move, so it ends in one scan, not one each."""

    suppress: Callable[[list[Path]], None]
    pairs: list[tuple[Path, Path]] = field(default_factory=list)

    def expect(self, paths: Iterable[Path]) -> None:
        """Call before a move: its watcher events must not start a scan."""
        self.suppress(list(paths))


@dataclass(frozen=True)
class AlbumOutcome:
    """What an album rename did, by track id."""

    deferred: frozenset[int] = frozenset()
    failed: Mapping[int, str] = field(default_factory=dict)


@dataclass(frozen=True)
class BatchHost:
    """What the server lends a batch: its renames and its notices."""

    is_locked: Callable[[int], bool]
    #: (track id, title, moves) -> whether the file work was deferred.
    rename_title: Callable[[int, str, BatchMoves], bool]
    #: (local tracks, (album artist, album) now, the same wanted, moves).
    rename_album: Callable[
        [list["Track"], tuple[str, str], tuple[str, str], BatchMoves], AlbumOutcome
    ]
    before_write: Callable[[list[Path]], None]
    after_moves: Callable[[list[tuple[Path, Path]]], None]
    changed: Callable[[], None]


@dataclass
class _Row:
    track_id: int
    version: str | None
    fields: dict[str, Any] = field(default_factory=dict)
    path: Path = Path()
    problem: te.Problem | None = None
    deferred: bool = False
    done: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.problem is None

    def fail(self, reason: str, message: str, name: str | None = None) -> None:
        self.problem = te.Problem(reason, message, name)

    def fresh(self) -> bool:
        """Whether the file is still the one the client read, else fail the row.

        Asked right before the row's first write. Kamp's own writes in this
        batch move :attr:`version` along.
        """
        now = te.file_version(self.path)
        if now is None:
            self.fail(te.FILE_MISSING, "The file is no longer on disk")
        elif now != self.version:
            self.fail(te.STALE_FILE, "The file changed since it was read")
        return self.ok


class TagBatch:
    """One batch over one index. Build it, :meth:`run` it, drop it."""

    def __init__(
        self, index: "LibraryIndex", queue: "PlaybackQueue", host: BatchHost
    ) -> None:
        self._index = index
        self._queue = queue
        self._host = host
        self._moves = BatchMoves(host.before_write)

    def run(self, edits: Sequence[TrackEdit]) -> list[RowResult]:
        with _BATCH_LOCK:
            rows = [self._check(e) for e in edits]
            ready = [r for r in rows if r.ok]
            try:
                if ready:
                    # An MP3 whose tag grows is rewritten, and its events would
                    # schedule a scan (KAMP-838). Too late once it is written.
                    self._host.before_write([r.path for r in ready])
                self._rename_albums(ready)
                self._write_tags(ready)
                self._rename_titles(ready)
            finally:
                if self._moves.pairs:
                    self._host.after_moves(self._moves.pairs)
                if any(r.done for r in rows):
                    self._host.changed()
            return [self._result(r) for r in rows]

    # -------------------------------------------------------- 1. checks

    def _check(self, edit: TrackEdit) -> _Row:
        row = _Row(edit.track_id, edit.file_version)
        track = self._index.get_track_by_id(edit.track_id)
        if track is None:
            row.fail(te.NOT_FOUND, "The track is not in the library")
            return row
        if track.is_remote:
            row.fail(te.STREAMING_TRACK, "A streaming track has no file to tag")
            return row
        row.path = track.file_path
        row.fields, row.problem = te.check_fields(edit.fields)
        if not row.ok or not row.fresh():
            return row
        tags = read_track_tags(row.path)
        if not tags.read_ok:
            row.fail(te.WRITE_REFUSED, "The file's tags can't be read")
            return row
        queued = (self._index.deferred_payload(track.id) or {}).get("fields")
        row.problem = te.check_totals(row.fields, tags, queued)
        return row

    # -------------------------------------------------------- 2. albums

    def _rename_albums(self, rows: Sequence[_Row]) -> None:
        by_id = {r.track_id: r for r in rows}
        groups: dict[tuple[str, str], list["Track"]] = {}
        for row in rows:
            track = self._index.get_track_by_id(row.track_id)
            if track is None:
                continue
            now = self._album_names(track)
            if self._wanted_names(row, now) != now and now not in groups:
                groups[now] = self._index.local_album_tracks(track)
        for now, members in groups.items():
            self._rename_album(now, members, by_id)

    def _album_names(self, track: "Track") -> tuple[str, str]:
        """(album artist, album) as the library names the track's album."""
        if track.album_id:
            row = self._index.album_identity_for_ids({track.album_id})[track.album_id]
            return row["album_artist"], row["album"]
        return track.album_artist, track.album

    @staticmethod
    def _wanted_names(row: _Row, now: tuple[str, str]) -> tuple[str, str]:
        return (row.fields.get("album_artist", now[0]), row.fields.get("album", now[1]))

    def _rename_album(
        self,
        now: tuple[str, str],
        members: list["Track"],
        by_id: Mapping[int, _Row],
    ) -> None:
        rows = [by_id[t.id] for t in members if t.id in by_id]
        asking = [r for r in rows if self._wanted_names(r, now) != now]
        targets = {self._wanted_names(r, now) for r in rows}
        whole = len(rows) == len(members) and len(targets) == 1
        # A list, not a generator: every stale row must learn that it is.
        if not whole or not all([r.fresh() for r in rows]):
            # Part of an album can't move: its tracks would sit in two folders
            # under two names, which is how an album gets split.
            for row in asking:
                if row.ok:
                    row.fail(
                        te.ALBUM_INCOMPLETE,
                        f"The album's {len(members)} local tracks must all change"
                        " to the same album and album artist together",
                        self._asked_album_field(row),
                    )
            return
        try:
            out = self._host.rename_album(members, now, targets.pop(), self._moves)
        except Exception as exc:
            problem = _write_problem(exc, "album rename", str(now))
            for row in rows:
                row.fail(problem.reason, problem.message, self._asked_album_field(row))
            return
        for row in rows:
            self._reload(row)
            row.version = te.file_version(row.path)
            if row.track_id in out.failed:
                row.fail(te.WRITE_FAILED, out.failed[row.track_id])
                continue
            row.done += [f for f in te.ALBUM_FIELDS if f in row.fields]
            row.deferred = row.track_id in out.deferred

    @staticmethod
    def _asked_album_field(row: _Row) -> str | None:
        return next((f for f in te.ALBUM_FIELDS if f in row.fields), None)

    # -------------------------------------------------------- 3. tag-only

    def _write_tags(self, rows: Sequence[_Row]) -> None:
        edits: dict[int, dict[str, Any]] = {}
        sources: dict[int, dict[str, TagSource]] = {}
        for row in rows:
            track = self._reload(row) if row.ok else None
            if track is None:
                continue
            todo = {
                name: value
                for name, value in row.fields.items()
                if name not in row.done and not self._renames(row, track, name)
            }
            if not todo:
                continue
            write = self._defer if self._host.is_locked(track.id) else self._write
            changed = write(row, track, todo)
            if changed:
                edits[track.id] = {name: todo[name] for name in changed}
                sources[track.id] = {_source_name(name): "user" for name in changed}
        if not edits:
            return
        self._index.apply_tag_edits(edits, tag_sources=sources)
        for track_id in edits:
            updated = self._index.get_track_by_id(track_id)
            if updated is not None:
                self._queue.update_track_by_id(track_id, updated)

    def _renames(self, row: _Row, track: "Track", name: str) -> bool:
        """Whether writing *name* is a rename still to come.

        Only when the value differs from what the library has: an unchanged
        title sent along with a number must not rename anything. Album fields
        that differ were handled in step 2.
        """
        return name == "title" and row.fields[name] != self._title_of(track)

    def _title_of(self, track: "Track") -> str:
        """The title *track* has, or will have once its pending rename runs."""
        pending = self._index.deferred_payload(track.id) or {}
        return pending.get("title") or track.title

    def _write(self, row: _Row, track: "Track", todo: dict[str, Any]) -> list[str]:
        """Write *todo* in place; the fields that changed in the file or the DB.

        What landed is what the file reads back, never what was asked for, so
        a write that failed halfway records its first half and no more.
        """
        from .library import write_fields_to_file

        if not row.fresh():
            return []
        before = _FileTags.read(row.path)
        wanted = {n: v for n, v in todo.items() if not before.holds(n, v)}
        problem: te.Problem | None = None
        after = before
        if wanted:
            try:
                write_fields_to_file(row.path, wanted)
            except Exception as exc:
                problem = _write_problem(exc, "tag write", str(row.path))
            row.version = te.file_version(row.path)
            after = _FileTags.read(row.path)
        landed = [n for n, v in todo.items() if after.took(n, v)]
        if problem is None and len(landed) < len(todo):
            name = next(n for n in todo if n not in landed)
            problem = te.Problem(
                te.WRITE_FAILED, "The file did not keep the value", name
            )
        row.problem = problem
        row.done += landed
        self._index.forget_deferred_fields(track.id, landed, row.path)
        return [n for n in landed if n in wanted or _differs(track, n, todo[n])]

    def _defer(self, row: _Row, track: "Track", todo: dict[str, Any]) -> list[str]:
        """Queue *todo* for when playback lets go of the file; the DB changes now."""
        file = _FileTags.read(row.path)
        pending = self._index.deferred_payload(track.id) or {}
        renaming = {"title"} if "title" in pending else set()
        if "new_album" in pending:
            renaming |= set(te.ALBUM_FIELDS)
        owed = {
            n: v
            for n, v in todo.items()
            # A name the library already has needs a write only when the file
            # disagrees, and not when a pending rename is about to write it.
            if n not in te.RENAMING_FIELDS
            or (n not in renaming and not file.holds(n, v))
        }
        payload: dict[str, Any] = {
            "fields": {n: v for n, v in owed.items() if n != "artist"}
        }
        if "artist" in owed:
            # Its own key, as the artist endpoint writes it: the newest wins.
            payload["artist"] = owed["artist"]
        if owed:
            self._index.merge_deferred_op(track.id, payload)
            row.deferred = True
        row.done += list(todo)
        return [
            n for n, v in owed.items() if _differs(track, n, v) or not file.holds(n, v)
        ]

    # -------------------------------------------------------- 4. titles

    def _rename_titles(self, rows: Sequence[_Row]) -> None:
        for row in rows:
            if not row.ok or "title" not in row.fields or "title" in row.done:
                continue
            if self._reload(row) is None or not row.fresh():
                continue
            try:
                deferred = self._host.rename_title(
                    row.track_id, row.fields["title"], self._moves
                )
            except Exception as exc:
                problem = _write_problem(exc, "title rename", str(row.path))
                row.fail(problem.reason, problem.message, "title")
                continue
            row.done.append("title")
            row.deferred = row.deferred or deferred

    # -------------------------------------------------------- results

    def _reload(self, row: _Row) -> "Track | None":
        """The row's track as it is now, its path with it."""
        track = self._index.get_track_by_id(row.track_id)
        if track is None:
            row.fail(te.NOT_FOUND, "The track left the library during the edit")
        else:
            row.path = track.file_path
        return track

    def _result(self, row: _Row) -> RowResult:
        status: Status = "deferred" if row.deferred else "written"
        if not row.ok:
            status = "failed"
        return RowResult(
            track_id=row.track_id,
            status=status,
            written_fields=tuple(n for n in row.fields if n in row.done),
            problem=row.problem,
            track=self._index.get_track_by_id(row.track_id),
        )


# ---------------------------------------------------------------- one file


_RAW_FIELDS = ("track_number", "disc_number", "track_total", "disc_total")


@dataclass(frozen=True)
class _FileTags:
    """One file's tags, both ways Kamp reads them.

    The scanner's form is what the DB stores. It reads a missing disc as 1,
    so numbers and their totals come from the other reader: disc 1 on a file
    without a disc tag is a real write.
    """

    scanned: "Track | None"
    raw: TrackTags

    @classmethod
    def read(cls, path: Path) -> "_FileTags":
        from .library import read_indexable_track

        return cls(read_indexable_track(path), read_track_tags(path))

    def holds(self, name: str, value: Any) -> bool:
        """Whether the file already has exactly *value*."""
        if self.scanned is None:
            return False
        source = self.raw if name in _RAW_FIELDS else self.scanned
        return bool(getattr(source, name) == value)

    def took(self, name: str, value: Any) -> bool:
        """Whether a write of *value* landed; genre order and case aside."""
        if name == "genres" and self.scanned is not None:
            return genre_key("; ".join(self.scanned.genres)) == genre_key(
                "; ".join(value)
            )
        return self.holds(name, value)


def _source_name(name: str) -> str:
    """The provenance field of a batch field: ``genres`` is recorded as ``genre``."""
    return "genre" if name == "genres" else name


def _differs(track: "Track", name: str, value: Any) -> bool:
    """Whether the library has another value than *value*."""
    if name == "genres":
        return genre_key(track.genre) != genre_key("; ".join(value))
    return bool(getattr(track, name) != value)


def _write_problem(exc: Exception, what: str, subject: str) -> te.Problem:
    """What the API says about a write or rename that raised."""
    if isinstance(exc, RenameRefused):
        return te.Problem(te.TARGET_EXISTS, str(exc))
    if isinstance(exc, FileNotFoundError):
        return te.Problem(te.FILE_MISSING, "The file is no longer on disk")
    if isinstance(exc, TagWriteRefused):
        return te.Problem(te.WRITE_REFUSED, "The file's tags can't be read")
    logger.error("batch %s failed for %s", what, subject, exc_info=exc)
    return te.Problem(te.WRITE_FAILED, str(exc) or type(exc).__name__)
