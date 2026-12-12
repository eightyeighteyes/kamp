"""Playback engine and queue for the Kamp music player.

MpvPlaybackEngine controls mpv via its JSON IPC socket
(--input-ipc-server). All player state (position, pause, duration) is
updated by a background reader thread that consumes mpv's event stream.
"""

from __future__ import annotations

import ctypes
import json
import logging
import random
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from kamp_core.library import Track

logger = logging.getLogger(__name__)

RepeatMode = Literal["off", "queue", "album", "single"]


# ---------------------------------------------------------------------------
# PlaybackState
# ---------------------------------------------------------------------------


@dataclass
class PlaybackState:
    playing: bool = False
    position: float = 0.0
    duration: float = 0.0
    volume: int = 100
    # User mute (KAMP-559). Muting fades the output via the dedicated `kampmute`
    # afade (see _start_mpv / kamp_fade.lua) and drops the slider (`volume`) to 0;
    # `pre_mute_volume` remembers the level to restore on unmute. NOT mpv's `mute`
    # property (owned by the resume gate, KAMP-508) and NOT a volume-property jump.
    muted: bool = False
    pre_mute_volume: int = 100
    # Wall-clock time of the last time-pos event from mpv. Used by
    # _state_snapshot() to extrapolate position when events stall (e.g.
    # after seeking near EOF of an HTTP stream: mpv drains its audio
    # buffer while the demuxer is already at EOF and stops emitting events).
    position_updated_at: float = field(default_factory=time.time, compare=False)
    # True while mpv has stalled output waiting for the demuxer cache to refill
    # (KAMP-718). This is mpv's `paused-for-cache`, which is NOT `pause`: a stall
    # leaves `playing` True, so without this flag _state_snapshot's wall-clock
    # extrapolation runs the progress bar forward while the audio is frozen.
    paused_for_cache: bool = field(default=False, compare=False)
    # Bytes currently held by mpv's demuxer cache, from `demuxer-cache-state`.
    # Recorded so the cache's share of mpv's resident memory can be measured
    # rather than inferred from the flag defaults.
    demuxer_cache_bytes: int = field(default=0, compare=False)


# ---------------------------------------------------------------------------
# PlaybackQueue
# ---------------------------------------------------------------------------


