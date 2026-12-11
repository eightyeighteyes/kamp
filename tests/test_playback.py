"""Tests for kamp_core.playback (PlaybackQueue and MpvPlaybackEngine)."""

from __future__ import annotations

import io
import subprocess
import json
import logging
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

from kamp_core.library import Track
from kamp_core import playback as playback_module
from kamp_core.playback import (
    MpvPlaybackEngine,
    PlaybackQueue,
    PlaybackState,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _track(n: int) -> Track:
    return Track(
        file_path=Path(f"/music/{n:02d}.mp3"),
        title=f"Track {n}",
        artist="Artist",
        album_artist="Artist",
        album="Album",
        release_date="2024",
        track_number=n,
        disc_number=1,
        ext="mp3",
        embedded_art=False,
        mb_release_id="",
        mb_recording_id="",
        id=n + 1,  # distinct track id (queue persists by id, KAMP-536)
    )


def _track_for(n: int, artist: str, album: str) -> Track:
    return Track(
        file_path=Path(f"/music/{artist}/{album}/{n:02d}.mp3"),
        title=f"Track {n}",
        artist=artist,
        album_artist=artist,
        album=album,
        release_date="2024",
        track_number=n,
        disc_number=1,
        ext="mp3",
        embedded_art=False,
        mb_release_id="",
        mb_recording_id="",
    )


def _remote_track(sale_id: str = "123456", track_num: int = 1) -> Track:
    """Remote Bandcamp track — file_path is a bandcamp:// URI."""
    return Track(
        file_path=Path(f"bandcamp://{sale_id}/{track_num}"),
        title=f"Remote Track {track_num}",
        artist="Remote Artist",
        album_artist="Remote Artist",
        album="Remote Album",
        release_date="2025",
        track_number=track_num,
        disc_number=1,
        ext="mp3",
        embedded_art=False,
        mb_release_id="",
        mb_recording_id="",
        source="bandcamp",
        stream_url="https://cdn.bcbits.com/stream/track.mp3",
        stream_url_expires_at=9999999999.0,
        id=900 + track_num,  # distinct track id (queue persists by id, KAMP-536)
    )


# ---------------------------------------------------------------------------
# PlaybackQueue
# ---------------------------------------------------------------------------


class TestPlaybackQueue:
    def test_empty_queue_has_no_current(self) -> None:
        assert PlaybackQueue().current() is None

    def test_load_sets_current_to_first_track(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        assert q.current() == tracks[0]

    def test_load_with_start_index(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks, start_index=2)
        assert q.current() == tracks[2]

    def test_next_advances(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        assert q.next() == tracks[1]
        assert q.current() == tracks[1]

    def test_next_at_end_returns_none(self) -> None:
        q = PlaybackQueue()
        q.load([_track(1)])
        assert q.next() is None
        assert q.current() is None

    def test_next_at_end_wraps_when_repeat(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        q.set_repeat_mode("queue")
        q.next()
        q.next()
        assert q.next() == tracks[0]

    # ------------------------------------------------------------------
    # peek_next
    # ------------------------------------------------------------------

    def test_peek_next_returns_next_track_without_advancing(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        assert q.peek_next() == tracks[1]
        assert q.current() == tracks[0]  # position unchanged

    def test_peek_next_at_last_track_returns_none(self) -> None:
        q = PlaybackQueue()
        q.load([_track(1)])
        assert q.peek_next() is None

    def test_peek_next_at_last_track_wraps_when_repeat(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        q.set_repeat_mode("queue")
        q.next()
        q.next()  # now at last track
        assert q.peek_next() == tracks[0]

    def test_peek_next_on_empty_queue_returns_none(self) -> None:
        assert PlaybackQueue().peek_next() is None

    def test_prev_goes_back(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        q.next()
        assert q.prev() == tracks[0]

    def test_prev_at_start_returns_none(self) -> None:
        q = PlaybackQueue()
        q.load([_track(1)])
        assert q.prev() is None

    def test_prev_at_start_wraps_when_repeat(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        q.set_repeat_mode("queue")
        assert q.prev() == tracks[2]

    # ------------------------------------------------------------------
    # peek_prev (KAMP-793): the prev() answer, without moving
    # ------------------------------------------------------------------

    @pytest.mark.parametrize(
        "mode, start, expected",
        [
            ("off", 1, 0),
            ("off", 0, None),
            ("queue", 0, 4),
            ("album", 0, 2),  # first of AlbumA wraps to last of AlbumA
            ("album", 3, 4),  # first of AlbumB wraps to last of AlbumB
            ("single", 1, 0),  # the queue navigates; the endpoint restarts
        ],
    )
    def test_peek_prev_matches_prev_without_moving(
        self, mode: str, start: int, expected: int | None
    ) -> None:
        tracks = [_track_for(i, "ArtistA", "AlbumA") for i in range(3)] + [
            _track_for(i, "ArtistB", "AlbumB") for i in range(2)
        ]
        q = PlaybackQueue()
        q.load(tracks)
        q.skip_to(start)
        q.set_repeat_mode(mode)  # type: ignore[arg-type]
        want = None if expected is None else tracks[expected]
        assert q.peek_prev() == want
        assert q.current() == tracks[start]  # peek did not move
        assert q.prev() == want  # and agrees with the real step

    def test_peek_prev_on_empty_queue_returns_none(self) -> None:
        assert PlaybackQueue().peek_prev() is None

    # ------------------------------------------------------------------
    # single mode
    # ------------------------------------------------------------------

    def test_single_mode_next_loops_current_track(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        q.set_repeat_mode("single")
        assert q.next() == tracks[0]
        assert q.next() == tracks[0]

    def test_single_mode_peek_next_returns_current(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        q.set_repeat_mode("single")
        assert q.peek_next() == tracks[0]
        assert q.current() == tracks[0]  # position unchanged

    def test_single_mode_prev_navigates_backward(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        q.next()  # advance to tracks[1]
        q.set_repeat_mode("single")
        assert q.prev() == tracks[0]

    def test_single_mode_prev_at_start_returns_none(self) -> None:
        q = PlaybackQueue()
        q.load([_track(i) for i in range(3)])
        q.set_repeat_mode("single")
        assert q.prev() is None

    # ------------------------------------------------------------------
    # album mode
    # ------------------------------------------------------------------

    def test_album_mode_next_wraps_within_album_at_end(self) -> None:
        """After last track of album A, next() wraps to first track of album A."""
        tracks = [_track_for(i, "ArtistA", "AlbumA") for i in range(3)] + [
            _track_for(i, "ArtistB", "AlbumB") for i in range(2)
        ]
        q = PlaybackQueue()
        q.load(tracks)
        q.set_repeat_mode("album")
        q.next()
        q.next()  # now at tracks[2], last of AlbumA
        assert q.next() == tracks[0]  # wraps to first of AlbumA

    def test_album_mode_next_does_not_cross_to_next_album(self) -> None:
        tracks = [_track_for(i, "ArtistA", "AlbumA") for i in range(2)] + [
            _track_for(i, "ArtistB", "AlbumB") for i in range(2)
        ]
        q = PlaybackQueue()
        q.load(tracks)
        q.set_repeat_mode("album")
        q.next()  # at tracks[1], last of AlbumA
        assert q.next() == tracks[0]  # wraps within AlbumA, not to AlbumB

    def test_album_mode_prev_wraps_to_end_of_album(self) -> None:
        tracks = [_track_for(i, "ArtistA", "AlbumA") for i in range(3)] + [
            _track_for(i, "ArtistB", "AlbumB") for i in range(2)
        ]
        q = PlaybackQueue()
        q.load(tracks)
        q.set_repeat_mode("album")
        assert q.prev() == tracks[2]  # at start of AlbumA, wraps to last of AlbumA

    def test_album_mode_solo_album_wraps_on_next(self) -> None:
        tracks = [_track_for(i, "Artist", "Album") for i in range(3)]
        q = PlaybackQueue()
        q.load(tracks)
        q.set_repeat_mode("album")
        q.next()
        q.next()  # at last track
        assert q.next() == tracks[0]

    def test_album_mode_second_album_wraps_within_itself(self) -> None:
        tracks = [_track_for(i, "ArtistA", "AlbumA") for i in range(2)] + [
            _track_for(i, "ArtistB", "AlbumB") for i in range(3)
        ]
        q = PlaybackQueue()
        q.load(tracks)
        q.skip_to(2)  # jump to first track of AlbumB
        q.set_repeat_mode("album")
        q.next()
        q.next()  # at last track of AlbumB
        assert q.next() == tracks[2]  # wraps to first of AlbumB, not AlbumA

    def test_album_mode_peek_next_wraps_without_advancing(self) -> None:
        tracks = [_track_for(i, "Artist", "Album") for i in range(2)]
        q = PlaybackQueue()
        q.load(tracks)
        q.next()  # at last track
        q.set_repeat_mode("album")
        assert q.peek_next() == tracks[0]
        assert q.current() == tracks[1]  # position unchanged

    def test_skip_to_valid_position(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(5)]
        q.load(tracks)
        assert q.skip_to(3) == tracks[3]
        assert q.current() == tracks[3]

    def test_skip_to_out_of_bounds_returns_none(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        assert q.skip_to(5) is None
        assert q.current() == tracks[0]  # _pos unchanged

    def test_skip_to_negative_returns_none(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        assert q.skip_to(-1) is None

    def test_skip_to_empty_queue_returns_none(self) -> None:
        q = PlaybackQueue()
        assert q.skip_to(0) is None

    def test_clear_keeps_current_track(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(5)]
        q.load(tracks, start_index=2)
        q.clear()
        ordered, pos = q.queue_tracks()
        assert pos == 0
        assert len(ordered) == 1
        assert ordered[0] == tracks[2]

    def test_clear_with_no_playing_track_empties_queue(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        q.next()
        q.next()
        q.next()  # exhausts queue: finished, nothing current (KAMP-794)
        q.clear()
        assert q.current() is None
        ordered, pos = q.queue_tracks()
        assert ordered == []
        assert pos == -1

    def test_clear_empty_queue_is_noop(self) -> None:
        q = PlaybackQueue()
        q.clear()
        assert q.current() is None

    def test_clear_remaining_drops_tracks_after_given_position(self) -> None:
        # T0 T1 T2* T3 T4 T5 T6 — playing T2, right-click T4 → T5 T6 removed
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(7)]
        q.load(tracks, start_index=2)
        q.clear_remaining(from_position=4)
        ordered, pos = q.queue_tracks()
        assert len(ordered) == 5  # T0–T4 remain
        assert ordered[pos] == tracks[2]  # current track unchanged
        assert q.next() == tracks[3]
        assert q.next() == tracks[4]
        assert q.next() is None  # T5/T6 gone

    def test_clear_remaining_from_current_position(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(5)]
        q.load(tracks, start_index=1)
        q.clear_remaining(from_position=1)
        ordered, pos = q.queue_tracks()
        assert len(ordered) == 2  # tracks[0] and tracks[1]
        assert ordered[pos] == tracks[1]
        assert q.next() is None

    def test_clear_remaining_at_last_track_is_noop(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks, start_index=2)
        q.clear_remaining(from_position=2)
        ordered, pos = q.queue_tracks()
        assert len(ordered) == 3
        assert pos == 2

    def test_clear_remaining_empty_queue_is_noop(self) -> None:
        q = PlaybackQueue()
        q.clear_remaining(from_position=0)
        assert q.current() is None

    def test_update_favorite_patches_matching_tracks(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        q.update_favorite(tracks[1].id, True)
        assert q._tracks[0].favorite is False
        assert q._tracks[1].favorite is True
        assert q._tracks[2].favorite is False

    def test_update_favorite_no_match_is_noop(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(2)]
        q.load(tracks)
        q.update_favorite(999999, True)  # unknown id — should not raise
        assert all(not t.favorite for t in q._tracks)

    def test_update_track_path_patches_matching_track(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        old_path = tracks[1].file_path
        new_path = Path("/new/path/track.mp3")
        q.update_track_path(old_path, new_path, "New Title")
        assert q._tracks[0].file_path == tracks[0].file_path
        assert q._tracks[1].file_path == new_path
        assert q._tracks[1].title == "New Title"
        assert q._tracks[2].file_path == tracks[2].file_path

    def test_update_track_path_no_match_is_noop(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(2)]
        q.load(tracks)
        original_paths = [t.file_path for t in q._tracks]
        q.update_track_path(Path("/nonexistent.mp3"), Path("/other.mp3"), "X")
        assert [t.file_path for t in q._tracks] == original_paths

    def test_shuffle_randomises_order(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(20)]
        q.load(tracks)
        q.set_shuffle(True)
        # Advance through the full queue and confirm all tracks appear exactly once
        current = q.current()
        assert current is not None
        seen = {current.title}
        for _ in range(19):
            nxt = q.next()
            assert nxt is not None
            seen.add(nxt.title)
        assert len(seen) == 20

    def test_shuffle_off_restores_original_order(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(5)]
        q.load(tracks)
        q.set_shuffle(True)
        q.set_shuffle(False)
        # After turning shuffle off, next() should follow original order from current
        current = q.current()
        assert current is not None
        original_idx = tracks.index(current)
        if original_idx < len(tracks) - 1:
            assert q.next() == tracks[original_idx + 1]

    def test_load_empty_list_clears_queue(self) -> None:
        q = PlaybackQueue()
        q.load([_track(1)])
        q.load([])
        assert q.current() is None

    def test_load_with_shuffle_active_places_track_first(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(5)]
        q.load(tracks)
        q.set_shuffle(True)
        # Load a new set while shuffle is already on; current should be tracks[0]
        q.load(tracks, start_index=0)
        assert q.current() == tracks[0]

    def test_next_returns_none_on_empty_queue(self) -> None:
        assert PlaybackQueue().next() is None

    def test_prev_returns_none_on_empty_queue(self) -> None:
        assert PlaybackQueue().prev() is None

    def test_set_shuffle_noop_when_same_value(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        before = q.current()
        q.set_shuffle(False)  # already False — should be a no-op
        assert q.current() == before

    def test_set_shuffle_noop_when_no_tracks(self) -> None:
        q = PlaybackQueue()
        q.set_shuffle(True)  # no tracks loaded — should not raise
        assert q.current() is None

    def test_queue_tracks_empty(self) -> None:
        tracks, pos = PlaybackQueue().queue_tracks()
        assert tracks == []
        assert pos == -1

    def test_queue_tracks_returns_tracks_in_playback_order(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(3)]
        q.load(ts)
        tracks, pos = q.queue_tracks()
        assert tracks == ts
        assert pos == 0

    def test_queue_tracks_reflects_position_after_next(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(3)]
        q.load(ts)
        q.next()
        tracks, pos = q.queue_tracks()
        assert tracks == ts
        assert pos == 1

    def test_queue_tracks_returns_shuffled_order(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(10)]
        q.load(ts)
        q.set_shuffle(True)
        tracks, pos = q.queue_tracks()
        assert set(t.file_path for t in tracks) == {t.file_path for t in ts}
        assert pos == 0

    def test_queue_tracks_after_empty_load(self) -> None:
        q = PlaybackQueue()
        q.load([_track(1)])
        q.load([])
        tracks, pos = q.queue_tracks()
        assert tracks == []
        assert pos == -1

    def test_get_state_returns_original_ids_and_order(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        ids, order, pos, shuffle, repeat = q.get_state()
        assert ids == [t.id for t in tracks]
        assert order == [0, 1, 2]
        assert pos == 0
        assert shuffle is False
        assert repeat == "off"

    def test_get_state_with_shuffle_returns_original_ids(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(5)]
        q.load(tracks)
        q.set_shuffle(True)
        ids, order, pos, shuffle, repeat = q.get_state()
        # ids must be in ORIGINAL load order, not shuffled
        assert ids == [t.id for t in tracks]
        # order[0] must be the original index of the currently playing track (0)
        assert order[0] == 0
        assert set(order) == {0, 1, 2, 3, 4}
        assert shuffle is True
        assert pos == 0

    def test_get_state_empty_queue(self) -> None:
        q = PlaybackQueue()
        ids, order, pos, shuffle, repeat = q.get_state()
        assert ids == []
        assert order == []
        assert pos == -1

    def test_get_state_remote_track_returns_id(self) -> None:
        """Remote tracks persist by track id like any other (KAMP-536)."""
        q = PlaybackQueue()
        remote = _remote_track(sale_id="999", track_num=3)
        q.load([remote])
        ids, _, _, _, _ = q.get_state()
        assert ids == [remote.id]

    def test_update_favorite_matches_by_id_not_uri(self) -> None:
        """KAMP-538/532: a queued track is favorited by its canonical id, so the
        match holds even when the queued track's delivery uri differs from the
        favorited row's preferred source (e.g. a stream queued before its album was
        downloaded, whose preferred source has since flipped to the local file).

        Regression: matching by uri (`_canonical_track_uri(id)` vs the queued
        `bandcamp://` uri) missed this, so the 4 Hz player-state poll reverted the
        UI's optimistic favorite to False — self-healing only on a queue reload.
        """
        q = PlaybackQueue()
        # Queued as the stream (bandcamp:// uri); the favorite arrives by id only.
        streamed = _remote_track()  # id=901, file_path=bandcamp://123456/1
        q.load([streamed])
        q.update_favorite(streamed.id, True)
        assert q._tracks[0].favorite is True

    def test_restore_sets_all_fields(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.restore(tracks, order=[2, 0, 1], pos=0, shuffle=True, repeat="queue")
        assert q.current() == tracks[2]
        _ids, order, pos, shuffle, repeat = q.get_state()
        assert pos == 0
        assert shuffle is True
        assert repeat == "queue"

    def test_restore_empty_list(self) -> None:
        q = PlaybackQueue()
        q.restore([], order=[], pos=0, shuffle=False, repeat="off")
        assert q.current() is None
        ids, order, pos, shuffle, repeat = q.get_state()
        assert ids == []
        assert order == []
        assert pos == -1

    def test_restore_then_next(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.restore(tracks, order=[0, 1, 2], pos=0, shuffle=False, repeat="off")
        nxt = q.next()
        assert nxt == tracks[1]

    def test_original_order_preserved_after_restore_and_unshuffle(self) -> None:
        # Regression: get_state/restore round-trip must preserve original order so
        # toggling shuffle off returns to the real original queue, not the shuffled one.
        tracks = [_track(i) for i in range(7)]
        q = PlaybackQueue()
        q.load(tracks)
        q.set_shuffle(True)
        # Advance a couple positions so current track is not the first original track.
        q.next()
        q.next()
        before_toggle = q.current()

        # Simulate save/restore (what happens across a quit/restart): the queue
        # persists track ids, and the daemon resolves each id back to a Track.
        ids, order, pos, shuffle, repeat = q.get_state()
        q2 = PlaybackQueue()
        resolved = [next(t for t in tracks if t.id == i) for i in ids]
        q2.restore(resolved, order=order, pos=pos, shuffle=shuffle, repeat=repeat)

        assert q2.current() == before_toggle

    def test_restore_with_unreachable_stub_preserves_queue_length(self) -> None:
        """Stub tracks (reachable=False) survive restore and appear in the queue."""
        stub = Track(
            file_path=Path("bandcamp://777/1"),
            title="777/1",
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
        local = _track(2)
        q = PlaybackQueue()
        q.restore([stub, local], order=[0, 1], pos=0, shuffle=False, repeat="off")

        tracks, pos = q.queue_tracks()
        assert len(tracks) == 2
        assert tracks[0].reachable is False
        assert tracks[1].reachable is True

    def test_next_advances_past_unreachable_stubs(self) -> None:
        """Simulates the _on_track_end skip loop: advancing past reachable=False tracks."""
        stub = Track(
            file_path=Path("bandcamp://777/1"),
            title="777/1",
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
        local = _track(2)
        q = PlaybackQueue()
        q.restore([stub, local], order=[0, 1], pos=0, shuffle=False, repeat="off")

        # Simulate the _on_track_end loop: skip unreachable tracks.
        track = q.next()
        while track is not None and not track.reachable:
            track = q.next()

        assert track is local

    # ------------------------------------------------------------------
    # add_to_queue
    # ------------------------------------------------------------------

    def test_add_to_queue_appends_track(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(2)]
        q.load(ts)
        extra = _track(99)
        q.add_to_queue(extra)
        tracks, pos = q.queue_tracks()
        assert tracks[-1] == extra
        assert len(tracks) == 3
        assert pos == 0  # current position unchanged

    def test_add_to_queue_on_empty_queue_sets_pos_to_zero(self) -> None:
        q = PlaybackQueue()
        extra = _track(1)
        q.add_to_queue(extra)
        tracks, pos = q.queue_tracks()
        assert tracks == [extra]
        assert pos == 0

    # ------------------------------------------------------------------
    # play_next
    # ------------------------------------------------------------------

    def test_play_next_inserts_after_current(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(3)]
        q.load(ts)  # pos=0
        extra = _track(99)
        q.play_next(extra)
        tracks, pos = q.queue_tracks()
        assert tracks[1] == extra
        assert pos == 0  # still on first track

    def test_play_next_on_empty_queue_sets_pos_to_zero(self) -> None:
        q = PlaybackQueue()
        extra = _track(1)
        q.play_next(extra)
        tracks, pos = q.queue_tracks()
        assert tracks == [extra]
        assert pos == 0

    def test_play_next_removes_existing_occurrence_to_avoid_ghost(self) -> None:
        # Reproduces the bug: album loaded, play_next on a track already in queue
        # should not leave the original occurrence ("ghost") behind.
        q = PlaybackQueue()
        ts = [_track(i) for i in range(4)]
        q.load(ts)  # _order=[0,1,2,3], pos=0
        q.play_next(ts[3])
        tracks, _ = q.queue_tracks()
        paths = [t.file_path for t in tracks]
        assert paths.count(ts[3].file_path) == 1, "track should appear exactly once"

    def test_play_next_sequential_calls_produce_correct_order(self) -> None:
        # play_next(last) then play_next(second-to-last): expected order is
        # [current, second-to-last, last] with no ghost duplicates.
        q = PlaybackQueue()
        ts = [_track(i) for i in range(4)]
        q.load(ts)  # pos=0, playing ts[0]
        q.play_next(ts[3])
        q.play_next(ts[2])
        tracks, pos = q.queue_tracks()
        assert pos == 0
        assert tracks[1].file_path == ts[2].file_path
        assert tracks[2].file_path == ts[3].file_path
        assert len(tracks) == 4  # no ghost — same count as loaded

    def test_play_next_from_middle_inserts_at_correct_position(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(4)]
        q.load(ts)
        q.next()  # pos=1
        extra = _track(99)
        q.play_next(extra)
        tracks, _ = q.queue_tracks()
        assert tracks[2] == extra

    # ------------------------------------------------------------------
    # move
    # ------------------------------------------------------------------

    def test_move_shifts_order(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(4)]
        q.load(ts)
        q.move(3, 1)  # move last to position 1
        tracks, _ = q.queue_tracks()
        assert tracks[1] == ts[3]

    def test_move_noop_when_same_index(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(3)]
        q.load(ts)
        q.move(1, 1)
        tracks, pos = q.queue_tracks()
        assert tracks == ts
        assert pos == 0

    def test_move_adjusts_pos_when_current_moves_forward(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(4)]
        q.load(ts)
        q.next()  # pos=1
        q.move(1, 3)  # move current track to end
        _, pos = q.queue_tracks()
        assert pos == 3

    def test_move_adjusts_pos_when_item_moves_over_current(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(4)]
        q.load(ts)
        q.next()
        q.next()  # pos=2
        q.move(0, 2)  # move item before current to current's position
        _, pos = q.queue_tracks()
        assert pos == 1  # current shifted back by one

    def test_move_raises_on_out_of_range_index(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(3)]
        q.load(ts)
        with pytest.raises(IndexError):
            q.move(0, 10)

    # ------------------------------------------------------------------
    # reorder
    # ------------------------------------------------------------------

    def test_reorder_applies_permutation(self) -> None:
        # Ticket example: [a,b,c,d,e,f,g], selection [2,4,6] dropped at 0 → [c,e,g,a,b,d,f]
        q = PlaybackQueue()
        ts = [_track(i) for i in range(7)]
        q.load(ts)
        q.reorder([2, 4, 6, 0, 1, 3, 5])
        tracks, _ = q.queue_tracks()
        assert tracks == [ts[2], ts[4], ts[6], ts[0], ts[1], ts[3], ts[5]]

    def test_reorder_adjusts_pos_to_follow_current(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(4)]
        q.load(ts)
        q.next()  # pos=1, current=ts[1]
        q.reorder([3, 2, 1, 0])  # reverse
        _, pos = q.queue_tracks()
        assert pos == 2  # ts[1] is now at display index 2

    def test_reorder_noop_with_identity_permutation(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(3)]
        q.load(ts)
        q.next()
        q.reorder([0, 1, 2])
        tracks, pos = q.queue_tracks()
        assert tracks == ts
        assert pos == 1

    def test_reorder_raises_on_invalid_permutation(self) -> None:
        q = PlaybackQueue()
        q.load([_track(i) for i in range(3)])
        with pytest.raises(ValueError):
            q.reorder([0, 1, 5])  # index 5 out of range

    def test_reorder_raises_on_duplicate_indices(self) -> None:
        q = PlaybackQueue()
        q.load([_track(i) for i in range(3)])
        with pytest.raises(ValueError):
            q.reorder([0, 0, 2])  # duplicate

    # ------------------------------------------------------------------
    # insert_at
    # ------------------------------------------------------------------

    def test_insert_at_places_track_at_given_position(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(3)]
        q.load(ts)
        extra = _track(99)
        q.insert_at(extra, 1)
        tracks, pos = q.queue_tracks()
        assert tracks[1] == extra
        assert len(tracks) == 4
        assert pos == 0  # current position unchanged

    def test_insert_at_before_current_shifts_pos(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(3)]
        q.load(ts)
        q.next()  # pos=1
        extra = _track(99)
        q.insert_at(extra, 0)  # insert before current
        _, pos = q.queue_tracks()
        assert pos == 2  # current shifted forward by one

    def test_insert_at_clamps_large_index(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(3)]
        q.load(ts)
        extra = _track(99)
        q.insert_at(extra, 100)  # beyond end — should append
        tracks, _ = q.queue_tracks()
        assert tracks[-1] == extra

    # ------------------------------------------------------------------
    # add_album_to_queue
    # ------------------------------------------------------------------

    def test_add_album_to_queue_appends_tracks_in_order(self) -> None:
        q = PlaybackQueue()
        album = [_track(i) for i in range(3)]
        q.add_album_to_queue(album)
        tracks, pos = q.queue_tracks()
        assert tracks == album
        assert pos == 0

    def test_add_album_to_queue_onto_existing_queue(self) -> None:
        q = PlaybackQueue()
        existing = [_track(i) for i in range(2)]
        album = [_track(10 + i) for i in range(3)]
        q.load(existing)
        q.add_album_to_queue(album)
        tracks, _ = q.queue_tracks()
        assert tracks[2:] == album

    # ------------------------------------------------------------------
    # play_album_next
    # ------------------------------------------------------------------

    def test_play_album_next_inserts_after_current_in_order(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(3)]
        q.load(ts)  # pos=0
        album = [_track(10 + i) for i in range(3)]
        q.play_album_next(album)
        tracks, pos = q.queue_tracks()
        assert pos == 0
        assert tracks[1:4] == album  # album occupies positions 1-3
        assert len(tracks) == 6

    def test_play_album_next_on_empty_queue(self) -> None:
        q = PlaybackQueue()
        album = [_track(i) for i in range(3)]
        q.play_album_next(album)
        tracks, pos = q.queue_tracks()
        assert tracks == album
        assert pos == 0

    # ------------------------------------------------------------------
    # insert_album_at
    # ------------------------------------------------------------------

    def test_insert_album_at_places_tracks_at_position(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(4)]
        q.load(ts)
        album = [_track(10 + i) for i in range(3)]
        q.insert_album_at(album, 2)
        tracks, _ = q.queue_tracks()
        assert tracks[2:5] == album
        assert len(tracks) == 7

    def test_insert_album_at_adjusts_pos_when_inserted_before_current(self) -> None:
        q = PlaybackQueue()
        ts = [_track(i) for i in range(4)]
        q.load(ts)
        q.next()
        q.next()  # pos=2
        album = [_track(10 + i) for i in range(2)]
        q.insert_album_at(album, 0)  # insert 2 tracks before current
        _, pos = q.queue_tracks()
        assert pos == 4  # shifted forward by 2

    # ------------------------------------------------------------------
    # remove_at
    # ------------------------------------------------------------------

    def test_remove_at_removes_single_unplayed_track(self) -> None:
        # T0 T1 T2* T3 T4 — playing T2, remove T3
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(5)]
        q.load(tracks, start_index=2)
        q.remove_at([3])
        ordered, pos = q.queue_tracks()
        assert len(ordered) == 4
        assert ordered[pos] == tracks[2]
        assert tracks[3] not in ordered
        assert tracks[4] in ordered

    def test_remove_at_removes_multiple_unplayed_tracks(self) -> None:
        # T0 T1 T2* T3 T4 T5 — playing T2, remove T3 and T5
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(6)]
        q.load(tracks, start_index=2)
        q.remove_at([3, 5])
        ordered, pos = q.queue_tracks()
        assert len(ordered) == 4
        assert ordered[pos] == tracks[2]
        assert tracks[3] not in ordered
        assert tracks[4] in ordered
        assert tracks[5] not in ordered

    def test_remove_at_ignores_current_track_index(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(4)]
        q.load(tracks, start_index=1)  # pos=1
        q.remove_at([1])  # attempt to remove current — no-op
        ordered, pos = q.queue_tracks()
        assert len(ordered) == 4
        assert ordered[pos] == tracks[1]

    def test_remove_at_ignores_past_track_indices(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(5)]
        q.load(tracks, start_index=2)  # pos=2; T0 and T1 are past
        q.remove_at([0, 1])
        ordered, _ = q.queue_tracks()
        assert len(ordered) == 5  # nothing removed

    def test_remove_at_mixed_removes_only_future_tracks(self) -> None:
        # Selection spans past, current, and future; only future are removed
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(6)]
        q.load(tracks, start_index=2)  # T0 T1 past, T2 current, T3 T4 T5 future
        q.remove_at([0, 1, 2, 3, 4])  # 0/1/2 ignored; 3 and 4 removed
        ordered, pos = q.queue_tracks()
        assert len(ordered) == 4  # T0 T1 T2 T5 remain
        assert ordered[pos] == tracks[2]
        assert tracks[3] not in ordered
        assert tracks[4] not in ordered
        assert tracks[5] in ordered

    def test_remove_at_out_of_range_index_is_ignored(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks, start_index=0)
        q.remove_at([99, -1])
        ordered, _ = q.queue_tracks()
        assert len(ordered) == 3

    def test_remove_at_empty_list_is_noop(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(3)]
        q.load(tracks)
        q.remove_at([])
        ordered, _ = q.queue_tracks()
        assert len(ordered) == 3

    def test_remove_at_does_not_adjust_pos(self) -> None:
        # Removing tracks after current must not change _pos
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(5)]
        q.load(tracks, start_index=2)
        q.remove_at([3, 4])
        _, pos = q.queue_tracks()
        assert pos == 2  # current track is still at display index 2

    def test_remove_at_all_future_tracks(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(4)]
        q.load(tracks, start_index=1)
        q.remove_at([2, 3])
        ordered, pos = q.queue_tracks()
        assert len(ordered) == 2  # past + current only
        assert ordered[pos] == tracks[1]
        assert q.next() is None

    def test_remove_at_preserves_shuffle_flag(self) -> None:
        q = PlaybackQueue()
        tracks = [_track(i) for i in range(5)]
        q.load(tracks, start_index=0)
        q.set_shuffle(True)
        q.remove_at([len(q.queue_tracks()[0]) - 1])  # remove last in display order
        assert q.shuffle is True


def _finished(n: int = 3) -> tuple[PlaybackQueue, list[Track]]:
    """A queue of *n* tracks that played to the end with repeat off."""
    q = PlaybackQueue()
    tracks = [_track(i) for i in range(n)]
    q.load(tracks)
    while q.next() is not None:
        pass
    return q, tracks


class TestFinishedQueue:
    """KAMP-794: a queue that played to the end keeps every track as history.

    Finished is one past the end (pos == len), distinct from an empty queue
    (pos == -1), so history = order[:pos] is the whole queue.
    """

    def test_finishing_keeps_every_track_as_history(self) -> None:
        q, tracks = _finished()
        ordered, pos = q.queue_tracks()
        assert ordered == tracks
        assert pos == 3
        assert q.current() is None
        assert q.is_finished

    def test_playing_and_empty_queues_are_not_finished(self) -> None:
        q = PlaybackQueue()
        assert not q.is_finished
        q.load([_track(i) for i in range(2)])
        assert not q.is_finished
        q.next()
        assert not q.is_finished

    def test_next_from_finished_stays_finished(self) -> None:
        q, _ = _finished()
        assert q.next() is None
        assert q.queue_tracks()[1] == 3

    def test_next_from_finished_with_repeat_queue_wraps_to_first(self) -> None:
        q, tracks = _finished()
        q.set_repeat_mode("queue")
        assert q.next() == tracks[0]

    def test_next_from_finished_with_repeat_album_does_not_crash(self) -> None:
        q, tracks = _finished()
        q.set_repeat_mode("album")
        assert q.next() == tracks[0]

    @pytest.mark.parametrize("mode", ["off", "queue", "album", "single"])
    def test_peek_next_is_none_when_finished_in_every_repeat_mode(
        self, mode: str
    ) -> None:
        # Anything else makes callers preload track 0 into an idle mpv.
        q, _ = _finished()
        q.set_repeat_mode(mode)  # type: ignore[arg-type]
        assert q.peek_next() is None

    def test_prev_from_finished_plays_last_track(self) -> None:
        q, tracks = _finished()
        assert q.peek_prev() == tracks[2]
        assert q.prev() == tracks[2]
        assert q.current() == tracks[2]

    def test_skip_to_from_finished_plays_that_track(self) -> None:
        q, tracks = _finished()
        assert q.skip_to(1) == tracks[1]
        assert q.queue_tracks()[1] == 1

    def test_clear_when_finished_empties_everything(self) -> None:
        q, _ = _finished()
        q.clear()
        assert q.queue_tracks() == ([], -1)
        assert not q.is_finished

    def test_clear_remaining_when_finished_stays_finished(self) -> None:
        q, tracks = _finished(5)
        q.clear_remaining(1)
        assert q.queue_tracks() == (tracks[:2], 2)
        assert q.current() is None

    @pytest.mark.parametrize("shuffle_first", [False, True])
    def test_shuffle_toggle_when_finished_stays_finished(
        self, shuffle_first: bool
    ) -> None:
        q, tracks = _finished(4)
        if shuffle_first:
            # Off → on → off: off restores natural order, still finished.
            q.set_shuffle(True)
        q.set_shuffle(not q.shuffle)
        ordered, pos = q.queue_tracks()
        assert pos == 4
        assert q.current() is None
        assert {t.id for t in ordered} == {t.id for t in tracks}
        if shuffle_first:
            assert ordered == tracks

    def test_album_shuffle_toggle_when_finished_stays_finished(self) -> None:
        q, _ = _finished(4)
        q.set_shuffle(True, album_mode=True)
        assert q.queue_tracks()[1] == 4
        assert q.current() is None

    def test_reorder_when_finished_stays_finished(self) -> None:
        q, tracks = _finished()
        q.reorder([2, 1, 0])
        assert q.queue_tracks() == ([tracks[2], tracks[1], tracks[0]], 3)

    def test_move_when_finished_stays_finished(self) -> None:
        q, tracks = _finished()
        q.move(0, 2)
        assert q.queue_tracks() == ([tracks[1], tracks[2], tracks[0]], 3)

    def test_remove_at_cannot_remove_history(self) -> None:
        q, tracks = _finished()
        q.remove_at([0, 1, 2])
        assert q.queue_tracks() == (tracks, 3)

    # The add family. Adding to a finished queue makes the NEW track current
    # (the server then plays it). The old code set pos to 0 and replayed the
    # first track of the old queue instead (KAMP-554: one test per sibling).

    def test_add_to_queue_when_finished_makes_new_track_current(self) -> None:
        q, tracks = _finished()
        extra = _track(10)
        q.add_to_queue(extra)
        assert q.current() == extra
        assert q.queue_tracks() == (tracks + [extra], 3)

    def test_add_album_when_finished_makes_its_first_track_current(self) -> None:
        q, tracks = _finished()
        album = [_track(10), _track(11)]
        q.add_album_to_queue(album)
        assert q.current() == album[0]
        assert q.queue_tracks() == (tracks + album, 3)

    def test_play_next_when_finished_makes_new_track_current(self) -> None:
        q, tracks = _finished()
        extra = _track(10)
        q.play_next(extra)
        assert q.current() == extra
        assert q.queue_tracks() == (tracks + [extra], 3)

    def test_play_next_of_a_history_track_when_finished_plays_it(self) -> None:
        # The duplicate in history is removed (the pos -= 1 path) and the
        # re-added copy is still the one that becomes current.
        q, tracks = _finished()
        q.play_next(_track(0))
        assert q.current() == _track(0)
        ordered, pos = q.queue_tracks()
        assert ordered == [tracks[1], tracks[2], _track(0)]
        assert pos == 2

    def test_play_album_next_when_finished_makes_its_first_track_current(
        self,
    ) -> None:
        q, tracks = _finished()
        album = [_track(10), _track(11)]
        q.play_album_next(album)
        assert q.current() == album[0]
        assert q.queue_tracks() == (tracks + album, 3)
        assert q.next() == album[1]

    @pytest.mark.parametrize("idx", [0, 1, 3, 99])
    def test_insert_at_when_finished_makes_inserted_track_current(
        self, idx: int
    ) -> None:
        q, _ = _finished()
        extra = _track(10)
        q.insert_at(extra, idx)
        assert q.current() == extra

    def test_insert_album_at_when_finished_makes_its_first_track_current(
        self,
    ) -> None:
        q, tracks = _finished()
        album = [_track(10), _track(11)]
        q.insert_album_at(album, 3)
        assert q.current() == album[0]
        assert q.queue_tracks() == (tracks + album, 3)

    def test_add_to_empty_queue_still_starts_at_zero(self) -> None:
        q = PlaybackQueue()
        q.add_to_queue(_track(1))
        assert q.queue_tracks() == ([_track(1)], 0)

    # Persistence round-trip.

    def test_finished_state_round_trips_through_get_state_and_restore(
        self,
    ) -> None:
        q, tracks = _finished()
        _ids, order, pos, shuffle, repeat = q.get_state()
        r = PlaybackQueue()
        r.restore(tracks, order, pos, shuffle, repeat)
        assert r.is_finished
        assert r.queue_tracks() == (tracks, 3)

    @pytest.mark.parametrize("bad_pos", [-1, 7])
    def test_restore_clamps_an_out_of_range_position(self, bad_pos: int) -> None:
        tracks = [_track(i) for i in range(3)]
        r = PlaybackQueue()
        r.restore(tracks, [0, 1, 2], bad_pos, False, "off")
        _, pos = r.queue_tracks()
        assert 0 <= pos <= 3
        r.current()  # must not raise


# ---------------------------------------------------------------------------
# IPC transport (Unix socket / Windows named pipe)
# ---------------------------------------------------------------------------


class TestIPCTransport:
    """Cross-platform constructor + server-arg generation.

    The actual open/recv/send paths are real I/O against mpv and are exercised
    by the integration test that boots the daemon; here we only verify the
    factory selects the right class and that each transport produces a
    server_arg in the shape mpv expects on its platform.
    """

    def test_factory_returns_unix_socket_when_platform_is_posix(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("kamp_core.playback.sys.platform", "darwin")
        from kamp_core.playback import _make_ipc_transport, _UnixSocketTransport

        transport = _make_ipc_transport()
        try:
            assert isinstance(transport, _UnixSocketTransport)
        finally:
            transport.close()

    def test_factory_returns_named_pipe_when_platform_is_windows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("kamp_core.playback.sys.platform", "win32")
        from kamp_core.playback import (
            _make_ipc_transport,
            _WindowsNamedPipeTransport,
        )

        transport = _make_ipc_transport()
        try:
            assert isinstance(transport, _WindowsNamedPipeTransport)
        finally:
            transport.close()

    def test_unix_socket_server_arg_is_filesystem_path(self) -> None:
        from kamp_core.playback import _UnixSocketTransport

        transport = _UnixSocketTransport()
        try:
            arg = transport.server_arg
            assert arg.endswith("mpv.sock")
            assert "kamp-mpv-" in arg
            # Filesystem path: parent dir must already exist (tempfile.mkdtemp).
            assert Path(arg).parent.is_dir()
        finally:
            transport.close()

    def test_windows_named_pipe_server_arg_uses_pipe_namespace(self) -> None:
        from kamp_core.playback import _WindowsNamedPipeTransport

        transport = _WindowsNamedPipeTransport()
        try:
            arg = transport.server_arg
            # mpv on Windows binds --input-ipc-server=NAME to a Win32 named
            # pipe; using the fully-qualified \\.\pipe\NAME path keeps client
            # and server unambiguously aligned.
            assert arg.startswith(r"\\.\pipe\kamp-mpv-")
        finally:
            transport.close()

    def test_two_transports_use_distinct_server_args(self) -> None:
        """Each engine instance must get its own IPC endpoint so multiple
        daemons (e.g. dev + tests) can run side-by-side without fighting over
        a single socket/pipe name."""
        from kamp_core.playback import (
            _UnixSocketTransport,
            _WindowsNamedPipeTransport,
        )

        a = _UnixSocketTransport()
        b = _UnixSocketTransport()
        try:
            assert a.server_arg != b.server_arg
        finally:
            a.close()
            b.close()

        c = _WindowsNamedPipeTransport()
        d = _WindowsNamedPipeTransport()
        try:
            assert c.server_arg != d.server_arg
        finally:
            c.close()
            d.close()


# ---------------------------------------------------------------------------
# Shuffle artist-diversity algorithm
# ---------------------------------------------------------------------------


class TestShuffleArtistDiversity:
    """Tests for the artist-diversity constraint in _shuffled_order."""

    def test_no_consecutive_same_artist_when_avoidable(self) -> None:
        # 3 tracks by artist A, 3 by artist B — never need consecutive same artist
        tracks = [_track_for(i, "A", "AlbumA") for i in range(3)] + [
            _track_for(i, "B", "AlbumB") for i in range(3)
        ]
        q = PlaybackQueue()
        q.load(tracks)
        for _ in range(50):
            q.set_shuffle(False)
            q.set_shuffle(True)
            ordered, pos = q.queue_tracks()
            for prev, nxt in zip(ordered, ordered[1:]):
                assert (
                    prev.artist != nxt.artist
                ), f"consecutive same artist after shuffle: {[t.artist for t in ordered]}"

    def test_fallback_to_different_album_when_all_same_artist(self) -> None:
        # 1 artist, 2 albums with equal track counts (5 each). With equal
        # counts the greedy diff-album fallback can always alternate — the
        # last-resort branch never fires and all consecutive pairs must have
        # different albums.
        tracks = [_track_for(i, "X", "AlbumA") for i in range(5)] + [
            _track_for(i, "X", "AlbumB") for i in range(5)
        ]
        q = PlaybackQueue()
        q.load(tracks)
        for _ in range(50):
            q.set_shuffle(False)
            q.set_shuffle(True)
            ordered, _ = q.queue_tracks()
            # All consecutive pairs share the same artist (single artist queue);
            # every pair must therefore come from different albums.
            for prev, nxt in zip(ordered, ordered[1:]):
                assert (
                    prev.album != nxt.album
                ), f"same artist+album consecutive: {[(t.artist, t.album) for t in ordered]}"

    def test_last_resort_same_artist_and_album_no_crash(self) -> None:
        # All same artist + same album — must complete without error
        tracks = [_track_for(i, "Z", "AlbumZ") for i in range(5)]
        q = PlaybackQueue()
        q.load(tracks)
        q.set_shuffle(True)
        ordered, _ = q.queue_tracks()
        assert len(ordered) == 5
        assert {t.file_path for t in ordered} == {t.file_path for t in tracks}

    def test_anchor_neg_one_with_tracks_no_crash(self) -> None:
        # Queue exhausted (finished, KAMP-794) then shuffle toggled — must not crash
        tracks = [_track_for(i, "A", "Album") for i in range(3)]
        q = PlaybackQueue()
        q.load(tracks)
        # Exhaust the queue
        while q.next() is not None:
            pass
        assert q.current() is None
        q.set_shuffle(True)  # should not raise
        # No anchor track; all tracks remain
        ordered, _ = q.queue_tracks()
        assert len(ordered) == 3

    def test_all_tracks_visited_exactly_once_after_diversity_shuffle(self) -> None:
        tracks = (
            [_track_for(i, "A", "AlbumA") for i in range(5)]
            + [_track_for(i, "B", "AlbumB") for i in range(5)]
            + [_track_for(i, "C", "AlbumC") for i in range(5)]
            + [_track_for(i, "D", "AlbumD") for i in range(5)]
        )
        q = PlaybackQueue()
        q.load(tracks)
        q.set_shuffle(True)
        seen = set()
        current = q.current()
        assert current is not None
        seen.add(current.file_path)
        for _ in range(19):
            nxt = q.next()
            assert nxt is not None
            seen.add(nxt.file_path)
        assert len(seen) == 20

    def test_anchor_track_stays_current_after_shuffle_when_advanced(self) -> None:
        tracks = [_track_for(i, "A", "AlbumA") for i in range(5)] + [
            _track_for(i, "B", "AlbumB") for i in range(5)
        ]
        q = PlaybackQueue()
        q.load(tracks)
        # Advance to position 4
        for _ in range(4):
            q.next()
        before = q.current()
        q.set_shuffle(True)
        assert q.current() == before

    def test_shuffle_and_repeat_properties(self) -> None:
        q = PlaybackQueue()
        assert q.shuffle is False
        assert q.repeat == "off"
        q.set_shuffle(True)
        assert q.shuffle is True
        q.set_repeat_mode("queue")
        assert q.repeat == "queue"
        q.set_shuffle(False)
        assert q.shuffle is False


# ---------------------------------------------------------------------------
# Album shuffle
# ---------------------------------------------------------------------------


class TestAlbumShuffleOrder:
    """Tests for _album_shuffled_order via set_shuffle(album_mode=True)."""

    def _load_multi_album(self) -> tuple[PlaybackQueue, list]:
        """3-track Album A, 2-track Album B, 1-track Album C — 3 artists."""
        tracks = (
            [_track_for(i, "ArtistA", "AlbumA") for i in range(3)]
            + [_track_for(i, "ArtistB", "AlbumB") for i in range(2)]
            + [_track_for(i, "ArtistC", "AlbumC") for i in range(1)]
        )
        q = PlaybackQueue()
        q.load(tracks)
        return q, tracks

    def test_album_runs_kept_intact(self) -> None:
        # All tracks of each album must appear consecutively in the shuffled order.
        q, tracks = self._load_multi_album()
        for _ in range(30):
            q.set_shuffle(False)
            q.set_shuffle(True, album_mode=True)
            ordered, _ = q.queue_tracks()
            seen_albums: list[str] = []
            for t in ordered:
                if not seen_albums or seen_albums[-1] != t.album:
                    seen_albums.append(t.album)
            # No album should appear more than once in the album sequence
            assert len(seen_albums) == len(
                set(seen_albums)
            ), f"album run broken: {[t.album for t in ordered]}"

    def test_all_tracks_appear_exactly_once(self) -> None:
        q, tracks = self._load_multi_album()
        q.set_shuffle(True, album_mode=True)
        ordered, _ = q.queue_tracks()
        assert sorted(t.title for t in ordered) == sorted(t.title for t in tracks)

    def test_current_track_is_first(self) -> None:
        q, tracks = self._load_multi_album()
        first = q.current()
        q.set_shuffle(True, album_mode=True)
        assert q.current() == first

    def test_artist_diversity_at_album_level(self) -> None:
        # 2 albums by ArtistA, 2 albums by ArtistB — never need consecutive same artist.
        tracks = (
            [_track_for(i, "ArtistA", "AlbumA1") for i in range(2)]
            + [_track_for(i, "ArtistB", "AlbumB1") for i in range(2)]
            + [_track_for(i, "ArtistA", "AlbumA2") for i in range(2)]
            + [_track_for(i, "ArtistB", "AlbumB2") for i in range(2)]
        )
        q = PlaybackQueue()
        q.load(tracks)
        for _ in range(50):
            q.set_shuffle(False)
            q.set_shuffle(True, album_mode=True)
            ordered, _ = q.queue_tracks()
            # Extract album sequence (deduplicated consecutive)
            album_seq = []
            for t in ordered:
                if not album_seq or album_seq[-1] != (t.album_artist, t.album):
                    album_seq.append((t.album_artist, t.album))
            for (a1, _), (a2, _) in zip(album_seq, album_seq[1:]):
                assert (
                    a1 != a2
                ), f"consecutive same artist albums after shuffle: {album_seq}"

    def test_single_album_queue(self) -> None:
        # One album only — should not raise; all tracks in original order after anchor.
        tracks = [_track_for(i, "ArtistA", "AlbumA") for i in range(4)]
        q = PlaybackQueue()
        q.load(tracks)
        q.set_shuffle(True, album_mode=True)
        ordered, _ = q.queue_tracks()
        assert len(ordered) == 4
        assert ordered[0] == tracks[0]  # anchor first
        # Rest of album follows anchor in original order
        assert ordered[1:] == [tracks[1], tracks[2], tracks[3]]

    def test_mid_album_anchor(self) -> None:
        # Straddled album is exempt: tracks[0] stays in history, anchor and
        # rest of its album stay in place, other albums shuffle after.
        tracks = [_track_for(i, "ArtistA", "AlbumA") for i in range(3)] + [
            _track_for(i, "ArtistB", "AlbumB") for i in range(2)
        ]
        q = PlaybackQueue()
        q.load(tracks)
        q.next()  # advance to AlbumA track 1, _pos = 1
        assert q.current() == tracks[1]
        q.set_shuffle(True, album_mode=True)
        ordered, pos = q.queue_tracks()
        # _pos is preserved
        assert pos == 1
        assert q.current() == tracks[1]
        # Pre-anchor history stays at position 0
        assert ordered[0] == tracks[0]
        # Anchor and rest of its album stay at positions 1-2
        assert ordered[1] == tracks[1]
        assert ordered[2] == tracks[2]
        # AlbumB shuffled in after
        assert len(ordered) == 5
        assert {t.album for t in ordered[3:]} == {"AlbumB"}

    def test_straddled_album_exempt_pos_preserved(self) -> None:
        # Scenario from KAMP-499: A-1..A-4 in history, A-5 now playing (pos=4),
        # A-6..A-10 in next up. Albums B and C are complete in next up.
        # After album shuffle, Now Playing stays at queue position 5 (index 4).
        tracks = (
            [_track_for(i, "ArtistA", "AlbumA") for i in range(10)]
            + [_track_for(i, "ArtistB", "AlbumB") for i in range(3)]
            + [_track_for(i, "ArtistC", "AlbumC") for i in range(3)]
        )
        q = PlaybackQueue()
        q.load(tracks)
        for _ in range(4):
            q.next()  # advance to tracks[4] (A-5), _pos = 4
        assert q.current() == tracks[4]
        q.set_shuffle(True, album_mode=True)
        ordered, pos = q.queue_tracks()
        # _pos preserved — Now Playing is still at index 4
        assert pos == 4
        assert q.current() == tracks[4]
        # History (A-1..A-4) unchanged at positions 0-3
        assert ordered[:4] == tracks[:4]
        # Straddled album continues: A-5..A-10 at positions 4-9
        assert ordered[4:10] == tracks[4:10]
        # Albums B and C shuffled in after
        assert len(ordered) == 16
        assert {t.album for t in ordered[10:]} == {"AlbumB", "AlbumC"}

    def test_album_mode_false_unchanged(self) -> None:
        # album_mode=False (default) must behave exactly as before: tracks shuffled individually.
        tracks = [_track_for(i, "ArtistA", "AlbumA") for i in range(10)]
        q = PlaybackQueue()
        q.load(tracks)
        for _ in range(20):
            q.set_shuffle(False)
            q.set_shuffle(True, album_mode=False)
            ordered, _ = q.queue_tracks()
            assert len(ordered) == 10

    def test_no_tracks_album_mode_no_raise(self) -> None:
        q = PlaybackQueue()
        q.set_shuffle(True, album_mode=True)
        assert q.current() is None


# ---------------------------------------------------------------------------
# MpvPlaybackEngine
# ---------------------------------------------------------------------------


def _make_engine() -> tuple[MpvPlaybackEngine, MagicMock]:
    """Return an MpvPlaybackEngine with a patched _send_command."""
    with patch("kamp_core.playback.MpvPlaybackEngine._start_mpv"):
        engine = MpvPlaybackEngine()
    send = MagicMock(return_value=None)
    engine._send_command = send  # type: ignore[method-assign]
    return engine, send


class TestMpvPlaybackEngine:
    def test_play_sends_loadfile_command(self) -> None:
        engine, send = _make_engine()
        engine.play(Path("/music/01.mp3"))
        # str(Path) yields OS-native separators — assert in that form so the
        # test is platform-neutral (Windows uses backslashes).
        send.assert_any_call("loadfile", str(Path("/music/01.mp3")), "replace")

    def test_play_always_unpauses(self) -> None:
        """play() must unpause mpv so a paused engine resumes on the new track."""
        engine, send = _make_engine()
        engine.play(Path("/music/01.mp3"))
        send.assert_any_call("set_property", "pause", False)

    def test_pause_sends_script_message(self) -> None:
        engine, send = _make_engine()
        engine.pause()
        send.assert_called_once_with("script-message", "kamp-pause")

    def test_resume_sends_script_message(self) -> None:
        engine, send = _make_engine()
        engine.resume()
        send.assert_called_once_with("script-message", "kamp-resume")

    def test_fade_lua_drives_afade_filter_not_volume(self) -> None:
        # The fade must be a per-sample afade gain stage driven by af-command, NOT a
        # volume-property ramp. Ramping the volume property steps the gain per audio
        # frame (zipper noise) and stranded the volume at silence on rapid pause/resume.
        # This guards against regressing to that approach.
        lua = playback_module._FADE_SCRIPT.read_text()
        assert "af-command" in lua
        # The af-command must address the filter by its BARE label and route to the
        # inner ffmpeg instance name; "@kampfade"/"all" silently fail (verified against
        # mpv 0.41 / ffmpeg 8.1) and were the cause of the "timer, not a fade" bug.
        assert 'LABEL = "kampfade"' in lua
        assert 'TARGET = "afade"' in lua
        assert "audio-pts" in lua
        # afade is re-armed by rewriting start_time, never by setting the volume property.
        assert "start_time" in lua
        assert 'set_property_number("volume"' not in lua
        assert 'set_property("volume"' not in lua

    def test_seek_sends_seek_command(self) -> None:
        engine, send = _make_engine()
        engine.seek(42.5)
        send.assert_called_once_with("seek", 42.5, "absolute")

    def test_seek_into_guard_window_removes_lookahead(self) -> None:
        """Seeking into the gapless danger window must remove the lookahead first
        to prevent an immediate mpv gapless transition that freezes time-pos."""
        engine, send = _make_engine()
        engine.state.duration = 240.0
        engine.preload_next(_track(2))
        send.reset_mock()
        engine.seek(235.0)  # within last 10 s
        send.assert_any_call("playlist-remove", 1)
        assert engine._lookahead_path is None

    def test_seek_into_guard_window_sends_playlist_remove_before_seek(self) -> None:
        """playlist-remove must arrive at mpv before the seek so the lookahead is
        gone before mpv repositions, preventing a premature gapless EOF."""
        engine, send = _make_engine()
        engine.state.duration = 240.0
        engine.preload_next(_track(2))
        send.reset_mock()
        calls: list[tuple[object, ...]] = []
        send.side_effect = lambda *a: calls.append(a)
        engine.seek(235.0)  # within last 10 s
        remove_idx = next(i for i, c in enumerate(calls) if c[0] == "playlist-remove")
        seek_idx = next(i for i, c in enumerate(calls) if c[0] == "seek")
        assert remove_idx < seek_idx

    def test_seek_outside_guard_window_preserves_lookahead(self) -> None:
        """Seeking to an early/middle position must NOT remove the lookahead.
        The danger window is only the last _GAPLESS_GUARD_SECS seconds; removing
        the lookahead unconditionally breaks gapless at the track's natural EOF."""
        engine, send = _make_engine()
        engine.state.duration = 240.0
        engine.preload_next(_track(2))
        send.reset_mock()
        engine.seek(60.0)  # well outside the danger window
        send.assert_called_once_with("seek", 60.0, "absolute")
        assert engine._lookahead_path is not None

    def test_seek_at_exact_guard_boundary_preserves_lookahead(self) -> None:
        """The guard uses strict '>' (matching preload_next), so a seek to exactly
        duration - _GAPLESS_GUARD_SECS is outside the danger window and must
        preserve the lookahead."""
        engine, send = _make_engine()
        engine.state.duration = 240.0
        engine.preload_next(_track(2))
        send.reset_mock()
        engine.seek(230.0)  # exactly duration - _GAPLESS_GUARD_SECS, not inside
        send.assert_called_once_with("seek", 230.0, "absolute")
        assert engine._lookahead_path is not None

    def test_seek_without_lookahead_sends_only_seek_command(self) -> None:
        """No playlist-remove should be sent when there is no active lookahead."""
        engine, send = _make_engine()
        engine.seek(42.5)
        send.assert_called_once_with("seek", 42.5, "absolute")

    def test_seek_with_unknown_duration_preserves_lookahead(self) -> None:
        """When duration is 0 (not yet received from mpv), the guard cannot
        evaluate — leave the lookahead in place and just send the seek."""
        engine, send = _make_engine()
        engine.state.duration = 0.0
        engine.preload_next(_track(2))
        send.reset_mock()
        engine.seek(235.0)
        send.assert_called_once_with("seek", 235.0, "absolute")
        assert engine._lookahead_path is not None

    def test_seek_records_the_target_position_immediately(self) -> None:
        """state.position must report the seek target without waiting for mpv.

        It is only ever written by the IPC reader thread on a time-pos event, so
        for a full round trip after a seek it reports where playback USED to be.
        Every consumer that samples in that window gets the old number — the
        Crate deck's bar keeps it permanently, because the preview publishes on
        transitions only and nothing follows to correct it (KAMP-686).
        """
        engine, _ = _make_engine()
        engine.state.position = 5.0
        engine.state.duration = 240.0
        engine.seek(42.5)
        assert engine.state.position == 42.5

    def test_seek_stamps_position_updated_at(self) -> None:
        """The timestamp is not optional. _state_snapshot extrapolates
        position + (now - position_updated_at) once the gap exceeds 0.3s, so
        recording the position against a stale stamp would report a value
        INFLATED past the target — worse than the staleness being fixed."""
        engine, _ = _make_engine()
        engine.state.position_updated_at = time.time() - 30.0
        engine.seek(42.5)
        assert time.time() - engine.state.position_updated_at < 1.0

    def test_seek_floors_the_recorded_position_at_zero(self) -> None:
        """mpv clamps a negative seek to the start; the record must agree."""
        engine, _ = _make_engine()
        engine.state.duration = 240.0
        engine.seek(-5.0)
        assert engine.state.position == 0.0

    def test_seek_clamps_the_recorded_position_to_duration(self) -> None:
        """Past the end, mpv's own clamp is authoritative and the record follows.

        Not cosmetic: __main__ persists state.position every few seconds and the
        restore path feeds it back as a pending seek, so an unclamped value
        outlives the session and restores to an instant EOF.
        """
        engine, send = _make_engine()
        engine.state.duration = 240.0
        engine.seek(1e9)
        assert engine.state.position == 240.0
        # The value SENT stays raw — mpv does the real clamping, and second-
        # guessing it here would mean trusting our own duration over its.
        send.assert_called_once_with("seek", 1e9, "absolute")

    def test_seek_with_unknown_duration_records_the_raw_target(self) -> None:
        """duration is 0.0 during load, and clamping to it would report 0."""
        engine, _ = _make_engine()
        engine.state.duration = 0.0
        engine.seek(42.5)
        assert engine.state.position == 42.5

    def test_seek_into_guard_window_records_position_with_the_removal(self) -> None:
        """The recorded position and the lookahead removal must land under one
        lock acquisition.

        preload_next gates on position > duration - _GAPLESS_GUARD_SECS. A
        concurrent call landing between the removal and the record would read
        the PRE-seek position, judge the seek safe, and re-arm the lookahead
        into the danger window the removal exists to clear.
        """
        engine, send = _make_engine()
        engine.state.duration = 240.0
        engine.preload_next(_track(2))
        send.reset_mock()
        engine.seek(235.0)
        assert engine._lookahead_path is None
        assert engine.state.position == 235.0

    def test_set_volume_sends_set_property(self) -> None:
        engine, send = _make_engine()
        engine.volume = 75
        send.assert_called_once_with("set_property", "volume", 75)

    def test_mute_fades_out_and_drops_slider_to_zero(self) -> None:
        # KAMP-559: muting fades via the kampmute afade (script-message) and drops the
        # slider to 0, remembering the level to restore. The `volume` property (logical
        # level) is left untouched so unmute can fade back in to it.
        engine, send = _make_engine()
        engine.volume = 70
        send.reset_mock()
        engine.muted = True
        assert engine.muted is True
        assert engine.state.volume == 0
        assert engine.state.pre_mute_volume == 70
        send.assert_called_once_with("script-message", "kamp-mute")

    def test_unmute_fades_in_and_restores_slider(self) -> None:
        engine, send = _make_engine()
        engine.volume = 70
        engine.muted = True
        send.reset_mock()
        engine.muted = False
        assert engine.muted is False
        assert engine.state.volume == 70
        send.assert_called_once_with("script-message", "kamp-unmute")

    def test_mute_toggle_is_idempotent(self) -> None:
        # Re-asserting the same mute state does nothing (endpoint sends absolute state).
        engine, send = _make_engine()
        engine.volume = 70
        engine.muted = True
        send.reset_mock()
        engine.muted = True
        send.assert_not_called()
        assert engine.state.volume == 0

    def test_mute_when_volume_zero_keeps_slider_zero(self) -> None:
        # KAMP-559: muting/unmuting at volume 0 leaves the slider at 0.
        engine, _ = _make_engine()
        engine.volume = 0
        engine.muted = True
        assert engine.state.volume == 0
        engine.muted = False
        assert engine.state.volume == 0

    def test_dragging_volume_while_muted_unmutes_and_fades_in(self) -> None:
        engine, send = _make_engine()
        engine.muted = True  # default volume 100 -> muted, slider 0, pre_mute 100
        send.reset_mock()
        engine.volume = 50
        assert engine.muted is False
        assert engine.state.volume == 50
        send.assert_any_call("set_property", "volume", 50)
        send.assert_any_call("script-message", "kamp-unmute")

    def test_mute_never_writes_volume_property(self) -> None:
        # KAMP-559: mute must fade via the afade, never a volume-property jump
        # (zipper noise, KAMP-508) — and never mpv's `mute` property (resume gate).
        engine, send = _make_engine()
        engine.volume = 70
        send.reset_mock()
        engine.muted = True
        engine.muted = False
        for call in send.call_args_list:
            assert call.args[:2] != ("set_property", "volume")
            assert call.args[:2] != ("set_property", "mute")

    def test_stop_sends_script_message(self) -> None:
        engine, send = _make_engine()
        engine.stop()
        send.assert_called_once_with("script-message", "kamp-stop")

    def test_load_paused_loads_and_pauses(self) -> None:
        engine, send = _make_engine()
        engine.load_paused(Path("/music/track.mp3"))
        send.assert_any_call("loadfile", str(Path("/music/track.mp3")), "replace")
        send.assert_any_call("set_property", "pause", True)

    def test_load_paused_pause_set_before_loadfile(self) -> None:
        # pause is sent before loadfile so mpv inherits the paused state on load.
        # pause=yes in the loadfile options arg defers network connections for remote
        # URLs (leaving duration=0 and the play button dead); pre-setting the property
        # allows mpv to buffer normally while still starting paused.
        engine, send = _make_engine()
        engine.load_paused("https://cdn.bandcamp.com/stream/track.mp3")
        calls = [c[0] for c in send.call_args_list]
        pause_indices = [
            i for i, c in enumerate(calls) if c == ("set_property", "pause", True)
        ]
        loadfile_idx = next(i for i, c in enumerate(calls) if c[0] == "loadfile")
        assert pause_indices[0] < loadfile_idx

    def test_load_paused_sets_pending_seek_when_position_nonzero(self) -> None:
        engine, _ = _make_engine()
        engine.load_paused(Path("/music/track.mp3"), 42.5)
        assert engine._pending_seek == 42.5

    def test_load_paused_no_pending_seek_when_position_is_zero(self) -> None:
        engine, _ = _make_engine()
        engine.load_paused(Path("/music/track.mp3"), 0.0)
        assert engine._pending_seek is None

    def test_load_paused_does_not_overwrite_on_file_loaded(self) -> None:
        engine, _ = _make_engine()
        callback = MagicMock()
        engine.on_file_loaded = callback
        engine.load_paused(Path("/music/track.mp3"), 42.5)
        # The external callback must be untouched — this was the regression.
        assert engine.on_file_loaded is callback

    def test_pending_seek_fires_and_clears_on_file_loaded_event(self) -> None:
        engine, send = _make_engine()
        engine.load_paused(Path("/music/track.mp3"), 42.5)
        assert engine._pending_seek == 42.5
        engine._handle_event({"event": "file-loaded"})
        send.assert_any_call("seek", 42.5, "absolute")
        assert engine._pending_seek is None  # one-shot: cleared after firing

    def test_pending_seek_records_its_position_and_leaves_the_lookahead_free(
        self,
    ) -> None:
        """Session restore lands on its saved position immediately, and a seek
        near the end of the track does not block the lookahead.

        The reset above it writes position 0.0 AND duration 0.0, and it is the
        duration that disarms preload_next's guard — position no longer holds
        still long enough to matter. Pinning both here so a future reorder of
        those two lines cannot silently break restored-session gapless.
        """
        engine, send = _make_engine()
        engine.load_paused(Path("/music/track.mp3"), 235.0)
        engine._handle_event({"event": "file-loaded"})
        assert engine.state.position == 235.0
        send.reset_mock()
        engine.preload_next(_track(2))
        assert engine._lookahead_path is not None

    def test_current_position_reports_a_pending_restore_seek(self) -> None:
        """A restored session reads 0.0 until file-loaded, which for a stream
        can take seconds; Previous must still see where it will resume."""
        engine, _ = _make_engine()
        engine.load_paused(Path("/music/track.mp3"), 180.0)
        assert engine.state.position == 0.0
        assert engine.current_position() == 180.0

    def test_current_position_is_state_position_without_a_pending_seek(
        self,
    ) -> None:
        engine, _ = _make_engine()
        engine.state.position = 12.5
        assert engine.current_position() == 12.5

    def test_restart_seeks_to_zero(self) -> None:
        engine, send = _make_engine()
        engine.state.position = 30.0
        engine.restart()
        send.assert_any_call("seek", 0.0, "absolute")
        assert engine.current_position() == 0.0

    def test_restart_during_a_pending_restore_drops_the_restore_seek(
        self,
    ) -> None:
        """A seek(0) sent before file-loaded is dropped by mpv, and the pending
        restore seek would then land on its old offset. The file loads at 0
        anyway, so the restart is simply cancelling that pending seek."""
        engine, send = _make_engine()
        engine.load_paused(Path("/music/track.mp3"), 180.0)
        engine.restart()
        assert engine.current_position() == 0.0
        engine._handle_event({"event": "file-loaded"})
        assert not any(c.args and c.args[0] == "seek" for c in send.call_args_list)
        assert engine.state.position == 0.0

    def test_pending_seek_fires_before_on_file_loaded_callback(self) -> None:
        """Seek must happen before the user callback so position is set first."""
        engine, send = _make_engine()
        order: list[str] = []
        send.side_effect = lambda *a: order.append(str(a))
        callback = MagicMock(side_effect=lambda: order.append("callback"))
        engine.on_file_loaded = callback
        engine.load_paused(Path("/music/track.mp3"), 42.5)
        engine._handle_event({"event": "file-loaded"})
        seek_idx = next(i for i, s in enumerate(order) if "seek" in s)
        cb_idx = order.index("callback")
        assert seek_idx < cb_idx

    def test_file_loaded_event_triggers_on_file_loaded_callback(self) -> None:
        engine, _ = _make_engine()
        callback = MagicMock()
        engine.on_file_loaded = callback
        engine._handle_event({"event": "file-loaded"})
        callback.assert_called_once()

    def test_on_track_end_callback_is_called(self) -> None:
        engine, _ = _make_engine()
        callback = MagicMock()
        engine.on_track_end = callback

        # Simulate mpv sending an end-file event
        engine._handle_event({"event": "end-file", "reason": "eof"})

        callback.assert_called_once()

    def test_on_track_end_not_called_for_stop_reason(self) -> None:
        """User-initiated stops should not trigger the end-of-track callback."""
        engine, _ = _make_engine()
        callback = MagicMock()
        engine.on_track_end = callback

        engine._handle_event({"event": "end-file", "reason": "stop"})

        callback.assert_not_called()

    def test_end_file_error_advances_queue(self) -> None:
        """reason=error (e.g. expired CDN URL) must advance the queue."""
        engine, _ = _make_engine()
        callback = MagicMock()
        engine.on_track_end = callback

        engine._handle_event({"event": "end-file", "reason": "error"})

        callback.assert_called_once_with(False)

    @pytest.mark.parametrize("reason", ["eof", "error", "network", "redirect"])
    def test_last_end_reason_is_set_before_on_track_end_fires(
        self, reason: str
    ) -> None:
        """The daemon's scrobble and play-count gates read the reason inside the
        callback (KAMP-732), so it must already be the current file's."""
        engine, _ = _make_engine()
        seen: list[str] = []
        engine.on_track_end = lambda _had: seen.append(engine.last_end_reason)

        engine._handle_event({"event": "end-file", "reason": reason})

        assert seen == [reason]

    def test_end_file_error_logs_file_error_and_uri(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """file_error and current URI are included in the warning log."""
        engine, _ = _make_engine()
        engine._current_uri = "https://t4.bcbits.com/stream/abc.mp3?ts=9999"
        engine.on_track_end = MagicMock()

        with caplog.at_level(logging.WARNING, logger="kamp_core.playback"):
            engine._handle_event(
                {
                    "event": "end-file",
                    "reason": "error",
                    "file_error": "Failed to open stream",
                }
            )

        combined = " ".join(r.getMessage() for r in caplog.records)
        assert "Failed to open stream" in combined
        assert "https://t4.bcbits.com/stream/abc.mp3" in combined

    def test_end_file_network_advances_queue(self) -> None:
        """reason=network (dropped connection) must advance the queue."""
        engine, _ = _make_engine()
        callback = MagicMock()
        engine.on_track_end = callback

        engine._handle_event({"event": "end-file", "reason": "network"})

        callback.assert_called_once_with(False)

    def test_end_file_redirect_advances_queue(self) -> None:
        """reason=redirect must advance the queue."""
        engine, _ = _make_engine()
        callback = MagicMock()
        engine.on_track_end = callback

        engine._handle_event({"event": "end-file", "reason": "redirect"})

        callback.assert_called_once_with(False)

    def test_end_file_stop_does_not_advance_queue(self) -> None:
        """reason=stop is intentional (loadfile replace / stop command) — no advance."""
        engine, _ = _make_engine()
        callback = MagicMock()
        engine.on_track_end = callback

        engine._handle_event({"event": "end-file", "reason": "stop"})

        callback.assert_not_called()

    def test_position_updated_from_property_change_event(self) -> None:
        engine, _ = _make_engine()
        engine._handle_event(
            {"event": "property-change", "name": "time-pos", "data": 12.3}
        )
        assert engine.state.position == pytest.approx(12.3)

    def test_duration_updated_from_property_change_event(self) -> None:
        engine, _ = _make_engine()
        engine._handle_event(
            {"event": "property-change", "name": "duration", "data": 240.0}
        )
        assert engine.state.duration == pytest.approx(240.0)

    def test_pause_state_updated_from_property_change_event(self) -> None:
        engine, _ = _make_engine()
        engine._handle_event(
            {"event": "property-change", "name": "pause", "data": True}
        )
        assert engine.state.playing is False

    def test_paused_for_cache_is_tracked(self) -> None:
        """KAMP-718: a demuxer underrun sets `paused-for-cache`, NOT `pause`.

        Without observing it, the daemon believes playback is still running and
        _state_snapshot extrapolates the progress bar from wall clock while audio
        is frozen — the bar races to the end of a stalled track.
        """
        engine, _ = _make_engine()
        assert engine.state.paused_for_cache is False

        engine._handle_event(
            {"event": "property-change", "name": "paused-for-cache", "data": True}
        )
        assert engine.state.paused_for_cache is True

        engine._handle_event(
            {"event": "property-change", "name": "paused-for-cache", "data": False}
        )
        assert engine.state.paused_for_cache is False

    def test_paused_for_cache_does_not_change_playing(self) -> None:
        # It is a stall, not a user pause: the transport should still read as
        # playing so resume/pause semantics and the UI's play button are unchanged.
        engine, _ = _make_engine()
        engine._handle_event(
            {"event": "property-change", "name": "pause", "data": False}
        )
        engine._handle_event(
            {"event": "property-change", "name": "paused-for-cache", "data": True}
        )

        assert engine.state.playing is True
        assert engine.state.paused_for_cache is True

    def test_paused_for_cache_ignores_non_bool_payloads(self) -> None:
        engine, _ = _make_engine()
        engine._handle_event(
            {"event": "property-change", "name": "paused-for-cache", "data": None}
        )
        assert engine.state.paused_for_cache is False

    def test_demuxer_cache_bytes_is_tracked(self) -> None:
        """Recorded so the cache's share of mpv's RSS can be measured rather than
        assumed — the ticket's premise is that the demuxer allowance drives it."""
        engine, _ = _make_engine()
        assert engine.state.demuxer_cache_bytes == 0

        engine._handle_event(
            {
                "event": "property-change",
                "name": "demuxer-cache-state",
                "data": {"total-bytes": 12_345_678, "fw-bytes": 1_000},
            }
        )
        assert engine.state.demuxer_cache_bytes == 12_345_678

    def test_demuxer_cache_state_survives_a_missing_total(self) -> None:
        # mpv omits fields from this dict depending on the stream; a missing
        # total-bytes must not raise on the reader thread.
        engine, _ = _make_engine()
        engine._handle_event(
            {
                "event": "property-change",
                "name": "demuxer-cache-state",
                "data": {"fw-bytes": 10},
            }
        )
        assert engine.state.demuxer_cache_bytes == 0

    def test_demuxer_cache_state_survives_a_non_dict_payload(self) -> None:
        engine, _ = _make_engine()
        engine._handle_event(
            {"event": "property-change", "name": "demuxer-cache-state", "data": None}
        )
        assert engine.state.demuxer_cache_bytes == 0

    def test_on_play_state_changed_fires_when_pause_flips(self) -> None:
        engine, _ = _make_engine()
        callback = MagicMock()
        engine.on_play_state_changed = callback
        # Start paused (default), then unpause.
        engine._handle_event(
            {"event": "property-change", "name": "pause", "data": False}
        )
        callback.assert_called_once()

    def test_on_play_state_changed_not_fired_when_pause_unchanged(self) -> None:
        """Callback must not fire when the pause state does not actually change."""
        engine, _ = _make_engine()
        callback = MagicMock()
        engine.on_play_state_changed = callback
        # Initial state is playing=False (paused). Sending pause=True is a no-op.
        engine._handle_event(
            {"event": "property-change", "name": "pause", "data": True}
        )
        callback.assert_not_called()

    def test_on_play_state_changed_fires_on_each_flip(self) -> None:
        engine, _ = _make_engine()
        callback = MagicMock()
        engine.on_play_state_changed = callback
        engine._handle_event(
            {"event": "property-change", "name": "pause", "data": False}
        )  # paused→playing
        engine._handle_event(
            {"event": "property-change", "name": "pause", "data": True}
        )  # playing→paused
        assert callback.call_count == 2

    def test_initial_state(self) -> None:
        engine, _ = _make_engine()
        assert engine.state == PlaybackState(
            playing=False, position=0.0, duration=0.0, volume=100
        )

    def test_pid_exposes_the_mpv_process_id(self) -> None:
        # Read by the KAMP-716 diagnostics sampler so mpv's RSS can be
        # attributed separately from the daemon's.
        with patch("kamp_core.playback.MpvPlaybackEngine._start_mpv"):
            engine = MpvPlaybackEngine()
        mock_proc = MagicMock()
        mock_proc.pid = 4242
        engine._proc = mock_proc

        assert engine.pid == 4242

    def test_pid_is_none_before_mpv_spawns(self) -> None:
        with patch("kamp_core.playback.MpvPlaybackEngine._start_mpv"):
            engine = MpvPlaybackEngine()
        engine._proc = None

        assert engine.pid is None

    def test_shutdown_terminates_process(self) -> None:
        with patch("kamp_core.playback.MpvPlaybackEngine._start_mpv"):
            engine = MpvPlaybackEngine()
        mock_proc = MagicMock()
        engine._proc = mock_proc

        engine.shutdown()

        mock_proc.terminate.assert_called_once()

    def test_shutdown_closes_ipc_transport(self) -> None:
        with patch("kamp_core.playback.MpvPlaybackEngine._start_mpv"):
            engine = MpvPlaybackEngine()
        mock_ipc = MagicMock()
        engine._ipc = mock_ipc
        engine.shutdown()
        mock_ipc.close.assert_called_once()

    def test_shutdown_ignores_ipc_close_error(self) -> None:
        with patch("kamp_core.playback.MpvPlaybackEngine._start_mpv"):
            engine = MpvPlaybackEngine()
        mock_ipc = MagicMock()
        mock_ipc.close.side_effect = OSError("already closed")
        engine._ipc = mock_ipc
        engine.shutdown()  # should not raise

    def test_shutdown_handles_none_proc(self) -> None:
        with patch("kamp_core.playback.MpvPlaybackEngine._start_mpv"):
            engine = MpvPlaybackEngine()
        engine._proc = None
        engine.shutdown()  # should not raise

    # ------------------------------------------------------------------
    # KAMP-283: Windows Job Object — bind mpv lifetime to the daemon so
    # the kernel kills mpv when the daemon process exits (clean shutdown,
    # crash, or End-Task). All four tests stub _start_mpv's collaborators
    # so the real subprocess.Popen / kernel32 calls never run under test.
    # ------------------------------------------------------------------

    def test_start_mpv_creates_job_and_assigns_mpv_on_windows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("kamp_core.playback.sys.platform", "win32")

        fake_proc = MagicMock()
        fake_proc._handle = 0xCAFE
        fake_job = MagicMock()
        fake_job_class = MagicMock(return_value=fake_job)

        with (
            patch(
                "kamp_core.playback.subprocess.Popen", return_value=fake_proc
            ) as mock_popen,
            patch("kamp_core.playback._WindowsJobObject", fake_job_class),
            patch(
                "kamp_core.playback._make_ipc_transport",
                return_value=MagicMock(),
            ),
            patch("kamp_core.playback.threading.Thread"),
        ):
            engine = MpvPlaybackEngine()

        fake_job_class.assert_called_once_with()
        fake_job.assign.assert_called_once_with(0xCAFE)
        assert engine._job is fake_job
        # CREATE_NO_WINDOW (0x08000000) suppresses the console window mpv
        # would otherwise pop. We do NOT pass CREATE_BREAKAWAY_FROM_JOB
        # because Electron's outer Job typically forbids it; nested Jobs
        # work on Win8+ and give us the cleanup we need.
        _, popen_kwargs = mock_popen.call_args
        assert popen_kwargs["creationflags"] & 0x08000000
        assert not (popen_kwargs["creationflags"] & 0x01000000)

    def test_start_mpv_skips_job_on_posix(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("kamp_core.playback.sys.platform", "darwin")
        fake_job_class = MagicMock()

        with (
            patch("kamp_core.playback.subprocess.Popen") as mock_popen,
            patch("kamp_core.playback._WindowsJobObject", fake_job_class),
            patch(
                "kamp_core.playback._make_ipc_transport",
                return_value=MagicMock(),
            ),
            patch("kamp_core.playback.threading.Thread"),
        ):
            engine = MpvPlaybackEngine()

        fake_job_class.assert_not_called()
        assert engine._job is None
        _, popen_kwargs = mock_popen.call_args
        assert popen_kwargs.get("creationflags", 0) == 0

    def test_start_mpv_continues_when_job_creation_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr("kamp_core.playback.sys.platform", "win32")
        fake_job_class = MagicMock(side_effect=OSError("simulated failure"))

        with (
            patch("kamp_core.playback.subprocess.Popen") as mock_popen,
            patch("kamp_core.playback._WindowsJobObject", fake_job_class),
            patch(
                "kamp_core.playback._make_ipc_transport",
                return_value=MagicMock(),
            ),
            patch("kamp_core.playback.threading.Thread"),
            caplog.at_level(logging.WARNING, logger="kamp_core.playback"),
        ):
            engine = MpvPlaybackEngine()

        assert engine._job is None
        mock_popen.assert_called_once()
        assert any(
            "Job Object" in rec.message for rec in caplog.records
        ), "expected a warning about Job Object failure"

    def test_shutdown_closes_job_object(self) -> None:
        with patch("kamp_core.playback.MpvPlaybackEngine._start_mpv"):
            engine = MpvPlaybackEngine()
        mock_job = MagicMock()
        engine._job = mock_job

        engine.shutdown()

        mock_job.close.assert_called_once()
        assert engine._job is None

    def test_volume_getter_returns_state_volume(self) -> None:
        engine, _ = _make_engine()
        assert engine.volume == 100

    def test_send_command_sends_json_over_ipc(self) -> None:
        with patch("kamp_core.playback.MpvPlaybackEngine._start_mpv"):
            engine = MpvPlaybackEngine()
        mock_ipc = MagicMock()
        engine._ipc = mock_ipc
        engine._send_command("loadfile", "/music/01.mp3", "replace")
        expected = (
            json.dumps({"command": ["loadfile", "/music/01.mp3", "replace"]}) + "\n"
        )
        mock_ipc.sendall.assert_called_once_with(expected.encode())

    def test_send_command_logs_warning_on_oserror(self) -> None:
        with patch("kamp_core.playback.MpvPlaybackEngine._start_mpv"):
            engine = MpvPlaybackEngine()
        mock_ipc = MagicMock()
        mock_ipc.sendall.side_effect = OSError("broken pipe")
        engine._ipc = mock_ipc
        engine._send_command("stop")  # should not raise

    def test_handle_event_unknown_event_is_ignored(self) -> None:
        engine, _ = _make_engine()
        engine._handle_event({"event": "seek"})
        assert engine.state == PlaybackState()

    # ------------------------------------------------------------------
    # preload_next / has_lookahead
    # ------------------------------------------------------------------

    def test_has_lookahead_false_initially(self) -> None:
        engine, _ = _make_engine()
        assert engine.has_lookahead is False

    def test_has_lookahead_true_after_preload_next(self) -> None:
        engine, _ = _make_engine()
        engine.preload_next(_track(2))
        assert engine.has_lookahead is True

    def test_has_lookahead_false_after_preload_next_none(self) -> None:
        engine, _ = _make_engine()
        engine.preload_next(_track(2))
        engine.preload_next(None)
        assert engine.has_lookahead is False

    def test_preload_next_sends_loadfile_append(self) -> None:
        engine, send = _make_engine()
        engine.preload_next(_track(2))
        send.assert_called_once_with("loadfile", str(_track(2).file_path), "append")

    def test_preload_next_is_noop_for_same_path(self) -> None:
        engine, send = _make_engine()
        engine.preload_next(_track(2))
        send.reset_mock()
        engine.preload_next(_track(2))
        send.assert_not_called()

    def test_preload_next_replaces_stale_lookahead(self) -> None:
        engine, send = _make_engine()
        engine.preload_next(_track(2))
        send.reset_mock()
        engine.preload_next(_track(3))
        assert send.call_args_list == [
            call("playlist-remove", 1),
            call("loadfile", str(_track(3).file_path), "append"),
        ]

    def test_preload_next_with_none_removes_stale_lookahead(self) -> None:
        engine, send = _make_engine()
        engine.preload_next(_track(2))
        send.reset_mock()
        engine.preload_next(None)
        send.assert_called_once_with("playlist-remove", 1)
        assert engine._lookahead_path is None

    def test_preload_next_with_none_is_noop_when_no_lookahead(self) -> None:
        engine, send = _make_engine()
        engine.preload_next(None)
        send.assert_not_called()

    def test_preload_next_clears_lookahead_before_sending_remove(self) -> None:
        """_lookahead_path must be None before playlist-remove is sent."""
        engine, send = _make_engine()
        engine.preload_next(_track(2))
        observed_during_remove: list[bool] = []

        def capture(*_args: object) -> None:
            observed_during_remove.append(engine._lookahead_path is None)

        send.side_effect = capture
        engine.preload_next(_track(3))
        # First send call is playlist-remove — lookahead must already be None then.
        assert observed_during_remove[0] is True

    def test_play_clears_lookahead_path(self) -> None:
        engine, _ = _make_engine()
        engine.preload_next(_track(2))
        engine.play(Path("/music/01.mp3"))
        assert engine._lookahead_path is None

    def test_load_paused_clears_lookahead_path(self) -> None:
        engine, _ = _make_engine()
        engine.preload_next(_track(2))
        engine.load_paused(Path("/music/01.mp3"))
        assert engine._lookahead_path is None

    # ------------------------------------------------------------------
    # position_updated_at — KAMP-392 seek-freeze fix
    # ------------------------------------------------------------------

    def test_time_pos_event_updates_position_updated_at(self) -> None:
        """Every time-pos event must refresh position_updated_at so the
        _state_snapshot() interpolation threshold resets while mpv is emitting
        normally."""
        engine, _ = _make_engine()
        before = engine.state.position_updated_at
        engine._handle_event(
            {"event": "property-change", "name": "time-pos", "data": 42.0}
        )
        assert engine.state.position_updated_at >= before
        assert engine.state.position == pytest.approx(42.0)

    def test_play_resets_position_updated_at(self) -> None:
        """play() must reset position_updated_at so a stale timestamp from the
        previous track's event-stall does not immediately extrapolate the new
        track's position past 0."""
        engine, _ = _make_engine()
        engine.state.position_updated_at = 0.0  # simulate very stale
        engine.play(Path("/music/01.mp3"))
        import time

        assert engine.state.position_updated_at >= time.time() - 1.0

    def test_load_paused_resets_position_updated_at(self) -> None:
        engine, _ = _make_engine()
        engine.state.position_updated_at = 0.0
        engine.load_paused(Path("/music/01.mp3"))
        import time

        assert engine.state.position_updated_at >= time.time() - 1.0

    def test_file_loaded_resets_position_updated_at(self) -> None:
        engine, _ = _make_engine()
        engine.state.position_updated_at = 0.0
        engine._handle_event({"event": "file-loaded"})
        import time

        assert engine.state.position_updated_at >= time.time() - 1.0

    def test_eof_gapless_transition_resets_position_updated_at(self) -> None:
        """When a gapless transition fires (had_lookahead=True), position_updated_at
        must be reset so the new track's bar doesn't immediately jump forward."""
        engine, _ = _make_engine()
        engine.preload_next(_track(2))
        engine.state.position_updated_at = 0.0  # simulate stale
        engine._handle_event({"event": "end-file", "reason": "eof"})
        import time

        assert engine.state.position_updated_at >= time.time() - 1.0

    # ------------------------------------------------------------------
    # preload_next near-end guard
    # ------------------------------------------------------------------

    def test_preload_next_skips_append_within_guard_window(self) -> None:
        """Appending a new lookahead within the last 10 s triggers an immediate
        gapless EOF in mpv, freezing time-pos updates.  The append must be
        skipped so the track plays through to its natural end."""
        engine, send = _make_engine()
        engine.state.duration = 180.0
        engine.state.position = 172.0  # 8 s from end
        engine.preload_next(_track(2))
        send.assert_not_called()
        assert engine._lookahead_path is None

    def test_preload_next_appends_when_outside_guard_window(self) -> None:
        """preload_next must work normally when the current position is well
        before the gapless danger window."""
        engine, send = _make_engine()
        engine.state.duration = 180.0
        engine.state.position = 60.0  # 2 minutes from end
        engine.preload_next(_track(2))
        send.assert_called_once_with("loadfile", str(_track(2).file_path), "append")
        assert engine.has_lookahead is True

    def test_preload_next_removes_stale_lookahead_even_within_guard_window(
        self,
    ) -> None:
        """The old lookahead must still be evicted when near the end so the
        wrong track does not play gaplessly."""
        engine, send = _make_engine()
        engine.preload_next(_track(2))  # prime with track 2 while not near end
        engine.state.duration = 180.0
        engine.state.position = 172.0  # now near end
        send.reset_mock()
        engine.preload_next(_track(3))  # swap to track 3 while near end
        send.assert_called_once_with("playlist-remove", 1)
        assert engine._lookahead_path is None  # new track NOT appended

    def test_preload_next_appends_when_duration_unknown(self) -> None:
        """When duration is 0 (not yet received from mpv), the guard must not
        block the append — we have no basis to judge nearness to end."""
        engine, send = _make_engine()
        engine.state.duration = 0.0
        engine.state.position = 0.0
        engine.preload_next(_track(2))
        send.assert_called_once_with("loadfile", str(_track(2).file_path), "append")

    def test_preload_next_skips_remote_track_ipc(self) -> None:
        """preload_next must not send any IPC command for a remote next-track —
        the bandcamp: URI cannot be opened by mpv.  CDN URL resolution happens
        asynchronously via preload_next_url()."""
        engine, send = _make_engine()
        engine.preload_next(_remote_track())
        send.assert_not_called()
        assert engine._lookahead_path is None

    def test_preload_next_local_to_local_unchanged(self) -> None:
        """Local→local preload is unaffected by the remote-skip guard."""
        engine, send = _make_engine()
        local = _track(2)
        engine.preload_next(local)
        send.assert_called_once_with("loadfile", str(local.file_path), "append")
        assert engine._lookahead_path == local.file_path

    def test_preload_next_remote_to_local_preloads(self) -> None:
        """remote→local transition: local next-track IS still preloaded."""
        engine, send = _make_engine()
        local = _track(3)
        # Current track is remote (simulated via engine state, not enforced here);
        # what matters is that the NEXT track is local.
        engine.preload_next(local)
        send.assert_called_once_with("loadfile", str(local.file_path), "append")

    def test_file_loaded_resets_state_so_lookahead_re_arms_after_gapless(
        self,
    ) -> None:
        """Regression for KAMP-276: after a gapless transition the file-loaded
        event must reset position/duration before calling on_file_loaded so the
        preload_next guard (position > duration - 10s) does not fire on stale
        old-track values and block the lookahead for the second transition."""
        engine, send = _make_engine()

        # Prime: track 2 is preloaded at the start (position≈0, guard passes)
        engine.preload_next(_track(2))

        # Simulate the near-end state that exists when end-file fires
        engine.state.position = 238.0
        engine.state.duration = 240.0

        # Wire on_file_loaded to capture state at callback time and then call
        # preload_next for the third track, mirroring what the queue manager does.
        state_at_callback: list[tuple[float, float]] = []

        def _on_file_loaded() -> None:
            state_at_callback.append((engine.state.position, engine.state.duration))
            engine.preload_next(_track(3))

        engine.on_file_loaded = _on_file_loaded

        send.reset_mock()

        # Gapless transition: mpv fires end-file/eof, clearing _lookahead_path
        engine._handle_event({"event": "end-file", "reason": "eof"})
        assert engine._lookahead_path is None

        # file-loaded for track 2: stale position/duration would satisfy the guard
        # (238 > 240-10) and block the append without the fix.
        engine._handle_event({"event": "file-loaded"})

        # The reset must have happened BEFORE on_file_loaded fired.
        assert state_at_callback == [(0.0, 0.0)]
        assert engine._lookahead_path == Path("/music/03.mp3")

    # ------------------------------------------------------------------
    # end-file gapless cleanup
    # ------------------------------------------------------------------

    def test_end_file_sends_playlist_remove_0_when_lookahead_present(self) -> None:
        engine, send = _make_engine()
        engine.preload_next(_track(2))
        send.reset_mock()
        engine._handle_event({"event": "end-file", "reason": "eof"})
        send.assert_any_call("playlist-remove", 0)

    def test_end_file_does_not_send_playlist_remove_when_no_lookahead(self) -> None:
        engine, send = _make_engine()
        engine._handle_event({"event": "end-file", "reason": "eof"})
        send.assert_not_called()

    def test_end_file_clears_lookahead_path_after_callback(self) -> None:
        engine, _ = _make_engine()
        engine.preload_next(_track(2))
        engine._handle_event({"event": "end-file", "reason": "eof"})
        assert engine._lookahead_path is None

    def test_on_track_end_receives_had_lookahead_true_after_gapless(self) -> None:
        """on_track_end's had_lookahead arg must be True when a lookahead was armed."""
        engine, _ = _make_engine()
        engine.preload_next(_track(2))
        observed: list[bool] = []
        engine.on_track_end = lambda had_lookahead: observed.append(had_lookahead)
        engine._handle_event({"event": "end-file", "reason": "eof"})
        assert observed == [True]

    def test_on_track_end_receives_had_lookahead_false_without_preload(self) -> None:
        """Without a preloaded lookahead, had_lookahead must be False."""
        engine, _ = _make_engine()
        observed: list[bool] = []
        engine.on_track_end = lambda had_lookahead: observed.append(had_lookahead)
        engine._handle_event({"event": "end-file", "reason": "eof"})
        assert observed == [False]

    def test_lookahead_cleared_before_on_track_end_fires(self) -> None:
        """has_lookahead must read False inside on_track_end — the engine
        clears _lookahead_path under the lock before firing the callback so
        a callback that queries the property sees mpv's true current state.
        """
        engine, _ = _make_engine()
        engine.preload_next(_track(2))
        observed: list[bool] = []
        engine.on_track_end = lambda _: observed.append(engine.has_lookahead)
        engine._handle_event({"event": "end-file", "reason": "eof"})
        assert observed == [False]

    # ------------------------------------------------------------------
    # preload_next_url / remote-track gapless lookahead
    # ------------------------------------------------------------------

    def test_preload_next_registers_lookahead_id_for_remote_track(self) -> None:
        """preload_next with a remote next-track eagerly sets _lookahead_id so
        preload_next_url() can validate its result, but does NOT send any IPC
        command (URL resolution happens asynchronously)."""
        engine, send = _make_engine()
        remote = _remote_track()
        engine.preload_next(remote)
        send.assert_not_called()
        assert engine._lookahead_path is None
        assert engine._lookahead_url is None
        assert engine._lookahead_id == remote.id

    def test_preload_next_replaces_url_lookahead_when_switching_to_local(self) -> None:
        """Switching the lookahead from a remote track (URL-based) to a local
        track (path-based) must evict the old URL from mpv's slot-1."""
        engine, send = _make_engine()
        remote = _remote_track()
        local = _track(3)

        # Wire URL-based lookahead for the remote track.
        engine.preload_next(remote)
        engine.preload_next_url("https://cdn.example.com/a.mp3", remote.id)
        send.reset_mock()

        # Queue changes: next track is now local.  Old URL must be removed.
        engine.preload_next(local)
        assert send.call_args_list == [
            call("playlist-remove", 1),
            call("loadfile", str(local.file_path), "append"),
        ]
        assert engine._lookahead_url is None
        assert engine._lookahead_path == local.file_path

    def test_preload_next_clears_url_lookahead_when_queue_exhausted(self) -> None:
        """preload_next(None) must evict a URL-based lookahead when the queue
        runs out of tracks."""
        engine, send = _make_engine()
        remote = _remote_track()
        engine.preload_next(remote)
        engine.preload_next_url("https://cdn.example.com/a.mp3", remote.id)
        send.reset_mock()

        engine.preload_next(None)
        send.assert_called_once_with("playlist-remove", 1)
        assert engine._lookahead_url is None
        assert engine._lookahead_id is None

    # ------------------------------------------------------------------
    # on_remote_lookahead: one resolver hook for every preload_next site
    # (KAMP-790). The queue-edit endpoints call preload_next directly, so
    # the engine, not file-loaded, has to ask for the remote resolve.
    # ------------------------------------------------------------------

    def test_remote_lookahead_hook_fires_for_new_remote_track(self) -> None:
        engine, _ = _make_engine()
        hook = MagicMock()
        engine.on_remote_lookahead = hook
        remote = _remote_track()
        engine.preload_next(remote)
        hook.assert_called_once_with(remote)

    def test_remote_lookahead_hook_not_refired_for_same_track(self) -> None:
        """A queue edit that leaves the next track alone must not re-resolve it."""
        engine, _ = _make_engine()
        hook = MagicMock()
        engine.on_remote_lookahead = hook
        remote = _remote_track()
        engine.preload_next(remote)
        engine.preload_next(remote)
        assert hook.call_count == 1

    def test_remote_lookahead_hook_not_fired_for_local_track(self) -> None:
        engine, _ = _make_engine()
        hook = MagicMock()
        engine.on_remote_lookahead = hook
        engine.preload_next(_track(2))
        hook.assert_not_called()

    def test_remote_lookahead_hook_runs_without_engine_lock(self) -> None:
        """A synchronous hook that arms the slot must not deadlock on _lock."""
        engine, send = _make_engine()
        remote = _remote_track()

        def _resolve(track: Track) -> None:
            assert track.id is not None
            engine.preload_next_url("/music/downloaded.flac", track.id)

        engine.on_remote_lookahead = _resolve
        done = threading.Event()
        threading.Thread(
            target=lambda: (engine.preload_next(remote), done.set()), daemon=True
        ).start()
        assert done.wait(2.0), "preload_next deadlocked calling the hook"
        send.assert_called_once_with("loadfile", "/music/downloaded.flac", "append")
        assert engine.has_lookahead

    def test_retry_refires_hook_when_slot_still_empty(self) -> None:
        """file-loaded retries a failed resolve (e.g. at restore, before the
        proxy relay is up), as the old per-file-loaded spawn did."""
        engine, _ = _make_engine()
        hook = MagicMock()
        engine.on_remote_lookahead = hook
        remote = _remote_track()
        engine.preload_next(remote)  # resolve failed: slot stays empty
        engine.preload_next(remote, retry=True)
        assert hook.call_count == 2

    def test_retry_is_noop_once_slot_is_armed(self) -> None:
        engine, send = _make_engine()
        hook = MagicMock()
        engine.on_remote_lookahead = hook
        remote = _remote_track()
        engine.preload_next(remote)
        engine.preload_next_url("https://cdn.example.com/a.mp3", remote.id)
        send.reset_mock()
        engine.preload_next(remote, retry=True)
        assert hook.call_count == 1
        send.assert_not_called()

    def test_same_track_fresh_local_snapshot_keeps_armed_slot(self) -> None:
        """A fresh (non-remote) snapshot of the track already in slot 1 must not
        remove and re-append it: inside the guard window the re-append is
        skipped, and gapless would be lost."""
        engine, send = _make_engine()
        stale = _remote_track()
        engine.preload_next(stale)
        engine.preload_next_url("/music/downloaded.flac", stale.id)
        send.reset_mock()
        fresh = _track(2)
        fresh.id = stale.id
        engine.preload_next(fresh)
        send.assert_not_called()
        assert engine.has_lookahead

    def test_preload_next_url_sends_loadfile_append(self) -> None:
        """preload_next_url must call loadfile append with the CDN URL."""
        engine, send = _make_engine()
        remote = _remote_track()
        engine.preload_next(remote)
        send.reset_mock()
        engine.preload_next_url("https://cdn.example.com/track.mp3", remote.id)
        send.assert_called_once_with(
            "loadfile", "https://cdn.example.com/track.mp3", "append"
        )

    def test_preload_next_url_sets_lookahead_url(self) -> None:
        engine, _ = _make_engine()
        remote = _remote_track()
        engine.preload_next(remote)
        engine.preload_next_url("https://cdn.example.com/track.mp3", remote.id)
        assert engine._lookahead_url == "https://cdn.example.com/track.mp3"

    def test_has_lookahead_true_after_preload_next_url(self) -> None:
        engine, _ = _make_engine()
        remote = _remote_track()
        engine.preload_next(remote)
        engine.preload_next_url("https://cdn.example.com/track.mp3", remote.id)
        assert engine.has_lookahead is True

    def test_preload_next_url_ignored_when_track_id_mismatch(self) -> None:
        """Stale pre-fetch results (track changed after fetch started) are silently
        discarded based on the registered _lookahead_id."""
        engine, send = _make_engine()
        engine._lookahead_id = 99  # registered for track 99
        engine.preload_next_url("https://cdn.example.com/stale.mp3", 77)  # wrong id
        send.assert_not_called()
        assert engine._lookahead_url is None

    def test_preload_next_url_skips_append_within_guard_window(self) -> None:
        """URL pre-fetch arriving within the gapless danger window must not be
        appended — mpv would trigger an immediate EOF transition."""
        engine, send = _make_engine()
        remote = _remote_track()
        engine.preload_next(remote)
        engine.state.duration = 180.0
        engine.state.position = 172.0  # 8 s from end
        send.reset_mock()
        engine.preload_next_url("https://cdn.example.com/track.mp3", remote.id)
        send.assert_not_called()
        assert engine._lookahead_url is None

    def test_preload_next_url_is_noop_for_same_url(self) -> None:
        engine, send = _make_engine()
        remote = _remote_track()
        engine.preload_next(remote)
        url = "https://cdn.example.com/track.mp3"
        engine.preload_next_url(url, remote.id)
        send.reset_mock()
        engine.preload_next_url(url, remote.id)
        send.assert_not_called()

    def test_seek_into_guard_window_removes_url_lookahead(self) -> None:
        """seek() must remove a URL-based lookahead when the target is within
        the gapless guard window, just as it does for path-based lookaheads."""
        engine, send = _make_engine()
        remote = _remote_track()
        engine.preload_next(remote)
        engine.preload_next_url("https://cdn.example.com/track.mp3", remote.id)
        engine.state.duration = 180.0
        engine.state.position = 60.0
        send.reset_mock()
        engine.seek(172.0)  # within guard window
        assert engine._lookahead_url is None
        assert engine._lookahead_path is None
        assert engine._lookahead_id is None
        assert send.call_args_list[0] == call("playlist-remove", 1)

    def test_end_file_clears_url_lookahead(self) -> None:
        """end-file/eof must clear _lookahead_url so has_lookahead reads False."""
        engine, _ = _make_engine()
        remote = _remote_track()
        engine.preload_next(remote)
        engine.preload_next_url("https://cdn.example.com/track.mp3", remote.id)
        engine._handle_event({"event": "end-file", "reason": "eof"})
        assert engine._lookahead_url is None
        assert engine._lookahead_id is None
        assert engine.has_lookahead is False

    def test_end_file_had_lookahead_true_for_url_lookahead(self) -> None:
        """Gapless transition via URL-based lookahead: on_track_end receives
        had_lookahead=True so the queue advances without an extra engine.play()."""
        engine, _ = _make_engine()
        remote = _remote_track()
        engine.preload_next(remote)
        engine.preload_next_url("https://cdn.example.com/track.mp3", remote.id)
        observed: list[bool] = []
        engine.on_track_end = lambda had_lookahead: observed.append(had_lookahead)
        engine._handle_event({"event": "end-file", "reason": "eof"})
        assert observed == [True]

    def test_play_clears_url_lookahead(self) -> None:
        engine, _ = _make_engine()
        remote = _remote_track()
        engine.preload_next(remote)
        engine.preload_next_url("https://cdn.example.com/track.mp3", remote.id)
        engine.play(Path("/music/01.mp3"))
        assert engine._lookahead_url is None
        assert engine._lookahead_id is None

    def test_load_paused_clears_url_lookahead(self) -> None:
        engine, _ = _make_engine()
        remote = _remote_track()
        engine.preload_next(remote)
        engine.preload_next_url("https://cdn.example.com/track.mp3", remote.id)
        engine.load_paused(Path("/music/01.mp3"))
        assert engine._lookahead_url is None
        assert engine._lookahead_id is None

    def test_handle_event_pause_with_non_bool_data_is_ignored(self) -> None:
        engine, _ = _make_engine()
        engine._handle_event({"event": "property-change", "name": "pause", "data": 1})
        assert engine.state.playing is False

    # ------------------------------------------------------------------
    # KAMP-319: ebur128 audio level polling
    # ------------------------------------------------------------------

    def test_start_mpv_astats_ametadata_filter_chain(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """mpv must be launched with the astats+ametadata filter graph."""
        from kamp_core.playback import _LEVEL_FILTER_GRAPH

        monkeypatch.setattr("kamp_core.playback.sys.platform", "darwin")
        fake_proc = MagicMock()
        fake_proc.stdout = io.BytesIO(b"")
        with (
            patch(
                "kamp_core.playback.subprocess.Popen", return_value=fake_proc
            ) as mock_popen,
            patch("kamp_core.playback._WindowsJobObject"),
            patch("kamp_core.playback._make_ipc_transport", return_value=MagicMock()),
            patch("kamp_core.playback.threading.Thread"),
        ):
            MpvPlaybackEngine()
        popen_args, _ = mock_popen.call_args
        cmd = popen_args[0]
        expected_af = (
            f"--af=lavfi=graph=%{len(_LEVEL_FILTER_GRAPH)}%{_LEVEL_FILTER_GRAPH}"
        )
        assert expected_af in cmd

    def test_start_mpv_msg_level_ffmpeg_verbose(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """mpv must be launched with --msg-level=ffmpeg=v to surface ametadata output."""
        monkeypatch.setattr("kamp_core.playback.sys.platform", "darwin")
        fake_proc = MagicMock()
        fake_proc.stdout = io.BytesIO(b"")
        with (
            patch(
                "kamp_core.playback.subprocess.Popen", return_value=fake_proc
            ) as mock_popen,
            patch("kamp_core.playback._WindowsJobObject"),
            patch("kamp_core.playback._make_ipc_transport", return_value=MagicMock()),
            patch("kamp_core.playback.threading.Thread"),
        ):
            MpvPlaybackEngine()
        popen_args, _ = mock_popen.call_args
        cmd = popen_args[0]
        assert "--msg-level=ffmpeg=v" in cmd

    def _spawn_argv(self, monkeypatch: pytest.MonkeyPatch, **kw: object) -> list[str]:
        monkeypatch.setattr("kamp_core.playback.sys.platform", "darwin")
        fake_proc = MagicMock()
        fake_proc.stdout = io.BytesIO(b"")
        with (
            patch(
                "kamp_core.playback.subprocess.Popen", return_value=fake_proc
            ) as mock_popen,
            patch("kamp_core.playback._WindowsJobObject"),
            patch("kamp_core.playback._make_ipc_transport", return_value=MagicMock()),
            patch("kamp_core.playback.threading.Thread"),
        ):
            MpvPlaybackEngine(**kw)  # type: ignore[arg-type]
        args, _ = mock_popen.call_args
        return list(args[0])

    def test_metering_off_drops_only_the_metering_flags(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The Crate preview engine runs without metering (KAMP-651).

        What must survive is the reason KAMP-519 exists: pause/resume/stop/mute
        are pure script-messages, so --script and both afade filters are not
        optional decoration — without them the transport is silently dead.
        --input-media-keys=no must survive too, or a second mpv installs an
        IOKit HID tap and steals media keys from the now-playing helper.
        """
        cmd = self._spawn_argv(monkeypatch, metering=False)

        assert not any(c.startswith("--af=lavfi=graph=") for c in cmd)
        assert "--msg-level=ffmpeg=v" not in cmd

        assert any(c.startswith("--script=") for c in cmd)
        assert any(c.startswith("--af-append=@kampfade:") for c in cmd)
        assert any(c.startswith("--af-append=@kampmute:") for c in cmd)
        assert "--input-media-keys=no" in cmd
        assert "--idle=yes" in cmd

    def test_metering_is_on_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cmd = self._spawn_argv(monkeypatch)
        assert "--msg-level=ffmpeg=v" in cmd
        assert any(c.startswith("--af=lavfi=graph=") for c in cmd)

    # -- KAMP-718: the demuxer cache is deliberately NOT bounded -----------

    def test_demuxer_cache_is_not_bounded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A regression guard on a measurement, not on a preference.

        Capping the cache is the obvious-looking fix for mpv settling at ~460 MiB,
        and it was tried and measured on both paths. Local playback never binds it
        (0.05 MiB held). Streaming does bind it, but occupancy is only ~10-12 MiB
        — below both the 32 MiB cap tried and mpv's own 150 MiB default, so the cap
        is inert. Growth is decoupled from the cache besides: RSS climbed
        364 -> 405 MiB while occupancy stayed flat at 10-12.

        Re-adding these would constrain streaming for no measured benefit while
        carrying the KAMP-508 fade risk (a thin cache lets an underrun stall PTS
        while the Lua fade's wall-clock timeout keeps running). Measure occupancy
        via `metrics.mpv_demuxer_cache_bytes` before trying again.
        """
        cmd = self._spawn_argv(monkeypatch)

        assert not any(c.startswith("--demuxer-max-bytes") for c in cmd)
        assert not any(c.startswith("--demuxer-max-back-bytes") for c in cmd)
        assert not any(c.startswith("--cache-secs") for c in cmd)

    # -- KAMP-718: user config must not override our flags -----------------

    def test_no_config_is_passed_first(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """mpv resolves config loading in a pre-parse pass, so --no-config has to
        lead or a user mpv.conf can still win and silently undo the cache bounds.
        It also stops ~/.config/mpv/scripts/ loading alongside kamp_fade.lua.
        """
        cmd = self._spawn_argv(monkeypatch)

        assert "--no-config" in cmd
        # cmd[0] is the mpv binary itself, so --no-config leads the flags.
        assert cmd[1] == "--no-config", f"expected --no-config first, got {cmd[1]!r}"

    def test_transport_critical_flags_survive_the_new_ones(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """KAMP-519: pause/resume/stop/mute are pure script-messages, so --script
        and both afade filters are load-bearing and fail silently. Re-asserted
        here because this change reorders the argv.
        """
        cmd = self._spawn_argv(monkeypatch)

        assert any(c.startswith("--script=") for c in cmd)
        assert any(c.startswith("--af-append=@kampfade:") for c in cmd)
        assert any(c.startswith("--af-append=@kampmute:") for c in cmd)
        assert "--input-media-keys=no" in cmd
        assert "--no-video" in cmd
        assert "--idle=yes" in cmd
        assert any(c.startswith("--input-ipc-server=") for c in cmd)

    # -- KAMP-799: streamed lookaheads must be opened before the boundary ---

    def test_prefetch_playlist_is_enabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Streamed albums gapped at every transition even with slot 1 armed.

        mpv's default (--prefetch-playlist=no) opens the next entry only when
        the current one ends. A local file opens instantly; an HTTPS stream is a
        TLS handshake, an HTTP request and a demuxer probe, so the output ran dry
        at the boundary. Prefetch opens slot 1 once the current file is fully
        cached, which for a few-MB stream is seconds into the track.
        """
        cmd = self._spawn_argv(monkeypatch)

        assert "--prefetch-playlist=yes" in cmd

    # -- KAMP-794: an idle engine must not report itself as playing ---------

    def test_mpv_starts_paused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An idle mpv reports pause=false, which read as playing=True with
        nothing loaded. After a restart restored a finished queue, the play
        button then sent pause instead of resume and Play did nothing."""
        cmd = self._spawn_argv(monkeypatch)

        assert "--pause" in cmd

    def test_idle_engine_reports_not_playing_until_play(self) -> None:
        with patch("kamp_core.playback.MpvPlaybackEngine._start_mpv"):
            engine = MpvPlaybackEngine()
        engine._send_command = MagicMock(return_value=None)  # type: ignore[method-assign]
        # What a --pause mpv emits for the initial observe_property.
        engine._handle_event(
            {"event": "property-change", "name": "pause", "data": True}
        )
        assert engine.state.playing is False
        engine.play("/music/a.mp3")
        # play() must unpause explicitly, or --pause would silence every play.
        engine._send_command.assert_any_call("set_property", "pause", False)

    def test_shutdown_reaps_the_child(self) -> None:
        """Dropping the Popen without waiting leaves a zombie — harmless for the
        one long-lived engine, not for a preview engine spawned and killed on
        every idle-out."""
        with patch("kamp_core.playback.MpvPlaybackEngine._start_mpv"):
            engine = MpvPlaybackEngine()
        proc = MagicMock()
        engine._proc = proc
        engine.shutdown()
        proc.terminate.assert_called_once()
        proc.wait.assert_called_once()

    def test_shutdown_survives_a_wedged_child(self) -> None:
        """A mpv that will not die must not stall daemon shutdown."""
        with patch("kamp_core.playback.MpvPlaybackEngine._start_mpv"):
            engine = MpvPlaybackEngine()
        proc = MagicMock()
        proc.wait.side_effect = subprocess.TimeoutExpired(cmd="mpv", timeout=2.0)
        engine._proc = proc
        engine.shutdown()  # must not raise

    def test_start_mpv_stdout_is_piped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """mpv stdout must be PIPE so _stdout_reader_loop can read ametadata output."""
        import subprocess as _sp

        monkeypatch.setattr("kamp_core.playback.sys.platform", "darwin")
        fake_proc = MagicMock()
        fake_proc.stdout = io.BytesIO(b"")
        with (
            patch(
                "kamp_core.playback.subprocess.Popen", return_value=fake_proc
            ) as mock_popen,
            patch("kamp_core.playback._WindowsJobObject"),
            patch("kamp_core.playback._make_ipc_transport", return_value=MagicMock()),
            patch("kamp_core.playback.threading.Thread"),
        ):
            MpvPlaybackEngine()
        _, popen_kwargs = mock_popen.call_args
        assert popen_kwargs.get("stdout") == _sp.PIPE

    def test_stdout_reader_fires_stereo_on_audio_level(self) -> None:
        """_stdout_reader_loop emits (left_db, right_db, crest_db, peak_db) from astats output."""
        engine, _ = _make_engine()
        received: list[tuple[float, float, float, float]] = []
        engine.on_audio_level = lambda l, r, c, p: received.append((l, r, c, p))
        lines = (
            b"[ffmpeg] Parsed_ametadata_0: frame:0    pts:0       pts_time:0\n"
            b"[ffmpeg] Parsed_ametadata_0: lavfi.astats.1.RMS_level=-18.5\n"
            b"[ffmpeg] Parsed_ametadata_0: lavfi.astats.1.Crest_factor=12.3\n"
            b"[ffmpeg] Parsed_ametadata_0: lavfi.astats.1.Peak_level=-6.1\n"
            b"[ffmpeg] Parsed_ametadata_0: lavfi.astats.2.RMS_level=-19.1\n"
            b"[ffmpeg] Parsed_ametadata_0: lavfi.astats.2.Crest_factor=11.7\n"
            b"[ffmpeg] Parsed_ametadata_0: lavfi.astats.2.Peak_level=-7.3\n"
            b"[ffmpeg] Parsed_ametadata_0: frame:1    pts:2205    pts_time:0.05\n"
        )
        engine._stdout_reader_loop(io.BytesIO(lines))
        assert len(received) == 1
        assert received[0][0] == pytest.approx(-18.5)  # left
        assert received[0][1] == pytest.approx(-19.1)  # right
        assert received[0][2] == pytest.approx(12.0)  # crest avg(12.3, 11.7)
        assert received[0][3] == pytest.approx(-6.1)  # peak max(-6.1, -7.3)

    def test_stdout_reader_crest_defaults_when_missing(self) -> None:
        """crest_db defaults to 14.0 when no Crest_factor lines appear."""
        engine, _ = _make_engine()
        received: list[tuple[float, float, float, float]] = []
        engine.on_audio_level = lambda l, r, c, p: received.append((l, r, c, p))
        lines = (
            b"[ffmpeg] Parsed_ametadata_0: frame:0    pts:0       pts_time:0\n"
            b"[ffmpeg] Parsed_ametadata_0: lavfi.astats.1.RMS_level=-18.5\n"
            b"[ffmpeg] Parsed_ametadata_0: lavfi.astats.2.RMS_level=-19.1\n"
            b"[ffmpeg] Parsed_ametadata_0: frame:1    pts:2205    pts_time:0.05\n"
        )
        engine._stdout_reader_loop(io.BytesIO(lines))
        assert len(received) == 1
        assert received[0][2] == pytest.approx(14.0)  # DEFAULT_CREST
        assert received[0][3] == pytest.approx(
            -18.5
        )  # peak falls back to max(left, right)

    def test_stdout_reader_peak_level_parsed(self) -> None:
        """Peak_level is parsed separately from RMS and emitted as peak_db."""
        engine, _ = _make_engine()
        received: list[tuple[float, float, float, float]] = []
        engine.on_audio_level = lambda l, r, c, p: received.append((l, r, c, p))
        lines = (
            b"[ffmpeg] Parsed_ametadata_0: frame:0    pts:0       pts_time:0\n"
            b"[ffmpeg] Parsed_ametadata_0: lavfi.astats.1.RMS_level=-20.0\n"
            b"[ffmpeg] Parsed_ametadata_0: lavfi.astats.1.Peak_level=-3.0\n"
            b"[ffmpeg] Parsed_ametadata_0: lavfi.astats.2.RMS_level=-20.0\n"
            b"[ffmpeg] Parsed_ametadata_0: lavfi.astats.2.Peak_level=nan_bad\n"
            b"[ffmpeg] Parsed_ametadata_0: frame:1    pts:2205    pts_time:0.05\n"
        )
        engine._stdout_reader_loop(io.BytesIO(lines))
        assert len(received) == 1
        # Only channel 1 peak parsed (channel 2 malformed); max of one entry = -3.0
        assert received[0][3] == pytest.approx(-3.0)

    def test_stdout_reader_mirrors_channel_1_for_mono(self) -> None:
        """Mono files (channel 1 only) must mirror left to right."""
        engine, _ = _make_engine()
        received: list[tuple[float, float, float, float]] = []
        engine.on_audio_level = lambda l, r, c, p: received.append((l, r, c, p))
        lines = (
            b"[ffmpeg] Parsed_ametadata_0: frame:0    pts:0       pts_time:0\n"
            b"[ffmpeg] Parsed_ametadata_0: lavfi.astats.1.RMS_level=-22.0\n"
            b"[ffmpeg] Parsed_ametadata_0: frame:1    pts:2205    pts_time:0.05\n"
        )
        engine._stdout_reader_loop(io.BytesIO(lines))
        assert len(received) == 1
        assert received[0][0] == pytest.approx(-22.0)
        assert received[0][1] == pytest.approx(-22.0)

    def test_stdout_reader_ignores_non_rms_keys(self) -> None:
        """Non-RMS/Crest astats keys and unrelated lines must not fire on_audio_level."""
        engine, _ = _make_engine()
        received: list[tuple[float, float, float, float]] = []
        engine.on_audio_level = lambda l, r, c, p: received.append((l, r, c, p))
        lines = (
            b"[ffmpeg] Parsed_ametadata_0: frame:0    pts:0       pts_time:0\n"
            b"[ffmpeg] Parsed_ametadata_0: lavfi.astats.1.Peak_level=-14.0\n"
            b"[ffmpeg] Parsed_ametadata_0: lavfi.astats.Overall.RMS_level=-20.0\n"
        )
        engine._stdout_reader_loop(io.BytesIO(lines))
        assert received == []

    def test_stdout_reader_handles_malformed_float(self) -> None:
        """A non-numeric RMS_level value clamps to -120.0."""
        engine, _ = _make_engine()
        received: list[tuple[float, float, float, float]] = []
        engine.on_audio_level = lambda l, r, c, p: received.append((l, r, c, p))
        lines = (
            b"[ffmpeg] Parsed_ametadata_0: frame:0    pts:0       pts_time:0\n"
            b"[ffmpeg] Parsed_ametadata_0: lavfi.astats.1.RMS_level=nan_bad\n"
            b"[ffmpeg] Parsed_ametadata_0: frame:1    pts:2205    pts_time:0.05\n"
        )
        engine._stdout_reader_loop(io.BytesIO(lines))
        assert len(received) == 1
        assert received[0][0] == pytest.approx(-120.0)
        assert received[0][1] == pytest.approx(-120.0)

    def test_stdout_reader_no_error_when_callback_is_none(self) -> None:
        """_stdout_reader_loop must not raise when on_audio_level is None."""
        engine, _ = _make_engine()
        assert engine.on_audio_level is None
        lines = (
            b"[ffmpeg] Parsed_ametadata_0: frame:0    pts:0       pts_time:0\n"
            b"[ffmpeg] Parsed_ametadata_0: lavfi.astats.1.RMS_level=-18.5\n"
            b"[ffmpeg] Parsed_ametadata_0: frame:1    pts:2205    pts_time:0.05\n"
        )
        engine._stdout_reader_loop(io.BytesIO(lines))  # should not raise

    def test_no_level_poll_branch_in_handle_event(self) -> None:
        """Events with request_id=9999 (old poll id) must not trigger on_audio_level."""
        engine, _ = _make_engine()
        received: list[tuple[float, float, float, float]] = []
        engine.on_audio_level = lambda lvl, pk, c, p: received.append((lvl, pk, c, p))
        engine._handle_event(
            {"request_id": 9999, "error": "success", "data": {"lavfi.r128.M": "-18.5"}}
        )
        assert received == []


class TestDescribeMpvExit:
    """The IPC-connect timeout must say whether mpv died and how (KAMP-715).

    mpv.exe is GUI-subsystem on Windows and writes nothing to stderr, so the
    exit code is the only signal that separates "mpv crashed at load" (e.g.
    0xC0000135, a missing DLL) from "mpv is running but never made the pipe".
    """

    def _proc(
        self, returncode: int | None, stderr: bytes = b"", pid: int = 4242
    ) -> MagicMock:
        proc = MagicMock()
        proc.poll.return_value = returncode
        proc.pid = pid
        proc.stderr = io.BytesIO(stderr)
        return proc

    def test_still_running_names_the_pid(self) -> None:
        detail = playback_module._describe_mpv_exit(self._proc(None))
        assert "still running" in detail
        assert "4242" in detail

    def test_exited_reports_code_in_decimal_and_ntstatus_hex(self) -> None:
        # Windows reports NTSTATUS crashes as negative signed ints in Python.
        detail = playback_module._describe_mpv_exit(self._proc(-1073741515))
        assert "-1073741515" in detail
        assert "0xC0000135" in detail

    def test_exited_includes_stderr_when_present(self) -> None:
        detail = playback_module._describe_mpv_exit(
            self._proc(1, stderr=b"Error parsing option ebur128\n")
        )
        assert "exited with code 1" in detail
        assert "Error parsing option ebur128" in detail

    def test_exited_without_stderr_says_so(self) -> None:
        detail = playback_module._describe_mpv_exit(self._proc(0))
        assert "no stderr" in detail


class _FakeClock:
    """Monotonic clock that only moves when the policy sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, secs: float) -> None:
        self.sleeps.append(secs)
        self.now += secs


class TestWaitForIpc:
    """How long startup waits for mpv's IPC endpoint (KAMP-788).

    A fixed 5 s deadline killed the daemon on every launch of one Windows
    build while mpv was still alive. The policy keeps waiting while mpv runs
    (warning once at the soft limit), fails at once if mpv has exited, and
    gives up only at the hard cap.
    """

    def _proc(self, returncode: int | None = None, stderr: bytes = b"") -> MagicMock:
        proc = MagicMock()
        proc.poll.return_value = returncode
        proc.pid = 4242
        proc.stderr = io.BytesIO(stderr)
        return proc

    def _wait(self, probe: object, proc: MagicMock, clock: _FakeClock) -> float:
        return playback_module._wait_for_ipc(
            probe,  # type: ignore[arg-type]
            proc,
            what="pipe",
            soft=5.0,
            hard=30.0,
            clock=clock,
            sleep=clock.sleep,
        )

    def test_ready_immediately_returns_without_sleeping(self) -> None:
        clock = _FakeClock()
        elapsed = self._wait(lambda: None, self._proc(), clock)
        assert elapsed == 0.0
        assert clock.sleeps == []

    def test_keeps_waiting_past_the_soft_limit_while_mpv_is_alive(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        clock = _FakeClock()
        # The endpoint appears at 7 s: past the old 5 s deadline.
        probe = lambda: None if clock.now >= 7.0 else "not there yet"  # noqa: E731
        with caplog.at_level(logging.WARNING, logger="kamp_core.playback"):
            elapsed = self._wait(probe, self._proc(), clock)
        assert 7.0 <= elapsed < 7.5
        slow = [r for r in caplog.records if "still running" in r.getMessage()]
        assert len(slow) == 1, "warn exactly once at the soft limit, not per poll"
        assert "4242" in slow[0].getMessage()

    def test_fails_at_once_when_mpv_has_exited(self) -> None:
        clock = _FakeClock()
        proc = self._proc(returncode=1, stderr=b"Error parsing option\n")
        with pytest.raises(playback_module.MpvStartError) as exc:
            self._wait(lambda: "not there yet", proc, clock)
        # No waiting out the soft limit for a process that is already dead.
        assert clock.now < 1.0
        assert "exited with code 1" in str(exc.value)
        assert "Error parsing option" in str(exc.value)

    def test_gives_up_at_the_hard_cap_naming_the_last_error(self) -> None:
        clock = _FakeClock()
        with pytest.raises(playback_module.MpvStartError) as exc:
            self._wait(lambda: "FileNotFoundError(2)", self._proc(), clock)
        assert 30.0 <= clock.now < 30.5
        message = str(exc.value)
        assert "30" in message
        assert "still running" in message
        assert "FileNotFoundError(2)" in message

    def test_start_error_is_a_runtime_error(self) -> None:
        # Existing callers and tests catch RuntimeError; keep that contract.
        assert issubclass(playback_module.MpvStartError, RuntimeError)
