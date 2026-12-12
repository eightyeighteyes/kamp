"""Persist the queue while the daemon runs, and restore it at startup.

Moved out of ``_cmd_daemon`` (KAMP-794) so both halves can be tested against a
real ``LibraryIndex``: a finished queue has to survive a restart, and a
one-pass test cannot see a restart regression.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from kamp_core.library import LibraryIndex, Track
from kamp_core.playback import PlaybackQueue

logger = logging.getLogger(__name__)


class _PausedLoader(Protocol):
    def load_paused(self, uri: str, position: float) -> None: ...


_QueueState = tuple[list[int], list[int], int, bool, str]


class QueueStateWriter:
    """Writes the queue to the DB when it has changed since the last write.

    Each save is a COMMIT and so an fsync (WAL, synchronous=FULL), which stalls
    system-wide on macOS: an unchanged queue must write nothing (KAMP-684).
    The queue is written whether or not a track is current, so a finished
    queue and the edits made to it persist (KAMP-794), and an emptied queue
    clears the saved state instead of leaving a stale one to restore.
    """

    def __init__(self, index: LibraryIndex, queue: PlaybackQueue) -> None:
        self._index = index
        self._queue = queue
        # get_state() returns fresh lists, so caching it is safe from mutation.
        self._last: _QueueState | None = None

    def tick(self) -> None:
        state = self._queue.get_state()
        if state == self._last:
            return
        ids, order, pos, shuffle, repeat = state
        if ids:
            self._index.save_queue_state(ids, order, pos, shuffle, repeat)
        else:
            self._index.clear_queue_state()
        self._last = state


def _resolve_saved_entry(index: LibraryIndex, entry: int | str) -> Track | None:
    """Resolve one saved queue entry to a Track.

    Entries are track ids (KAMP-536 queue-by-id); a DB last written by an older
    build yields legacy path strings, resolved by path. A legacy ``bandcamp:``
    path missing from the DB (e.g. after a DB wipe) becomes a stub with
    reachable=False so it stays visible in the queue rather than silently
    disappearing. Ids and local paths not found (deleted) resolve to None.
    """
    if isinstance(entry, int):
        return index.get_track_by_id(entry)
    p = str(entry)
    t = index.get_track_by_path(p)
    if t is None and p.startswith("bandcamp:"):
        t = Track(
            file_path=Path(p),
            title=p.split("/")[-1] or p,
            artist="",
            album_artist="",
            album="",
            release_date="",
            track_number=0,
            disc_number=0,
            ext="",
            embedded_art=False,
            mb_release_id="",
            mb_recording_id="",
            source="bandcamp",
            reachable=False,
        )
    return t


def _cue_uri(track: Track, resolve: Callable[[Track], str]) -> str:
    """What mpv should open for the restored *track*.

    Through the playback resolver (KAMP-809), not the stored ``playback_uri``:
    a stream's cached link usually expires while the app is closed, and a
    wishlist track has no other way to get a fresh one. A resolver failure
    (relay not up yet, network down) must not stop the daemon starting, so it
    falls back to the stored uri, which is what restore loaded before.
    """
    try:
        return resolve(track)
    except Exception:
        logger.warning(
            "restore: could not resolve track %s; cueing its stored uri",
            track.id,
            exc_info=True,
        )
        return track.playback_uri


def restore_saved_queue(
    index: LibraryIndex,
    queue: PlaybackQueue,
    engine: _PausedLoader,
    *,
    resolve: Callable[[Track], str],
) -> None:
    """Rebuild the queue from saved state, cueing the current track paused.

    The user can then resume with one press of Play instead of hunting for the
    album again. A finished queue (KAMP-794) is restored as finished, with
    nothing cued, whatever player state is saved: the state saver runs on its
    own thread and can re-save the last track's position after the end of the
    queue cleared it.

    *resolve* is the daemon's playback resolver. It is required, not
    defaulted, so no caller can go back to loading a raw cached link.
    """
    saved_queue = index.load_queue_state()
    saved_player = index.load_player_state()

    if saved_queue:
        saved_entries, q_order, q_pos, q_shuffle, q_repeat = saved_queue
        finished = bool(q_order) and q_pos >= len(q_order)
        if finished or saved_player:
            _restore_queue(
                index,
                queue,
                engine,
                saved_entries,
                q_order,
                q_pos,
                q_shuffle,
                q_repeat,
                finished=finished,
                position=0.0 if saved_player is None else saved_player[1],
                resolve=resolve,
            )
            return

    if saved_player:
        # Fallback: no queue state, restore a single track (pre-TASK-47).
        saved_ref, saved_position = saved_player
        track = (
            index.get_track_by_id(int(saved_ref))
            if saved_ref.lstrip("-").isdigit()
            else index.get_track_by_path(saved_ref)
        )
        if track:
            queue.load([track], 0)
            engine.load_paused(_cue_uri(track, resolve), saved_position)


def _restore_queue(
    index: LibraryIndex,
    queue: PlaybackQueue,
    engine: _PausedLoader,
    saved_entries: list[int | str],
    q_order: list[int],
    q_pos: int,
    q_shuffle: bool,
    q_repeat: str,
    *,
    finished: bool,
    position: float,
    resolve: Callable[[Track], str],
) -> None:
    # Build old_index → new_index so the playback permutation can be remapped
    # onto the compacted list of tracks that still resolve.
    resolved: list[Track] = []
    old_to_new: dict[int, int] = {}
    for i, entry in enumerate(saved_entries):
        t = _resolve_saved_entry(index, entry)
        if t is not None:
            old_to_new[i] = len(resolved)
            resolved.append(t)
    if not resolved:
        return
    new_order = [old_to_new[idx] for idx in q_order if idx in old_to_new]

    if finished:
        restored_pos = len(new_order)
    else:
        # Find the new position of the current track; fall back to 0 when it
        # was deleted. A surviving current track is always in new_order.
        restored_pos = 0
        if 0 <= q_pos < len(q_order) and q_order[q_pos] in old_to_new:
            restored_pos = new_order.index(old_to_new[q_order[q_pos]])

    queue.restore(
        resolved, order=new_order, pos=restored_pos, shuffle=q_shuffle, repeat=q_repeat
    )
    current = queue.current()
    if current:
        engine.load_paused(_cue_uri(current, resolve), position)