class PlaybackQueue:
    """Ordered track list with next/prev/shuffle/repeat."""

    def __init__(self) -> None:
        self._tracks: list[Track] = []
        self._order: list[int] = []  # indices into _tracks
        self._pos: int = -1  # current position in _order
        self._shuffle: bool = False
        self._repeat_mode: RepeatMode = "off"

    def load(self, tracks: list[Track], start_index: int = 0) -> None:
        """Replace the queue with *tracks* and jump to *start_index*."""
        self._tracks = list(tracks)
        self._order = list(range(len(tracks)))
        if self._shuffle and tracks:
            self._shuffled_order(start_index)
            self._pos = 0
        else:
            self._pos = start_index if tracks else -1

    def update_favorite(self, track_id: int, favorite: bool) -> None:
        """Update the favorite flag on any queued track with the canonical *track_id*.

        Called after a favorite is toggled so that the next player-state snapshot
        reflects the new value without requiring a queue reload. Matched by
        canonical id (KAMP-538/532), not file_path: a queued track's delivery uri
        can diverge from the favorited row's preferred source — e.g. a stream
        queued before its album was downloaded, whose preferred source has since
        flipped to the local file — while the canonical id stays stable. Matching
        by uri missed that case, so the 4 Hz player-state poll kept overwriting the
        UI's optimistic patch with a stale favorite=False (self-healing only on
        restart, when the queue reloads from the DB).
        """
        for t in self._tracks:
            if t.id == track_id:
                t.favorite = favorite

    def update_track_path(self, old_path: Path, new_path: Path, new_title: str) -> None:
        """Patch file_path and title in place after a tag-edit file rename.

        Called immediately after the rename so mpv's next file reference and
        the player-state snapshot both use the new path.  The queue position
        is preserved — the user hears no gap.
        """
        for t in self._tracks:
            if t.file_path == old_path:
                t.file_path = new_path
                t.title = new_title

    def update_track_album_tags(
        self,
        old_path: Path,
        new_path: Path,
        new_album: str,
        new_album_artist: str,
        new_artist: str | None = None,
    ) -> None:
        """Patch file_path, album, and album_artist after an album-level rename.

        Called once per track during PATCH /api/v1/albums/tags so the queue
        display reflects the new artist/album without a full queue reload.
        new_artist is provided when the per-track artist tag was also updated.
        """
        for t in self._tracks:
            if t.file_path == old_path:
                t.file_path = new_path
                t.album = new_album
                t.album_artist = new_album_artist
                if new_artist is not None:
                    t.artist = new_artist

    def update_track_by_id(self, track_id: int, updated: "Track") -> None:
        """Replace a queued track by id after a deferred op drains.

        Keeps the queue display accurate without a full reload from the server.
        """
        for i, t in enumerate(self._tracks):
            if t.id == track_id:
                self._tracks[i] = updated

    # Positions: -1 means the queue is empty; 0..len-1 is the current track;
    # len (one past the end) means the queue played to the end with repeat off
    # (KAMP-794). Finished keeps every track as history (order[:pos] is the
    # whole queue) instead of looking like an empty queue, and an append lands
    # exactly at pos, so the added track becomes current with no special case.

    @property
    def track_count(self) -> int:
        """How many tracks the queue holds, played or not.

        A property, not ``__len__``: that would make an empty queue falsy, and
        callers test ``queue.current()``-style values for None, not the queue.
        """
        return len(self._order)

    @property
    def is_finished(self) -> bool:
        """True when the queue played to its end and nothing is current."""
        return bool(self._order) and self._pos >= len(self._order)

    def _has_current(self) -> bool:
        return 0 <= self._pos < len(self._order)

    def _after_current(self) -> int:
        """The slot right after the current track; pos itself when finished."""
        if self._has_current():
            return self._pos + 1
        return max(self._pos, 0)

    def current(self) -> Track | None:
        if not self._tracks or not self._has_current():
            return None
        return self._tracks[self._order[self._pos]]

    def _album_run_bounds(self) -> tuple[int, int]:
        """Return (start, end) positions in _order of the current album's contiguous run.

        Walks outward from _pos while consecutive tracks share the same
        (album_artist, album) key.  In album-shuffle mode the queue already
        groups albums contiguously, so this reliably identifies the full album
        window.  In regular shuffle the run may be as short as one track;
        album repeat degrades to near-single behaviour, which is acceptable.
        """
        if not self._has_current():
            return 0, max(0, len(self._order) - 1)
        current = self._tracks[self._order[self._pos]]
        key = (current.album_artist, current.album)
        start = self._pos
        while start > 0:
            prev_key = (
                self._tracks[self._order[start - 1]].album_artist,
                self._tracks[self._order[start - 1]].album,
            )
            if prev_key != key:
                break
            start -= 1
        end = self._pos
        while end < len(self._order) - 1:
            next_key = (
                self._tracks[self._order[end + 1]].album_artist,
                self._tracks[self._order[end + 1]].album,
            )
            if next_key != key:
                break
            end += 1
        return start, end

    def next(self) -> Track | None:
        if not self._tracks:
            return None
        if self._repeat_mode == "single":
            return self.current()
        if self._repeat_mode == "album":
            album_start, album_end = self._album_run_bounds()
            next_pos = self._pos + 1
            if next_pos > album_end:
                next_pos = album_start
            self._pos = next_pos
            return self.current()
        next_pos = self._pos + 1
        if next_pos >= len(self._order):
            if self._repeat_mode == "queue":
                next_pos = 0
            else:
                # Finished: keep the tracks as history (KAMP-794).
                self._pos = len(self._order)
                return None
        self._pos = next_pos
        return self.current()

    def peek_next(self) -> Track | None:
        """Return the next track without advancing the position."""
        # Nothing is next once finished, whatever the repeat mode: callers
        # preload this into mpv, and Play/Next restart the queue explicitly.
        if not self._tracks or self.is_finished:
            return None
        if self._repeat_mode == "single":
            return self.current()
        if self._repeat_mode == "album":
            album_start, album_end = self._album_run_bounds()
            next_pos = self._pos + 1
            if next_pos > album_end:
                next_pos = album_start
            return self._tracks[self._order[next_pos]]
        next_pos = self._pos + 1
        if next_pos >= len(self._order):
            if self._repeat_mode == "queue":
                next_pos = 0
            else:
                return None
        return self._tracks[self._order[next_pos]]

    def _prev_pos(self) -> int | None:
        """Where prev() would move to, or None when there is no previous track.

        Shared by prev() and peek_prev() so the wrap rules live in one place.
        """
        if not self._tracks:
            return None
        if self._repeat_mode == "album":
            album_start, album_end = self._album_run_bounds()
            prev_pos = self._pos - 1
            return album_end if prev_pos < album_start else prev_pos
        prev_pos = self._pos - 1
        if prev_pos < 0:
            # single mode: the queue navigates backward normally (only next()
            # loops); the player endpoint is what restarts the track instead.
            if self._repeat_mode == "queue":
                return len(self._order) - 1
            return None
        return prev_pos

    def prev(self) -> Track | None:
        prev_pos = self._prev_pos()
        if prev_pos is None:
            return None
        self._pos = prev_pos
        return self.current()

    def peek_prev(self) -> Track | None:
        """Return the track prev() would move to, without moving (KAMP-793)."""
        prev_pos = self._prev_pos()
        if prev_pos is None:
            return None
        return self._tracks[self._order[prev_pos]]

    def track_at(self, position: int) -> Track | None:
        """The track at *position*, without moving there; None if invalid."""
        if position < 0 or position >= len(self._order):
            return None
        return self._tracks[self._order[position]]

    def skip_to(self, position: int) -> Track | None:
        """Jump directly to *position* in the queue. Returns the track, or None if invalid."""
        if not self._order or position < 0 or position >= len(self._order):
            return None
        self._pos = position
        return self.current()

    def clear(self) -> None:
        """Clear the queue, keeping the currently playing track (if any).

        If no track is playing (including a finished queue) the queue is
        emptied entirely.
        """
        if not self._has_current() or not self._tracks:
            self._tracks = []
            self._order = []
            self._pos = -1
            return
        current = self._tracks[self._order[self._pos]]
        self._tracks = [current]
        self._order = [0]
        self._pos = 0

    def clear_remaining(self, from_position: int) -> None:
        """Drop all tracks that come after *from_position* in the queue.

        *from_position* is the 0-based display index of the track the user
        right-clicked — everything after it is removed.  Has no effect if the
        queue is empty or *from_position* is out of range.
        """
        if not self._order or from_position < 0 or from_position >= len(self._order):
            return
        was_finished = self.is_finished
        kept = self._order[: from_position + 1]
        kept_set = set(kept)
        old_to_new = {old: new for new, old in enumerate(sorted(kept_set))}
        self._tracks = [self._tracks[i] for i in sorted(kept_set)]
        self._order = [old_to_new[i] for i in kept]
        if was_finished:
            # Still finished: trimming history must not resurrect a track.
            self._pos = len(self._order)
        else:
            # Clamp _pos in case it pointed past the new end.
            self._pos = min(self._pos, len(self._order) - 1)

    def set_shuffle(self, shuffle: bool, album_mode: bool = False) -> None:
        if shuffle == self._shuffle:
            return
        self._shuffle = shuffle
        if not self._tracks:
            return
        if self.is_finished:
            # Reorder the history for the next restart, but stay finished:
            # toggling shuffle must not start anything (KAMP-794).
            if shuffle:
                self._shuffled_order(-1)
            else:
                self._order = list(range(len(self._tracks)))
            self._pos = len(self._order)
            return
        current_track_idx = self._order[self._pos] if self._pos >= 0 else -1
        if shuffle:
            if album_mode and current_track_idx >= 0:
                # _album_shuffled_order preserves _pos — the straddled album
                # stays in place and only complete Next Up albums are shuffled.
                self._album_shuffled_order(current_track_idx)
            else:
                self._shuffled_order(current_track_idx)
                self._pos = 0
        else:
            # Restore original order; keep current track as reference point
            self._order = list(range(len(self._tracks)))
            self._pos = current_track_idx if current_track_idx >= 0 else 0

    def set_repeat_mode(self, mode: RepeatMode) -> None:
        self._repeat_mode = mode

    def queue_tracks(self) -> tuple[list[Track], int]:
        """Return (tracks_in_playback_order, pos) for API serialisation.

        Mirrors get_state() but returns Track objects rather than Paths so
        the server can call TrackOut.from_track() without an extra lookup.
        Returns ([], -1) when the queue is empty.
        """
        return [self._tracks[i] for i in self._order], self._pos

    def get_state(self) -> tuple[list[int], list[int], int, bool, str]:
        """Return (original_ids, order, pos, shuffle, repeat_mode) for persistence.

        *original_ids* is _tracks in load order (track ids); *order* is the
        index permutation (_order) so the shuffled sequence can be faithfully
        restored and toggling shuffle off recovers the true original order.
        Persisting track ids rather than paths (KAMP-536) keeps the queue stable
        across the canonical-track refactor: the later collapse repoints the
        saved queue with a plain id update instead of rewriting path strings.
        """

        original_ids = [t.id for t in self._tracks]
        return (
            original_ids,
            list(self._order),
            self._pos,
            self._shuffle,
            self._repeat_mode,
        )

    @property
    def shuffle(self) -> bool:
        return self._shuffle

    @property
    def repeat(self) -> str:
        return self._repeat_mode

    def restore(
        self,
        tracks: list[Track],
        order: list[int],
        pos: int,
        shuffle: bool,
        repeat: str,
    ) -> None:
        """Restore queue from persisted state.

        *tracks* are in their original load order; *order* is the index
        permutation that was active when the state was saved (may be shuffled).
        An empty *order* is treated as natural order [0, 1, …, n-1].
        """
        self._tracks = list(tracks)
        self._order = list(order) if order else list(range(len(tracks)))
        # Clamp so a corrupt saved position can't IndexError; len (finished)
        # is a valid position since KAMP-794.
        self._pos = max(0, min(pos, len(self._order))) if self._order else -1
        self._shuffle = shuffle
        _valid: tuple[RepeatMode, ...] = ("off", "queue", "album", "single")
        self._repeat_mode = repeat if repeat in _valid else "off"

    def add_to_queue(self, track: Track) -> None:
        """Append *track* to the end of the queue."""
        idx = len(self._tracks)
        self._tracks.append(track)
        self._order.append(idx)
        if self._pos < 0:
            self._pos = 0

    def insert_at(self, track: Track, display_idx: int) -> None:
        """Insert *track* at display position *display_idx* in the queue.

        *display_idx* is clamped to [0, len(_order)] so out-of-range values
        are safe.  Adjusts _pos if the insertion falls before it.
        """
        idx = len(self._tracks)
        self._tracks.append(track)
        insert_pos = max(0, min(display_idx, len(self._order)))
        was_finished = self.is_finished
        self._order.insert(insert_pos, idx)
        if self._pos < 0:
            self._pos = 0
        elif was_finished:
            # Adding to a finished queue plays the added track (KAMP-794).
            self._pos = insert_pos
        elif insert_pos <= self._pos:
            self._pos += 1

    def add_album_to_queue(self, tracks: list[Track]) -> None:
        """Append all *tracks* to the end of the queue in order."""
        for track in tracks:
            self.add_to_queue(track)

    def play_album_next(self, tracks: list[Track]) -> None:
        """Insert all *tracks* immediately after the current position in order.

        Each track is inserted at a successive offset so the album plays in
        the correct sequence.
        """
        base = self._after_current()
        for offset, track in enumerate(tracks):
            insert_at = base + offset
            idx = len(self._tracks)
            self._tracks.append(track)
            self._order.insert(insert_at, idx)
        if self._pos < 0 and tracks:
            self._pos = 0

    def insert_album_at(self, tracks: list[Track], display_idx: int) -> None:
        """Insert all *tracks* starting at display position *display_idx* in order.

        Adjusts *_pos* for each insertion so the currently playing track does
        not change.
        """
        for offset, track in enumerate(tracks):
            self.insert_at(track, display_idx + offset)

    def play_next(self, track: Track) -> None:
        """Insert *track* immediately after the current position.

        If the queue is empty the track becomes the first (and current) item.
        Any existing (non-current) occurrence of the same track is removed
        first so the track never appears twice in the queue.
        """
        # Remove any existing non-current occurrence to avoid duplicates.
        existing = next(
            (
                i
                for i, ti in enumerate(self._order)
                if i != self._pos and self._tracks[ti].file_path == track.file_path
            ),
            None,
        )
        if existing is not None:
            self._order.pop(existing)
            # Keep _pos consistent if we removed an entry before it.
            if self._pos >= 0 and existing < self._pos:
                self._pos -= 1

        idx = len(self._tracks)
        self._tracks.append(track)
        self._order.insert(self._after_current(), idx)
        if self._pos < 0:
            self._pos = 0

    def move(self, from_idx: int, to_idx: int) -> None:
        """Move the track at display position *from_idx* to *to_idx*.

        Both indices are positions in the current playback order (i.e. into
        ``_order``).  ``_pos`` is updated so the currently playing track does
        not change.
        """
        if from_idx == to_idx:
            return
        n = len(self._order)
        if not (0 <= from_idx < n and 0 <= to_idx < n):
            raise IndexError(f"Queue index out of range: {from_idx}, {to_idx}")

        item = self._order.pop(from_idx)
        self._order.insert(to_idx, item)

        # Adjust _pos so the same track remains current.
        if self._pos < 0:
            return
        if from_idx == self._pos:
            self._pos = to_idx
        elif from_idx < self._pos <= to_idx:
            self._pos -= 1
        elif to_idx <= self._pos < from_idx:
            self._pos += 1

    def reorder(self, new_order: list[int]) -> None:
        """Rearrange the queue by a permutation of display indices.

        new_order[i] is the old display position that should appear at
        position i after reorder. Raises ValueError for invalid permutations.
        Leaves _shuffle flag unchanged (consistent with move() for single-item drags).
        """
        n = len(self._order)
        if sorted(new_order) != list(range(n)):
            raise ValueError(f"Invalid permutation: {new_order}")
        current_track_idx = self._order[self._pos] if self._has_current() else None
        self._order = [self._order[i] for i in new_order]
        if current_track_idx is not None:
            self._pos = self._order.index(current_track_idx)

    def remove_at(self, display_indices: list[int]) -> None:
        """Remove tracks at the given display positions.

        Only indices strictly after _pos (unplayed tracks) are removed.
        Current and past tracks are silently skipped, as are out-of-range
        values. _pos is never adjusted because only later entries are removed.
        """
        n = len(self._order)
        to_remove = sorted(
            {i for i in display_indices if i > self._pos and 0 <= i < n},
            reverse=True,
        )
        if not to_remove:
            return
        removed_slots: set[int] = set()
        for disp_idx in to_remove:
            removed_slots.add(self._order[disp_idx])
            self._order.pop(disp_idx)
        old_to_new: dict[int, int] = {}
        new_tracks: list[Track] = []
        for old_slot, track in enumerate(self._tracks):
            if old_slot not in removed_slots:
                old_to_new[old_slot] = len(new_tracks)
                new_tracks.append(track)
        self._tracks = new_tracks
        self._order = [old_to_new[i] for i in self._order]

    def _shuffled_order(self, anchor_idx: int) -> None:
        """Shuffle _order placing anchor_idx first; maximises artist diversity.

        Greedily picks each next track from a pool that avoids repeating the
        previous artist. Falls back to a different album when the whole
        remaining pool shares the previous artist, then to unconstrained
        random when even album diversity is impossible (e.g. single-album
        queue). All tracks appear exactly once regardless of constraints.
        """
        result: list[int] = [anchor_idx] if anchor_idx >= 0 else []
        remaining: list[int] = [i for i in range(len(self._tracks)) if i != anchor_idx]
        prev_artist: str | None = (
            self._tracks[anchor_idx].artist if anchor_idx >= 0 else None
        )
        prev_album: str | None = (
            self._tracks[anchor_idx].album if anchor_idx >= 0 else None
        )

        while remaining:
            preferred = [i for i in remaining if self._tracks[i].artist != prev_artist]
            if preferred:
                pick = random.choice(preferred)
            else:
                diff_album = [
                    i for i in remaining if self._tracks[i].album != prev_album
                ]
                pick = (
                    random.choice(diff_album)
                    if diff_album
                    else random.choice(remaining)
                )
            result.append(pick)
            remaining.remove(pick)
            prev_artist = self._tracks[pick].artist
            prev_album = self._tracks[pick].album

        self._order = result

    def _album_shuffled_order(self, anchor_idx: int) -> None:
        """Shuffle Next Up albums as units; exempt the straddled album.

        Splits _order at _pos into history (unchanged) and future (anchor
        onwards). The anchor's album is exempted from shuffling — its tracks
        stay at the front of the future slice in their current order. All
        other complete albums in the future slice are shuffled with the same
        greedy album_artist-diversity heuristic as _shuffled_order. _pos is
        not modified; the anchor remains the now-playing track after the call.
        """
        anchor_album_key = (
            self._tracks[anchor_idx].album_artist,
            self._tracks[anchor_idx].album,
        )

        # Keep history (before _pos) exactly as-is; only reshuffle the future.
        history_order = self._order[: self._pos]
        future_order = self._order[self._pos :]  # future_order[0] == anchor_idx

        # Exempt the straddled album: its tracks in the future slice stay in place.
        straddle_future = [
            idx
            for idx in future_order
            if (self._tracks[idx].album_artist, self._tracks[idx].album)
            == anchor_album_key
        ]
        other_future = [
            idx
            for idx in future_order
            if (self._tracks[idx].album_artist, self._tracks[idx].album)
            != anchor_album_key
        ]

        # Group other_future into contiguous album runs (preserving adjacency
        # from the current order, not from _tracks load order).
        other_runs: list[list[int]] = []
        for idx in other_future:
            key = (self._tracks[idx].album_artist, self._tracks[idx].album)
            if other_runs:
                last_run_last = other_runs[-1][-1]
                if (
                    self._tracks[last_run_last].album_artist,
                    self._tracks[last_run_last].album,
                ) == key:
                    other_runs[-1].append(idx)
                    continue
            other_runs.append([idx])

        # Shuffle other_runs with album_artist diversity.
        prev_artist: str | None = self._tracks[anchor_idx].album_artist
        shuffled: list[int] = []
        while other_runs:
            preferred = [
                r for r in other_runs if self._tracks[r[0]].album_artist != prev_artist
            ]
            pick = random.choice(preferred if preferred else other_runs)
            shuffled.extend(pick)
            prev_artist = self._tracks[pick[0]].album_artist
            other_runs.remove(pick)

        # _pos is preserved: anchor stays at index self._pos in the new order.
        self._order = history_order + straddle_future + shuffled


# ---------------------------------------------------------------------------
# IPC transport
# ---------------------------------------------------------------------------

# mpv's JSON IPC channel is a Unix domain socket on macOS/Linux and a Win32
# named pipe on Windows. Both speak the same wire protocol (newline-delimited
# JSON), but the connect step differs: Unix selects via filesystem path and
# AF_UNIX, Windows selects via \\.\pipe\NAME and a duplex file handle.
# _IPCTransport keeps that platform branch isolated so MpvPlaybackEngine
# stays platform-neutral.


class _IPCTransport(ABC):
    """mpv JSON-IPC transport with a uniform sendall/recv surface."""

    @property
    @abstractmethod
    def server_arg(self) -> str:
        """Value passed to mpv's --input-ipc-server flag."""

    @abstractmethod
    def open(self, timeout: float, proc: subprocess.Popen[bytes]) -> None:
        """Block until mpv has bound the IPC endpoint, then connect.

        Reads any captured stderr from *proc* into the diagnostic message if
        mpv exits before the endpoint appears.
        """

    @abstractmethod
    def sendall(self, data: bytes) -> None:
        """Write *data* to mpv. Raises OSError if the channel is dead."""

    @abstractmethod
    def recv(self, n: int) -> bytes:
        """Read up to *n* bytes; returns b'' on EOF or error."""

    @abstractmethod
    def close(self) -> None:
        """Close the connection and remove any filesystem artifacts."""


class _UnixSocketTransport(_IPCTransport):
    def __init__(self) -> None:
        # Hold the tmpdir so cleanup can rm the socket file mpv leaves behind.
        self._tmpdir = tempfile.mkdtemp(prefix="kamp-mpv-")
        self._sock_path = str(Path(self._tmpdir) / "mpv.sock")
        self._sock: socket.socket | None = None
        # Serializes concurrent sendall callers (FastAPI routes vs. reader-thread
        # callbacks that issue follow-up commands). MpvPlaybackEngine._lock no
        # longer wraps _send_command (KAMP-284), so this transport-local lock is
        # what guarantees that two threads' JSON frames don't interleave on the
        # wire. Mirrors _WindowsNamedPipeTransport._write_lock.
        self._write_lock = threading.Lock()

    @property
    def server_arg(self) -> str:
        return self._sock_path

    def open(
        self, timeout: float, proc: subprocess.Popen[bytes]
    ) -> None:  # pragma: no cover
        _wait_for_ipc(
            lambda: (
                None
                if Path(self._sock_path).exists()
                else f"no socket at {self._sock_path}"
            ),
            proc,
            what="socket",
            hard=timeout,
        )
        # AF_UNIX exists on POSIX; the typeshed stub elides it on Windows.
        # _UnixSocketTransport is only constructed off Windows (see
        # _make_ipc_transport) so the lookup is runtime-safe.
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # type: ignore[attr-defined,unused-ignore]
        sock.connect(self._sock_path)
        self._sock = sock

    def sendall(self, data: bytes) -> None:  # pragma: no cover
        # Snapshot the socket under the write lock so a concurrent close() that
        # nulls _sock cannot land between the None-check and the sendall call.
        with self._write_lock:
            sock = self._sock
            if sock is None:
                raise OSError("transport closed")
            sock.sendall(data)

    def recv(self, n: int) -> bytes:  # pragma: no cover
        if self._sock is None:
            return b""
        try:
            return self._sock.recv(n)
        except OSError:
            return b""

    def close(self) -> None:
        # Take the write lock just long enough to detach the socket so any
        # concurrent sendall() either sees the live socket and completes, or
        # sees None and raises OSError("transport closed"). The actual
        # socket.close() runs outside the lock so a slow close cannot stall
        # an unrelated send.
        with self._write_lock:
            sock = self._sock
            self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if self._tmpdir:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = ""


class _WindowsNamedPipeTransport(_IPCTransport):
    """mpv on Windows binds --input-ipc-server=NAME to a Win32 named pipe.

    Per mpv's own docs (DOCS/man/ipc.rst):

        "To be able to simultaneously read and write from the IPC pipe, like
         on Linux, it's necessary to write an external program that uses
         overlapped file I/O (or some wrapper like .NET's
         NamedPipeClientStream)."

    Without FILE_FLAG_OVERLAPPED on the client-side CreateFile, Windows
    serializes I/O on the handle: a thread parked in ReadFile blocks a
    concurrent WriteFile on the same handle. Bare os.read / os.write don't
    escape that — verified by py-spy on a deadlocked daemon (main thread
    parked in WriteFile, reader thread parked in ReadFile, same fd). Two
    separate handles avoid the deadlock but lose property events because
    mpv routes property-change events back on the connection that
    subscribed; the read-only handle never subscribed.

    The fix matches what python-mpv-jsonipc has shipped for years: open
    the pipe via _winapi.CreateFile with FILE_FLAG_OVERLAPPED, then wrap
    the handle in multiprocessing.connection.PipeConnection. send_bytes /
    recv_bytes issue per-call overlapped I/O, so a parked recv does not
    block a concurrent send.
    """

    # ERROR_PIPE_BUSY: all instances of the named pipe are saturated; retry.
    _ERROR_PIPE_BUSY = 231

    def __init__(self) -> None:
        # 16 hex chars = 64 bits of entropy — collision-free across concurrent
        # daemons on the same machine.
        self._pipe_name = rf"\\.\pipe\kamp-mpv-{secrets.token_hex(8)}"
        self._conn: Any = None
        # send_bytes is overlapped but not self-thread-safe; serialize writes.
        # Since KAMP-284 narrowed MpvPlaybackEngine._lock, this transport-local
        # lock is the sole guarantee that two threads' frames don't interleave
        # on the wire. Also covers the close-vs-sendall TOCTOU on _conn.
        self._write_lock = threading.Lock()
        # recv_bytes returns one whole frame per call (mpv writes one
        # newline-terminated JSON message per WriteFile). Buffer leftovers so
        # the existing recv(n)-style contract is preserved for callers.
        self._read_buf = bytearray()

    @property
    def server_arg(self) -> str:
        return self._pipe_name

    def open(
        self, timeout: float, proc: subprocess.Popen[bytes]
    ) -> None:  # pragma: no cover
        # Imported lazily so the module still imports cleanly off Windows
        # (multiprocessing.connection.PipeConnection is Win32-only). Cast to
        # Any so mypy on Linux/macOS does not flag the platform-conditional
        # _winapi attributes — this method only runs when sys.platform ==
        # "win32" (see _make_ipc_transport).
        import _winapi as _winapi_mod
        from multiprocessing.connection import (  # type: ignore[attr-defined,unused-ignore]
            PipeConnection,
        )

        _winapi: Any = _winapi_mod

        def probe() -> str | None:
            try:
                handle = _winapi.CreateFile(
                    self._pipe_name,
                    _winapi.GENERIC_READ | _winapi.GENERIC_WRITE,
                    0,  # dwShareMode
                    _winapi.NULL,  # lpSecurityAttributes
                    _winapi.OPEN_EXISTING,
                    _winapi.FILE_FLAG_OVERLAPPED,
                    _winapi.NULL,  # hTemplateFile
                )
            except FileNotFoundError as exc:
                # mpv has not called CreateNamedPipe yet — retry.
                return f"{self._pipe_name}: {exc!r}"
            except OSError as exc:
                if getattr(exc, "winerror", None) == self._ERROR_PIPE_BUSY:
                    return f"{self._pipe_name}: {exc!r}"
                raise
            self._conn = PipeConnection(handle)
            return None

        _wait_for_ipc(probe, proc, what="pipe", hard=timeout)

    def sendall(self, data: bytes) -> None:  # pragma: no cover
        # Snapshot _conn under the write lock so a concurrent close() that
        # nulls it cannot land between the None-check and send_bytes.
        with self._write_lock:
            conn = self._conn
            if conn is None:
                raise OSError("transport closed")
            try:
                conn.send_bytes(data)
            except (BrokenPipeError, EOFError) as exc:
                raise OSError(str(exc)) from exc

    def recv(self, n: int) -> bytes:  # pragma: no cover
        # Refill the local buffer if empty — recv_bytes returns one whole
        # mpv frame per call, which is fine for the engine's line-oriented
        # parser. Do NOT pass `n` to recv_bytes: that argument is maxlength
        # and raises if the incoming frame is larger.
        if not self._read_buf:
            if self._conn is None:
                return b""
            try:
                frame = self._conn.recv_bytes()
            except (EOFError, OSError):
                return b""
            self._read_buf.extend(frame)
        if len(self._read_buf) <= n:
            chunk = bytes(self._read_buf)
            self._read_buf.clear()
            return chunk
        chunk = bytes(self._read_buf[:n])
        del self._read_buf[:n]
        return chunk

    def close(self) -> None:
        # Detach _conn under the write lock so any concurrent sendall() either
        # completes on the live handle or raises OSError("transport closed").
        # The PipeConnection.close() call itself runs outside the lock to avoid
        # stalling unrelated sends behind a slow close.
        with self._write_lock:
            conn = self._conn
            self._conn = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


# Win32 Job Object constants (winnt.h).
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
_JobObjectExtendedLimitInformation = 9
# Process creation flags (winbase.h).
_CREATE_NO_WINDOW = 0x08000000


def _win_last_error() -> int:
    """Wrapper for ctypes.get_last_error() — win32-only in typeshed."""
    # attr-defined suppresses the POSIX-typeshed gate; the int() cast narrows
    # the otherwise-Any return so strict mypy doesn't flag no-any-return.
    return int(ctypes.get_last_error())  # type: ignore[attr-defined,unused-ignore]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),  # ULONG_PTR
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _WindowsJobObject:
    """Win32 Job Object that auto-kills assigned children when the handle closes.

    Windows does not propagate parent death the way POSIX does — when the
    daemon dies, child processes (mpv) survive as orphans. Wrapping mpv in a
    Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE makes the kernel
    terminate every process in the Job when the last handle to it closes,
    which the kernel does automatically when the daemon process exits — clean
    shutdown, crash, or End-Task all release the handle.

    Defined unconditionally so this module imports on POSIX; the win32-only
    ctypes calls only run when an instance is constructed (which only happens
    on win32, gated by MpvPlaybackEngine._start_mpv).
    """

    def __init__(self) -> None:  # pragma: no cover
        # ctypes.WinDLL is win32-only in typeshed; this constructor only runs
        # on Windows, but mypy on POSIX CI doesn't know that, hence the ignore.
        kernel32: Any = ctypes.WinDLL(  # type: ignore[attr-defined,unused-ignore]
            "kernel32", use_last_error=True
        )

        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [
            wintypes.HANDLE,
            wintypes.HANDLE,
        ]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise OSError(f"CreateJobObjectW failed (error {_win_last_error()})")

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        # BREAKAWAY_OK lets descendants escape this Job if they ever need to;
        # KILL_ON_JOB_CLOSE is the actual orphan-killer.
        info.BasicLimitInformation.LimitFlags = (
            _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | _JOB_OBJECT_LIMIT_BREAKAWAY_OK
        )

        if not kernel32.SetInformationJobObject(
            handle,
            _JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            last_error = _win_last_error()
            kernel32.CloseHandle(handle)
            raise OSError(f"SetInformationJobObject failed (error {last_error})")

        self._handle: Any = handle
        self._kernel32: Any = kernel32
        self._closed = False

    def assign(self, proc_handle: int) -> None:  # pragma: no cover
        """Assign an existing process handle to this Job Object."""
        if self._closed:
            raise OSError("Job Object already closed")
        if not self._kernel32.AssignProcessToJobObject(
            self._handle, wintypes.HANDLE(proc_handle)
        ):
            raise OSError(
                f"AssignProcessToJobObject failed (error {_win_last_error()})"
            )

    def close(self) -> None:  # pragma: no cover
        """Release the Job handle. Idempotent.

        Closing the last handle triggers KILL_ON_JOB_CLOSE on any process
        still in the Job, so this is also the explicit orphan-cleanup path
        on graceful shutdown.
        """
        if self._closed:
            return
        self._closed = True
        try:
            self._kernel32.CloseHandle(self._handle)
        except OSError:
            pass


def _make_ipc_transport() -> _IPCTransport:
    """Return the IPC transport appropriate for the current platform."""
    if sys.platform == "win32":
        return _WindowsNamedPipeTransport()
    return _UnixSocketTransport()


# ---------------------------------------------------------------------------
# MpvPlaybackEngine
# ---------------------------------------------------------------------------

# Seconds from the end of a track within which appending a new lookahead to
# mpv's playlist triggers an immediate gapless EOF, stopping time-pos events.
_GAPLESS_GUARD_SECS: float = 10.0

# Fade duration in seconds. Must match the duration= set on the @kampfade afade
# filter in _start_mpv (the Lua re-arms start_time/type, not duration, at runtime).
_FADE_SECS = 0.15


def _describe_mpv_exit(proc: subprocess.Popen[bytes]) -> str:
    """Say whether mpv is still alive and, if not, how it died.

    Used in the IPC-connect timeout error. mpv.exe is GUI-subsystem on Windows
    and writes nothing to stderr, so without the exit code a crash at load
    (NTSTATUS 0xC0000135 = missing DLL) is indistinguishable from an mpv that
    is running but never created its pipe (KAMP-715).
    """
    code = proc.poll()
    if code is None:
        return f"mpv still running, pid {proc.pid}"
    # Windows surfaces NTSTATUS crash codes as negative signed ints; the
    # unsigned hex is the form that is searchable.
    detail = f"mpv exited with code {code} (0x{code & 0xFFFFFFFF:08X})"
    stderr_bytes = proc.stderr.read() if proc.stderr is not None else b""
    if stderr_bytes:
        return f"{detail}: {stderr_bytes.decode(errors='replace').strip()}"
    return f"{detail}, no stderr"


class MpvStartError(RuntimeError):
    """mpv could not be started or never opened its IPC endpoint.

    A RuntimeError subclass so existing ``except RuntimeError`` callers keep
    working; the daemon catches this type specifically to exit cleanly with a
    readable message instead of a frozen-app traceback dialog (KAMP-788).
    """


# How long startup waits for mpv's IPC endpoint (KAMP-788). A fixed 5 s killed
# the Windows daemon on every launch of one build while mpv was still alive;
# a first load of a fresh, unsigned mpv bundle was measured at 2.66 s on an
# idle machine, and app launch adds contention. So: keep waiting while mpv is
# alive, warn once at the soft limit, give up only at the hard cap. A dead mpv
# fails immediately — waiting longer cannot help it.
_IPC_SOFT_SECS = 5.0
_IPC_HARD_SECS = 30.0
_IPC_POLL_SECS = 0.05


def _wait_for_ipc(
    probe: Callable[[], str | None],
    proc: subprocess.Popen[bytes],
    *,
    what: str,
    soft: float = _IPC_SOFT_SECS,
    hard: float = _IPC_HARD_SECS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> float:
    """Poll *probe* until mpv's IPC endpoint is connectable; return the wait.

    *probe* returns None once connected, or a short reason it is not yet
    (kept for the error message). Shared by both transports so the macOS
    socket and the Windows pipe cannot drift apart (the KAMP-436 shape).
    """
    start = clock()
    warned = False
    while True:
        reason = probe()
        if reason is None:
            return clock() - start
        # Check the process only on the failure path: _describe_mpv_exit reads
        # stderr, which would block on a live process.
        if proc.poll() is not None:
            raise MpvStartError(
                f"mpv exited before its IPC {what} appeared "
                f"({_describe_mpv_exit(proc)}): {reason}"
            )
        elapsed = clock() - start
        if elapsed >= hard:
            raise MpvStartError(
                f"mpv IPC {what} did not become connectable within {hard:.0f}s "
                f"({_describe_mpv_exit(proc)}): {reason}"
            )
        if not warned and elapsed >= soft:
            warned = True
            logger.warning(
                "mpv IPC %s not ready after %.0fs; mpv is still running "
                "(pid %s), waiting up to %.0fs",
                what,
                soft,
                proc.pid,
                hard,
            )
        sleep(_IPC_POLL_SECS)


# Lua script that drives click-free pause/stop/resume fades inside mpv's event loop.
# See kamp_core/kamp_fade.lua for implementation and rationale.
_FADE_SCRIPT = Path(__file__).parent / "kamp_fade.lua"

# Properties to observe from mpv for state tracking
_OBSERVED: list[tuple[int, str]] = [
    (1, "time-pos"),
    (2, "duration"),
    (3, "pause"),
    # KAMP-718. `paused-for-cache` is the one that matters behaviourally: a
    # demuxer underrun stalls output without touching `pause`, so observing only
    # `pause` leaves the daemon extrapolating the progress bar through a stall.
    # `demuxer-cache-state` is diagnostic — it is what lets the cache's share of
    # mpv's resident memory be measured instead of inferred.
    (4, "paused-for-cache"),
    (5, "demuxer-cache-state"),
]

# Per-channel RMS + Crest_factor at ~20 Hz (2205-sample frames at 44.1 kHz).
# Crest_factor (peak/RMS in dB) distinguishes percussive from sustained content.
# measure_overall=none keeps stdout minimal.
_LEVEL_FILTER_GRAPH = (
    "asetnsamples=n=2205:p=0"
    ",astats=metadata=1:reset=1:measure_perchannel=RMS_level+Crest_factor+Peak_level:measure_overall=none"
    ",ametadata=print"
)

# Matches ametadata=print key=value lines on mpv stdout (--msg-level=ffmpeg=v).
_AMETADATA_RE = re.compile(r"\[ffmpeg\] Parsed_ametadata_\d+: ([\w.]+)=(.+)")
# Matches ametadata frame-header lines (frame:N pts:M pts_time:T).
_FRAME_HDR_RE = re.compile(r"\[ffmpeg\] Parsed_ametadata_\d+: frame:\d+")


class MpvPlaybackEngine:
    """Controls mpv via its JSON IPC channel.

    mpv is started as a subprocess with --input-ipc-server pointing at the
    transport-specific endpoint (a temporary Unix socket on macOS/Linux, a
    Win32 named pipe on Windows). A background thread reads the event stream
    and updates self.state. Commands are sent synchronously via _send_command.

    Locking contract (KAMP-284). ``self._lock`` guards the pair
    ``(self._lookahead_path, the playlist slot it names in mpv)``. Every site
    that reads ``_lookahead_path`` and conditionally issues
    ``playlist-remove <slot>`` — ``seek``, ``preload_next``, ``play``,
    ``load_paused``, and the ``end-file/eof`` handler — must perform the read,
    the mutation, and the matching IPC send while holding ``_lock``. No user
    callback and no unrelated ``sendall`` may execute under ``_lock``; the
    transports own their own write serialization so JSON frames cannot
    interleave on the wire. Race A (KAMP-261) is prevented by this scope
    alone: two parallel "I see lookahead, going to remove it" critical
    sections are impossible because both sit under the same ``_lock``.

    Known boundary glitch: a ``seek`` issued at the exact instant of a
    natural-EOF transition can land on the new track because the ``seek``
    command itself is sent outside ``_lock`` (the ``_lookahead_path`` check
    is not). ``file-loaded`` resets ``state.position = 0`` on the new track,
    so the misdirected seek is visible for at most one frame.
    """

    def __init__(self, mpv_bin: str = "mpv", *, metering: bool = True) -> None:
        """Spawn an mpv and connect to it.

        *metering* off drops the astats filter graph and the ffmpeg log level
        that feed :attr:`on_audio_level`. the Crate's preview engine (KAMP-651)
        turns it off: its levels must never reach the main VU meter, and without
        it mpv writes ~20 lines a second into a pipe for nobody. Leaving
        ``on_audio_level`` unset would also suppress the meter, but only because
        the stdout reader always drains — this removes the traffic instead of
        relying on that.
        """
        self.state = PlaybackState()
        self._metering = metering
        # had_lookahead is True when mpv transitioned gaplessly (slot 1 became
        # slot 0) at this eof; False when mpv went idle. The callback uses this
        # to decide whether to issue engine.play(next_path) — calling play()
        # after a gapless transition would clobber it with loadfile replace.
        self.on_track_end: Callable[[bool], None] | None = None
        self.on_file_loaded: Callable[[], None] | None = None
        # Called (outside _lock) with a newly registered remote next-track. The
        # owner resolves its playable uri, off the calling thread because that
        # can mean an HTTP refresh, and hands it to preload_next_url(). None
        # leaves remote tracks without a gapless lookahead.
        self.on_remote_lookahead: Callable[["Track"], None] | None = None
        self.on_play_state_changed: Callable[[], None] | None = None
        # Called with (left_db, right_db, crest_db, peak_db); for mono, left==right.
        self.on_audio_level: Callable[[float, float, float, float], None] | None = None
        self._mpv_bin = mpv_bin
        self._proc: subprocess.Popen[bytes] | None = None
        # Win32 Job Object that the spawned mpv is assigned to so it dies
        # with the daemon (KAMP-283). Win32-only; None on POSIX or if the
        # Job Object API is unavailable.
        self._job: _WindowsJobObject | None = None
        self._ipc: _IPCTransport = _make_ipc_transport()
        self._reader_thread: threading.Thread | None = None
        self._stdout_reader_thread: threading.Thread | None = None
        # See class docstring for the locking contract. Plain Lock (not RLock):
        # no callback ever runs under this lock, so reentry is impossible and
        # an RLock would only mask accidental re-acquisitions.
        self._lock = threading.Lock()
        # One-shot seek applied on the next file-loaded event (set by load_paused).
        # Stored here rather than in on_file_loaded so it doesn't clobber the
        # external callback chain wired up after engine creation.
        self._pending_seek: float | None = None
        # Why mpv ended the last file: "eof", "error", "network", "redirect",
        # "stop", or "" before anything has ended (KAMP-673). Set in _handle_event
        # just before on_track_end fires, so a callback that needs to tell a clean
        # finish from a failed open can ask. Read via `last_end_reason`.
        self._last_end_reason: str = ""
        # Path of the track pre-appended to mpv's playlist as a gapless lookahead.
        # None means mpv's playlist has only the current track (slot 0).
        self._lookahead_path: Path | None = None
        # Resolved uri for a lookahead whose queue snapshot is remote; mutually
        # exclusive with _lookahead_path. Usually a CDN URL, but a local path
        # when a downloaded purchase's stale snapshot still reads remote
        # (KAMP-790). Teardown treats both fields identically.
        self._lookahead_url: str | None = None
        # Track ID of the track registered in the lookahead slot.  Set eagerly
        # by preload_next() — before the URL is fetched — so preload_next_url()
        # can reject stale pre-fetch results after a queue change.
        self._lookahead_id: int | None = None
        # URI most recently passed to play() or load_paused(); used to include
        # the failing URL in end-file error log messages.
        self._current_uri: str | None = None
        self._start_mpv()

    def _start_mpv(self) -> None:  # pragma: no cover
        """Launch mpv and connect to its IPC channel.

        Note (KAMP-559): a fresh mpv starts with both afade filters at unity. There is
        no mid-session restart today, but if crash-recovery is ever added it must
        re-apply the mute fade (send `kamp-mute` when `state.muted`) — otherwise a
        restart would play unmuted while `state.muted`/the slider still read muted.
        """
        # Create the Job Object before Popen so we can assign mpv immediately
        # after it spawns. We rely on nested Jobs (Win8+) rather than
        # CREATE_BREAKAWAY_FROM_JOB — breakaway requires the parent's Job to
        # set BREAKAWAY_OK, which Electron's default Job does not, and Popen
        # would fail with ERROR_ACCESS_DENIED. Nested Jobs let mpv be in both
        # Electron's outer Job and ours; either closing kills mpv, which is
        # exactly the cleanup we want. Job creation is best-effort — log and
        # continue if it fails.
        creationflags = 0
        if sys.platform == "win32":
            creationflags = _CREATE_NO_WINDOW
            try:
                self._job = _WindowsJobObject()
            except OSError as exc:
                logger.warning(
                    "Could not create Win32 Job Object; mpv may survive "
                    "daemon exit. (%s)",
                    exc,
                )
                self._job = None

        # mpv silently ignores a --script= path that doesn't exist, which turns
        # the script-message-driven transport controls into no-ops with no error
        # anywhere. Surface it loudly: in the frozen app this file must be staged
        # into the bundle by kamp.spec (KAMP-519); a missing file here means the
        # packaging regressed.
        if not _FADE_SCRIPT.exists():
            logger.warning(
                "Fade script not found at %s — pause/stop/resume fades and the "
                "transport controls that depend on them will be no-ops. "
                "(packaging bug: kamp_fade.lua not bundled?)",
                _FADE_SCRIPT,
            )

        # The metering pair is optional; everything else is load-bearing. In
        # particular --script and both @kampfade/@kampmute filters must survive,
        # because pause/resume/stop/mute are pure script-messages and are silent
        # no-ops without them (KAMP-519).
        metering_args = (
            [
                # Surface ametadata=print output (AV_LOG_VERBOSE) on stdout so
                # _stdout_reader_loop can parse per-channel RMS at ~20 Hz
                # without polling the IPC socket.
                "--msg-level=ffmpeg=v",
                # %N% is mpv's percent-encoding for the graph value; N is the
                # byte length computed from _LEVEL_FILTER_GRAPH so it stays
                # accurate if the filter string ever changes.
                f"--af=lavfi=graph=%{len(_LEVEL_FILTER_GRAPH)}%{_LEVEL_FILTER_GRAPH}",
            ]
            if self._metering
            else []
        )

        try:
            self._proc = self._spawn_mpv(metering_args, creationflags)
        except OSError as exc:
            # A missing or blocked mpv.exe raises here, before any IPC wait;
            # without this it escaped as a bare traceback too (KAMP-788).
            raise MpvStartError(
                f"could not launch mpv at '{self._mpv_bin}': {exc}"
            ) from exc
        self._assign_to_job()
        self._connect_ipc()

    def _spawn_mpv(
        self, metering_args: list[str], creationflags: int
    ) -> subprocess.Popen[bytes]:  # pragma: no cover
        return subprocess.Popen(
            [
                self._mpv_bin,
                # MUST stay first: mpv resolves config loading in a pre-parse pass,
                # so a later --no-config can still let ~/.config/mpv/mpv.conf win
                # and silently undo the cache bounds below. It also stops
                # ~/.config/mpv/scripts/ loading alongside kamp_fade.lua. Nothing
                # kamp needs comes from config files — --input-media-keys=no is
                # passed explicitly and all control is over IPC, not input.conf.
                "--no-config",
                # The demuxer cache is deliberately NOT bounded here (KAMP-718).
                #
                # mpv's defaults are video-sized (150 MiB forward + 50 MiB back,
                # with --cache-secs at ~1000h so bytes are the only cap), which
                # looked like the obvious cause of mpv settling at ~460 MiB against
                # ~105 idle. Capping at 32/16 MiB was tried and measured on BOTH
                # paths, and it does nothing:
                #
                #   local playback  - the cache never binds at all; mpv reads ahead
                #                     per --demuxer-readahead-secs=1 and was measured
                #                     holding 0.05 MiB.
                #   streaming       - the cache does bind, but occupancy is only
                #                     ~10-12 MiB, far below both the 32 MiB cap and
                #                     mpv's own 150 MiB default. The cap is inert.
                #
                # And the growth is decoupled from it: RSS climbed 364 -> 405 MiB
                # while `demuxer-cache-state.total-bytes` stayed flat at 10-12. The
                # real driver is per-track allocator churn (~12 MiB/track measured
                # locally, more on streams), which plateaus but at a high level.
                #
                # Re-adding these flags would constrain streaming for no measured
                # benefit while carrying the KAMP-508 fade risk: a thin cache lets a
                # demuxer underrun stall PTS while kamp_fade.lua's wall-clock
                # timeout keeps running, landing a pause on un-faded audio. Measure
                # occupancy first if anyone is tempted again.
                "--no-video",
                "--idle=yes",
                # Start paused (KAMP-794). An idle mpv otherwise reports
                # pause=false, which reads as playing=True with nothing loaded,
                # so after a restart the play button sent pause instead of
                # resume. play() always unpauses and load_paused() pauses, so
                # neither depends on the startup value.
                "--pause",
                # Open the gapless lookahead (slot 1) before the boundary
                # (KAMP-799). With mpv's default, the next entry is opened only
                # when the current one ends: instant for a local file, but a TLS
                # handshake + HTTP request + demuxer probe for a stream, so the
                # output ran dry and every streamed album gapped despite slot 1
                # being armed. mpv starts the prefetch once the current file's
                # demuxer cache reaches EOF, which for a few-MB stream (the cache
                # is unbounded, see above) is seconds into the track.
                #
                # Limit: mpv prefetches one entry once. If slot 1 is removed and
                # re-appended after the prefetch began (a late queue edit), the
                # new entry may be opened at the boundary as before, so that one
                # transition can still gap. mpv marks this option experimental.
                "--prefetch-playlist=yes",
                "--really-quiet",
                f"--input-ipc-server={self._ipc.server_arg}",
                f"--script={_FADE_SCRIPT}",
                # Prevent mpv from intercepting media keys via its IOKit HID tap.
                # Media key events are now handled by the Electron now-playing-helper
                # subprocess via MPRemoteCommandCenter (registered by the process
                # that owns MPNowPlayingInfoCenter, which is now the helper).
                "--input-media-keys=no",
                *metering_args,
                # Persistent afade gain stage for click-free pause/stop/resume fades,
                # appended AFTER the analysis chain so the ametadata parser is untouched.
                # Parked at unity (start_time far in the future); the kamp_fade.lua
                # script re-arms type/start_time via af-command. afade interpolates the
                # gain per-sample (curve=hsin raised cosine) -- no zipper. See _FADE_LUA.
                "--af-append=@kampfade:lavfi=[afade=type=out:curve=hsin:"
                f"start_time=1000000000:duration={_FADE_SECS}]",
                # Second, independent afade for user mute (KAMP-559). Kept separate
                # from @kampfade so mute and pause/resume never fight over one filter;
                # kamp_fade.lua re-arms it via af-command on kamp-mute/kamp-unmute and
                # re-applies it after seeks/loads (which reset afade to unity).
                "--af-append=@kampmute:lavfi=[afade=type=out:curve=hsin:"
                f"start_time=1000000000:duration={_FADE_SECS}]",
            ],
            stdout=subprocess.PIPE,
            # Capture stderr so we can surface it if mpv fails to start.
            stderr=subprocess.PIPE,
            creationflags=creationflags,
        )

    def _assign_to_job(self) -> None:  # pragma: no cover
        assert self._proc is not None
        if self._job is not None:
            try:
                # Popen._handle is the Win32 process HANDLE; underscore-prefixed
                # but stable since Python 3.7. getattr keeps mypy happy on POSIX.
                self._job.assign(int(getattr(self._proc, "_handle")))
            except OSError as exc:
                logger.warning(
                    "Could not assign mpv to Win32 Job Object; mpv may "
                    "survive daemon exit. (%s)",
                    exc,
                )

    def _connect_ipc(self) -> None:  # pragma: no cover
        assert self._proc is not None
        started = time.monotonic()
        try:
            self._ipc.open(timeout=_IPC_HARD_SECS, proc=self._proc)
        except RuntimeError as exc:
            # Re-raise with the binary path so PATH/installation issues are
            # obvious in logs (the transport doesn't know which mpv we asked for).
            raise MpvStartError(
                f"{exc} Is '{self._mpv_bin}' installed and on PATH?"
            ) from None
        # Logged on every start so a slow or failing launch leaves timing data
        # in daemon.log; KAMP-788 had none to diagnose from.
        logger.info("mpv IPC ready after %.2fs", time.monotonic() - started)
        self._observe_properties()
        self._reader_thread = threading.Thread(
            target=self._read_loop, daemon=True, name="mpv-reader"
        )
        self._reader_thread.start()
        assert self._proc.stdout is not None
        self._stdout_reader_thread = threading.Thread(
            target=self._stdout_reader_loop,
            args=(self._proc.stdout,),
            daemon=True,
            name="mpv-stdout-reader",
        )
        self._stdout_reader_thread.start()

    def _observe_properties(self) -> None:  # pragma: no cover
        """Ask mpv to stream property changes for state tracking."""
        for obs_id, prop in _OBSERVED:
            self._send_command("observe_property", obs_id, prop)

    def _stdout_reader_loop(self, stream: Any) -> None:
        """Background thread: parse ametadata=print output from mpv's stdout.

        mpv surfaces AV_LOG_VERBOSE messages on stdout when launched with
        --msg-level=ffmpeg=v. The astats filter emits per-channel RMS,
        Crest_factor, and Peak_level at ~20 Hz (2205-sample frames). Each
        frame produces a header followed by metric lines per channel:

            [ffmpeg] Parsed_ametadata_0: frame:3    pts:6615  pts_time:0.15
            [ffmpeg] Parsed_ametadata_0: lavfi.astats.1.RMS_level=-18.5
            [ffmpeg] Parsed_ametadata_0: lavfi.astats.1.Crest_factor=12.3
            [ffmpeg] Parsed_ametadata_0: lavfi.astats.1.Peak_level=-6.1
            [ffmpeg] Parsed_ametadata_0: lavfi.astats.2.RMS_level=-19.1
            [ffmpeg] Parsed_ametadata_0: lavfi.astats.2.Crest_factor=11.8
            [ffmpeg] Parsed_ametadata_0: lavfi.astats.2.Peak_level=-7.3

        Channels are accumulated until the next frame header, then emitted as
        (left_db, right_db, crest_db, peak_db). Mono files produce only
        channel 1; we mirror it to both outputs. Crest_factor channels are
        averaged. Peak_level takes the max across channels.
        Pausing silences the filter graph — no lines appear during pause.
        """
        channels: dict[int, float] = {}
        crest_channels: dict[int, float] = {}
        peak_channels: dict[int, float] = {}
        _DEFAULT_CREST = 14.0  # typical music default when data is missing

        def _emit() -> None:
            if not channels or self.on_audio_level is None:
                return
            left = channels.get(1, -120.0)
            right = channels.get(2, left)  # mirror channel 1 for mono
            crest_vals = list(crest_channels.values())
            crest_db = (
                sum(crest_vals) / len(crest_vals) if crest_vals else _DEFAULT_CREST
            )
            peak_db = max(peak_channels.values()) if peak_channels else max(left, right)
            self.on_audio_level(left, right, crest_db, peak_db)

        for raw_line in stream:
            line = raw_line.decode(errors="replace").strip()
            if _FRAME_HDR_RE.match(line):
                _emit()
                channels = {}
                crest_channels = {}
                peak_channels = {}
            else:
                m = _AMETADATA_RE.match(line)
                if m:
                    key, raw_val = m.group(1), m.group(2)
                    if key.startswith("lavfi.astats."):
                        parts = key.split(".")
                        try:
                            ch = int(parts[2])
                        except (ValueError, IndexError):
                            continue
                        if key.endswith(".RMS_level"):
                            try:
                                channels[ch] = max(float(raw_val), -120.0)
                            except ValueError:
                                channels[ch] = -120.0
                        elif key.endswith(".Crest_factor"):
                            try:
                                crest_channels[ch] = float(raw_val)
                            except ValueError:
                                pass
                        elif key.endswith(".Peak_level"):
                            try:
                                peak_channels[ch] = max(float(raw_val), -120.0)
                            except ValueError:
                                pass
        _emit()  # flush final frame

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def play(self, path: str | Path) -> None:
        # loadfile replace clears mpv's entire playlist, including any lookahead.
        # _lookahead_path mutation and the IPC send are paired under _lock so a
        # concurrent end-file/eof handler cannot observe a stale lookahead value.
        # state.position / state.duration are reset HERE (synchronously) so any
        # WS notification fired by a caller — e.g. _on_track_end_notify's
        # app.state.notify_track_changed() right after this returns — captures
        # the new track at 0:00 instead of the finishing track's stale final
        # position. mpv's later file-loaded event will redundantly re-set these
        # to the same values, but the timing matters: the reader thread is
        # single-threaded, so file-loaded cannot be processed until the entire
        # on_track_end chain returns, by which point a stale notify has already
        # gone out.
        logger.info("engine.play: loading %s", path)
        with self._lock:
            self._lookahead_path = None
            self._lookahead_url = None
            self._lookahead_id = None
            self._current_uri = str(path)
            self.state.position = 0.0
            self.state.duration = 0.0
            self.state.position_updated_at = time.time()
            self._send_command("loadfile", str(path), "replace")
        # Pause-toggle is unrelated to the lookahead slot; send outside the lock.
        self._send_command("set_property", "pause", False)

    def load_paused(self, path: Path | str, position: float = 0.0) -> None:
        """Load *path* into mpv, paused at *position*, without starting playback.

        Used on daemon startup to restore the previous session state without
        auto-resuming — the user must press play explicitly.

        The seek is deferred to the ``file-loaded`` event so it only runs after
        the demuxer is ready — seek commands sent before that point are silently
        dropped by mpv.  The position is stored in ``_pending_seek`` rather than
        in ``on_file_loaded`` so it doesn't overwrite callbacks wired externally.
        """
        # loadfile replace clears mpv's entire playlist, including any lookahead.
        # See play() for the locking + state-reset rationale.
        self._pending_seek = position if position > 0 else None
        with self._lock:
            self._lookahead_path = None
            self._lookahead_url = None
            self._lookahead_id = None
            self.state.position = 0.0
            self.state.duration = 0.0
            self.state.position_updated_at = time.time()
            # Pre-set pause so mpv inherits the paused state on loadfile.
            # pause=yes in the loadfile options arg defers the network connection
            # for remote URLs, preventing demux and leaving duration=0. Sending
            # set_property pause True first is processed before loadfile, so mpv
            # starts buffering normally but won't advance the playback clock.
            self._current_uri = str(path)
            self._send_command("set_property", "pause", True)
            self._send_command("loadfile", str(path), "replace")
        self._send_command("set_property", "pause", True)

    def preload_next(self, next_track: "Track | None", *, retry: bool = False) -> None:
        """Keep mpv's slot-1 playlist entry in sync with next_track.

        Called after file-loaded and after any queue mutation that may change
        which track follows the current one.  Idempotent: no-op if path unchanged.

        A newly registered remote next-track fires ``on_remote_lookahead`` so
        every call site (file-loaded and all the queue-edit endpoints) gets the
        same off-thread resolve (KAMP-790). ``retry=True`` re-fires it for the
        same track while slot 1 is still empty, so a failed resolve is retried.

        _lookahead_path is cleared before playlist-remove is sent so that a
        concurrent end-file/eof event on the reader thread sees has_lookahead=False
        and falls back to engine.play() — correct track, non-gapless.  An optimistic
        update (set path first) is intentionally avoided: if the old lookahead played
        gaplessly before the removal landed in mpv, on_track_end would skip
        engine.play() and queue.next() would advance past the wrong track.

        The entire body runs under _lock so the guard-window check, the
        _lookahead_path mutation, and the playlist-remove/loadfile send happen
        atomically with respect to a concurrent end-file/eof handler.
        """
        # Remote tracks: the playable uri is resolved off-thread by
        # on_remote_lookahead, which hands it to preload_next_url(); passing the
        # raw bandcamp: URI to mpv would silently fail.
        is_remote = next_track is not None and next_track.is_remote
        path = None if (next_track is None or is_remote) else next_track.file_path
        next_id = next_track.id if next_track is not None else None
        with self._lock:
            fire_hook = self._sync_lookahead_slot(path, next_id, is_remote, retry)
        # Outside the lock: _lock is a plain Lock, and a hook that resolves
        # synchronously calls preload_next_url(), which takes it again.
        if fire_hook and next_track is not None and self.on_remote_lookahead:
            self.on_remote_lookahead(next_track)

    def _sync_lookahead_slot(
        self, path: Path | None, next_id: int | None, is_remote: bool, retry: bool
    ) -> bool:
        """preload_next's locked body. Returns True when the remote hook should fire."""
        slot_armed = self._lookahead_path is not None or self._lookahead_url is not None
        # Idempotent: no-op when the registered lookahead track hasn't changed.
        # For remote tracks path is always None, so _lookahead_id distinguishes
        # "same remote track" from "different remote track in the lookahead slot."
        # An armed slot for the same id is also kept when the snapshot's path
        # differs: a fresh local snapshot of a track whose stale remote snapshot
        # armed slot 1 with its local file (via preload_next_url) would otherwise
        # remove and re-append it, and inside the guard window lose gapless
        # (KAMP-790). Only real ids count: two id-less tracks are not "the same".
        if next_id == self._lookahead_id and (
            path == self._lookahead_path or (next_id is not None and slot_armed)
        ):
            # file-loaded passes retry=True so a resolve that failed (e.g. at
            # startup, before Electron's proxy relay is up) is tried again.
            return retry and is_remote and not slot_armed
        if slot_armed:
            self._lookahead_path = None  # clear before sending remove (see docstring)
            self._lookahead_url = None
            self._send_command("playlist-remove", 1)
        # Register the incoming track eagerly so preload_next_url() can reject
        # stale pre-fetch results that arrive after a subsequent queue change.
        self._lookahead_id = next_id
        if path is not None:
            # Skip the append when we're within the gapless danger window.
            # mpv would trigger an immediate EOF transition the moment the
            # file lands in slot 1, stopping time-pos events and leaving the
            # queue in a half-transitioned state.  on_track_end will start
            # the next track via engine.play() when the current track ends.
            if (
                self.state.duration > 0
                and self.state.position > self.state.duration - _GAPLESS_GUARD_SECS
            ):
                return False
            self._send_command("loadfile", str(path), "append")
            self._lookahead_path = path
        return is_remote

    def preload_next_url(self, url: str, track_id: int) -> None:
        """Pre-load a resolved uri into mpv's slot-1 for a remote-snapshot track.

        Called (usually from a background thread) once on_remote_lookahead has
        resolved the track's preferred source. The uri is anything mpv can open:
        a CDN URL for a stream, or a local path for a downloaded purchase whose
        queue snapshot is stale (KAMP-790). Discards stale results whose
        track_id no longer matches the registered lookahead track (i.e. the
        queue changed while the resolve was in flight).
        """
        with self._lock:
            if self._lookahead_id != track_id:
                return  # queue changed while pre-fetch was in flight
            if url == self._lookahead_url:
                return
            if self._lookahead_url is not None:
                self._lookahead_url = None
                self._send_command("playlist-remove", 1)
            if (
                self.state.duration > 0
                and self.state.position > self.state.duration - _GAPLESS_GUARD_SECS
            ):
                return
            self._send_command("loadfile", url, "append")
            self._lookahead_url = url

    @property
    def has_lookahead(self) -> bool:
        """True when a next-track is pre-appended to mpv's playlist."""
        return self._lookahead_path is not None or self._lookahead_url is not None

    @property
    def pid(self) -> int | None:
        """mpv's process id, or None before it spawns.

        Read each tick by the diagnostics sampler (KAMP-716) rather than
        captured once. Today mpv is spawned once, from the constructor, and
        never respawned (KAMP-788 checked this: it is why the long IPC wait
        can only delay startup), but a stored pid would go stale the moment
        crash recovery is added. Deliberately a read-only property
        and not a spawn callback: a callback is the shape that silently
        no-ops when a wrapper forgets to forward it (see the KAMP-436 lesson).
        """
        proc = self._proc
        return proc.pid if proc is not None else None

    def pause(self) -> None:
        self._send_command("script-message", "kamp-pause")

    def resume(self) -> None:
        self._send_command("script-message", "kamp-resume")

    def seek(self, position: float) -> None:
        # Hold _lock so this check+clear is atomic with the end-file handler's
        # playlist-remove 0 + _lookahead_path = None sequence on the reader
        # thread (Race A prevention). The seek command itself is sent outside
        # the lock — it does not touch _lookahead_path. The "boundary glitch"
        # named in the class docstring lives here: a seek issued at the exact
        # instant of natural EOF can land on the new track because there is no
        # lock held between the playlist-remove 1 send and the seek send.
        # file-loaded resets state.position to 0 immediately, so the
        # misdirected seek is visible for at most one frame.
        #
        # _lock is NOT reentrant, and the file-loaded handler calls this method
        # on the reader thread. That branch must stay lock-free — see the note
        # there before wrapping its reset.
        with self._lock:
            # Only remove the lookahead when the seek target lands within the
            # gapless danger window.  Seeking to an early/middle position carries
            # no gapless risk — removing the lookahead there breaks gapless at
            # the track's natural EOF without any benefit (KAMP-261 / KAMP-276).
            if (
                (self._lookahead_path is not None or self._lookahead_url is not None)
                and self.state.duration > 0
                and position > self.state.duration - _GAPLESS_GUARD_SECS
            ):
                self._lookahead_path = None
                self._lookahead_url = None
                self._lookahead_id = None
                self._send_command("playlist-remove", 1)

            # Record where we are going rather than waiting to be told (KAMP-686).
            #
            # state.position is otherwise written only by the reader thread on a
            # time-pos event, so for a full IPC round trip after a seek every
            # consumer reads where playback USED to be. The 4 Hz main snapshot
            # papers over that within one frame; the Crate deck does not, because
            # the preview publishes on transitions only and nothing follows to
            # correct the anchor it interpolates from.
            #
            # This is the norm, not a special case: play(), load_paused() and the
            # file-loaded handler all write position eagerly for the same reason
            # — play()'s comment spells it out. seek() was the one that didn't.
            #
            # Inside the lock, and after the removal above, so the two land
            # together: preload_next gates on position against the same guard
            # window, and a call slipping between them would read the PRE-seek
            # position, judge the seek safe, and re-arm the lookahead into the
            # window the removal just cleared.
            #
            # Clamped to what mpv will actually do, since the value outlives the
            # moment: __main__ persists state.position every few seconds and the
            # restore path feeds it back as a pending seek. duration is 0.0
            # during load, and clamping to that would record a 0 for every seek.
            recorded = max(0.0, position)
            if self.state.duration > 0:
                recorded = min(recorded, self.state.duration)
            self.state.position = recorded
            self.state.position_updated_at = time.time()
        # Raw, not clamped: mpv's own bounds are authoritative, and second-
        # guessing them here would mean trusting our duration over its.
        self._send_command("seek", position, "absolute")

    def current_position(self) -> float:
        """Where the current track is, or will be once a restore lands (KAMP-793).

        After a session restore, load_paused() reports 0.0 and holds the real
        offset in _pending_seek until file-loaded, which for a stream can take
        seconds. Anything deciding on the position (Previous's 2-second rule)
        must see the offset the user is about to resume from.
        """
        pending = self._pending_seek
        return pending if pending is not None else self.state.position

    def restart(self) -> None:
        """Return the current track to its start, keeping it loaded (KAMP-793).

        While a restore seek is pending, mpv has not finished opening the file,
        so a seek sent now would be dropped and the pending one would then land
        on the old offset. The file is loading at 0 anyway, so restarting there
        means cancelling the pending seek. Plays-or-pauses state is untouched.
        """
        if self._pending_seek is not None:
            self._pending_seek = None
            return
        self.seek(0.0)

    def stop(self) -> None:
        # Pause and seek to the beginning rather than unloading the file.
        # mpv's "stop" command unloads the file, making resume() a no-op.
        # Pausing + seeking keeps the track loaded so play() via resume() works.
        # The seek is issued by the Lua kamp-stop handler after the fade completes.
        self._send_command("script-message", "kamp-stop")

    @property
    def last_end_reason(self) -> str:
        """Why mpv ended the most recent file (KAMP-673).

        ``"eof"`` is a clean finish; ``"error"``, ``"network"`` and ``"redirect"``
        are a file that would not open or buffer — a dead CDN URL, a 403, a 410.
        Both arrive at ``on_track_end``, so a callback that must tell them apart
        reads this.
        """
        return self._last_end_reason

    def unload(self) -> None:
        # Fully unload the current file from mpv using mpv's "stop" command.
        # Used before deleting a file that is loaded but not actively playing;
        # "stop" reason in the end-file event does NOT trigger queue advancement.
        with self._lock:
            self._lookahead_path = None
            self._lookahead_url = None
            self._lookahead_id = None
            self._current_uri = None
            self.state.playing = False
            self.state.position = 0.0
            self.state.duration = 0.0
            self.state.position_updated_at = time.time()
            self._send_command("stop")

    @property
    def volume(self) -> int:
        return self.state.volume

    @volume.setter
    def volume(self, value: int) -> None:
        # INVARIANT (KAMP-559): mpv's `volume` property is the logical level and is
        # written ONLY here. Mute does NOT touch it — muting fades via the separate
        # `kampmute` afade (below), leaving `volume` at the logical level so unmute
        # can fade back in to it. Dragging the slider unmutes: send a fade-in so the
        # new level is audible if the kampmute gate was closed.
        was_muted = self.state.muted
        self.state.volume = max(0, min(100, value))
        self.state.muted = False
        self._send_command("set_property", "volume", self.state.volume)
        if was_muted:
            self._send_command("script-message", "kamp-unmute")

    @property
    def muted(self) -> bool:
        return self.state.muted

    @muted.setter
    def muted(self, value: bool) -> None:
        # KAMP-559: mute is a click-free fade via the dedicated `kampmute` afade
        # filter (script-message → kamp_fade.lua), NOT mpv's `mute` property (owned
        # by the resume gate, KAMP-508) and NOT a `volume`-property jump (a stepped
        # volume ramp is zipper noise, KAMP-508). The slider drops to 0 on mute and
        # restores the remembered level on unmute; the `volume` property is left at
        # the logical level throughout so the fade math and unmute restore work.
        want = bool(value)
        if want == self.state.muted:
            return
        if want:
            self.state.pre_mute_volume = self.state.volume
            self.state.volume = 0
            self.state.muted = True
            self._send_command("script-message", "kamp-mute")
        else:
            self.state.muted = False
            self.state.volume = self.state.pre_mute_volume
            self._send_command("script-message", "kamp-unmute")

    def shutdown(self) -> None:
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            proc.terminate()
            # Reap it. Dropping the Popen without waiting leaves a zombie until
            # some later subprocess call happens to sweep it, which is harmless
            # for the one engine that lives as long as the daemon but not for
            # the Crate's preview engine (KAMP-651), which is spawned and killed
            # repeatedly as it idles out. Bounded so a wedged mpv cannot stall
            # daemon shutdown; the Win32 Job Object below is the backstop.
            try:
                proc.wait(timeout=2.0)
            except Exception:  # noqa: BLE001 - including TimeoutExpired
                pass
        # Releasing the Job handle triggers KILL_ON_JOB_CLOSE, a backstop in
        # case mpv didn't exit on terminate(). Win32-only; None on POSIX.
        if self._job is not None:
            self._job.close()
            self._job = None
        # Closing the transport unblocks the reader thread's blocking recv()
        # so the daemon shuts down cleanly. Tolerate cleanup errors so a
        # crashing transport never aborts daemon shutdown.
        try:
            self._ipc.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Internal: IPC send/receive
    # ------------------------------------------------------------------

    def _send_command(self, *args: object) -> None:
        """Serialize and send a command to mpv over the IPC channel.

        Does not take ``_lock``; the transport owns its own write lock so JSON
        frames cannot interleave on the wire. Callers that pair a state
        mutation with a specific IPC send (``play``, ``preload_next``, the
        end-file handler, etc.) hold ``_lock`` around the pair themselves.
        """
        msg = json.dumps({"command": list(args)}) + "\n"
        try:
            self._ipc.sendall(msg.encode())
        except OSError:
            logger.warning("Failed to send command to mpv: %s", args)

    def _read_loop(self) -> None:  # pragma: no cover
        """Background thread: read JSON events from mpv and dispatch them."""
        buf = b""
        while True:
            chunk = self._ipc.recv(4096)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                event: Any = None
                try:
                    event = json.loads(line)
                    self._handle_event(event)
                except json.JSONDecodeError:
                    pass
                except Exception:
                    # The reader thread is the ONLY producer of state.position /
                    # state.duration updates and the ONLY driver of
                    # on_file_loaded / on_track_end. If it dies, the UI silently
                    # freezes until daemon restart (KAMP-284 regression).
                    # Swallow anything a handler or user callback throws, log
                    # loudly, and keep reading.
                    logger.exception(
                        "mpv reader: unhandled exception in _handle_event(%r); "
                        "continuing",
                        event if event is not None else line,
                    )

    def _handle_event(self, event: dict[str, object]) -> None:
        """Update state and fire callbacks in response to an mpv event."""
        name = event.get("event")

        if name == "property-change":
            prop = event.get("name")
            data = event.get("data")
            if prop == "time-pos" and isinstance(data, (int, float)):
                self.state.position = float(data)
                self.state.position_updated_at = time.time()
            elif prop == "duration" and isinstance(data, (int, float)):
                self.state.duration = float(data)
            elif prop == "pause" and isinstance(data, bool):
                new_playing = not data
                changed = new_playing != self.state.playing
                self.state.playing = new_playing
                if changed and self.on_play_state_changed is not None:
                    self.on_play_state_changed()
            elif prop == "paused-for-cache" and isinstance(data, bool):
                # Deliberately does NOT touch `playing`: this is a stall, not a
                # user pause, so the transport and play button must read unchanged.
                # Its only consumer is _state_snapshot, which stops extrapolating
                # position while it is set (KAMP-718).
                self.state.paused_for_cache = data
            elif prop == "demuxer-cache-state" and isinstance(data, dict):
                # mpv omits fields from this dict depending on the stream, so a
                # missing total-bytes must not raise on the reader thread.
                total = data.get("total-bytes")
                if isinstance(total, (int, float)):
                    self.state.demuxer_cache_bytes = int(total)

        elif name == "file-loaded":
            # Reset stale values from the previous track so preload_next's guard
            # (duration > 0 and position > duration - _GAPLESS_GUARD_SECS) does
            # not fire on the new file-loaded event and block the lookahead re-arm.
            #
            # It is the DURATION reset that disarms that guard (KAMP-686). The
            # position reset no longer survives the pending seek below, which now
            # records its own target — so a restored session near the end of a
            # track still re-arms its lookahead, on duration alone.
            #
            # Must stay lock-free: seek() takes _lock, which is a plain Lock, so
            # wrapping this block to make the reset atomic would deadlock the
            # reader thread on the very first restored session.
            self.state.position = 0.0
            self.state.duration = 0.0
            self.state.position_updated_at = time.time()
            if self._pending_seek is not None:
                self.seek(self._pending_seek)
                self._pending_seek = None
            if self.on_file_loaded is not None:
                self.on_file_loaded()

        elif name == "end-file":
            # Recorded BEFORE dispatch, so a callback can ask why the file ended
            # (KAMP-673). mpv distinguishes a clean finish from a failed open, and
            # the two branches below then hand both to the same on_track_end — so
            # a preview whose signed URL expired mid-listen is indistinguishable
            # from a record that simply ended, and gets silently skipped.
            #
            # An attribute rather than a second callback, deliberately. The main
            # player CHAINS on_track_end by capture-and-reassign at four sites
            # (queue advance, scrobble, notify, deferred drain): a new callback
            # fired *instead* would stall its queue forever on a dead CDN URL --
            # the exact bug the error branch below was added to fix -- and one
            # fired *as well* would have the main queue advance while a preview
            # retried. This leaves the shared contract untouched.
            self._last_end_reason = str(event.get("reason") or "")
            if event.get("reason") == "eof":
                # Hold _lock across the read+send+clear so a concurrent seek()
                # cannot send playlist-remove 1 while we are sending
                # playlist-remove 0 (Race A: double-remove empties mpv's
                # playlist, sending it idle and stopping time-pos events).
                # _lookahead_path is cleared INSIDE the lock so callers seeing
                # has_lookahead==False after this point reflect mpv's true
                # state. The user callback is invoked OUTSIDE the lock so a
                # slow callback (e.g. Last.fm scrobble) cannot block FastAPI
                # threads on seek/pause/resume (KAMP-284).
                with self._lock:
                    had_lookahead = (
                        self._lookahead_path is not None
                        or self._lookahead_url is not None
                    )
                    if had_lookahead:
                        # When a lookahead was present, mpv already transitioned
                        # gaplessly and the finished entry sits at slot 0.
                        # Remove it now to restore the invariant
                        # (current = slot 0, lookahead = slot 1).
                        self._send_command("playlist-remove", 0)
                        # mpv has already transitioned to the new track, but
                        # state.position/duration still reflect the finishing
                        # track — file-loaded for the new track can't be
                        # processed until this whole callback chain returns
                        # (single-threaded reader). Reset synchronously so any
                        # WS notify the callback fires (e.g.
                        # _on_track_end_notify's notify_track_changed) ships
                        # the new track at 0:00 instead of a stale position.
                        self.state.position = 0.0
                        self.state.duration = 0.0
                        self.state.position_updated_at = time.time()
                    self._lookahead_path = None
                    self._lookahead_url = None
                    self._lookahead_id = None
                logger.info("eof: had_lookahead=%s firing on_track_end", had_lookahead)
                # had_lookahead tells the callback whether mpv already advanced
                # so it can skip calling engine.play(next_path) — calling play()
                # after a gapless transition would clobber it with loadfile
                # replace.
                if self.on_track_end is not None:
                    self.on_track_end(had_lookahead)
                logger.info(
                    "eof: on_track_end returned (had_lookahead=%s)", had_lookahead
                )

            elif event.get("reason") in ("error", "network", "redirect"):
                # mpv failed to open or buffer the stream (expired CDN URL,
                # network drop, HTTP 403/404). Advance the queue rather than
                # stalling silently. "stop" is intentional (loadfile replace or
                # stop command) and must NOT advance the queue.
                logger.warning(
                    "end-file: reason=%s file_error=%r uri=%s — advancing queue",
                    event.get("reason"),
                    event.get("file_error"),
                    self._current_uri,
                )
                if self.on_track_end is not None:
                    self.on_track_end(False)
