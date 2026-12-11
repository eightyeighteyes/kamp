"""Tests for kamp_daemon.track_end: the main player's end-of-track chain.

KAMP-732: a track that fails to load (mpv ``end-file reason=error``) reaches
the same ``on_track_end`` as one that played to its end. It must advance the
queue, but it was also scrobbled (timestamp 0, 0 s listened) and counted as a
play. These tests drive the handlers with a real PlaybackQueue and a real
Scrobbler, whose network is mocked.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from kamp_core.library import Track
from kamp_core.playback import MpvPlaybackEngine, PlaybackQueue
from kamp_core.scrobbler import Scrobbler, _ScrobbleJob
from kamp_daemon.track_end import make_queue_advance, make_scrobble_on_end

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _track(name: str, *, reachable: bool = True) -> Track:
    return Track(
        file_path=Path(f"/music/{name}.mp3"),
        title=name,
        artist="Artist",
        album_artist="Artist",
        album="Album",
        release_date="2024",
        track_number=1,
        disc_number=1,
        ext="mp3",
        embedded_art=False,
        mb_release_id="",
        mb_recording_id="",
        reachable=reachable,
    )


class _FakeEngine:
    """The slice of MpvPlaybackEngine the handlers touch."""

    def __init__(self) -> None:
        self.last_end_reason = ""
        self.played: list[str] = []
        self.stopped = 0

    def play(self, uri: str) -> None:
        self.played.append(uri)

    def stop(self) -> None:
        self.stopped += 1

    def end(self, reason: str, chain: Any, had_lookahead: bool = False) -> None:
        """Mimic the engine: record the reason, then fire the chain."""
        self.last_end_reason = reason
        chain(had_lookahead)


def _make_scrobbler() -> tuple[Scrobbler, MagicMock]:
    """A real Scrobbler whose worker is drained after every put (see
    tests/test_scrobbler.py for the same pattern)."""
    net = MagicMock()
    with patch("kamp_core.scrobbler.pylast.LastFMNetwork", return_value=net):
        s = Scrobbler(session_key="sk")
    orig_put = s._tx_queue.put

    def _draining_put(job: _ScrobbleJob) -> None:
        orig_put(job)
        s.flush()

    s._tx_queue.put = _draining_put  # type: ignore[method-assign,assignment]
    return s, net


class _Harness:
    """The production chain order: scrobble wrapper around the queue advance."""

    def __init__(self, tracks: list[Track], *, scrobbler: bool = True) -> None:
        self.engine = _FakeEngine()
        self.queue = PlaybackQueue()
        self.queue.load(tracks, 0)
        self.index = MagicMock()
        self.scrobbler: Scrobbler | None = None
        self.net = MagicMock()
        if scrobbler:
            self.scrobbler, self.net = _make_scrobbler()
        advance = make_queue_advance(
            engine=self.engine,
            queue=self.queue,
            index=self.index,
            uri_for=lambda t: f"uri:{t.title}",
        )
        self.chain = make_scrobble_on_end(
            engine=self.engine,
            queue=self.queue,
            scrobbler_ref=[self.scrobbler],
            inner=advance,
        )

    def load(self, track: Track | None) -> None:
        """What file-loaded does: begin a scrobbler play instance."""
        assert self.scrobbler is not None
        with patch("kamp_core.scrobbler.time.time", return_value=1_700_000_000.0):
            self.scrobbler.on_track_changed(track)

    def end(self, reason: str, had_lookahead: bool = False) -> None:
        self.engine.end(reason, self.chain, had_lookahead)

    def played_paths(self) -> list[Path]:
        return [c.args[0] for c in self.index.record_played.call_args_list]

    def started_paths(self) -> list[Path]:
        return [c.args[0] for c in self.index.record_track_started.call_args_list]


A, B, C = _track("a"), _track("b"), _track("c")
_FAILED_LOADS = ["error", "network", "redirect"]


# ---------------------------------------------------------------------------
# A failed load advances, but is neither counted nor scrobbled
# ---------------------------------------------------------------------------


class TestFailedLoad:
    @pytest.mark.parametrize("reason", _FAILED_LOADS)
    def test_advances_and_starts_the_next_track(self, reason: str) -> None:
        h = _Harness([A, B])
        h.load(A)
        h.end(reason)
        assert h.queue.current() == B
        assert h.engine.played == ["uri:b"]
        assert h.started_paths() == [B.file_path]

    @pytest.mark.parametrize("reason", _FAILED_LOADS)
    def test_does_not_count_a_play(self, reason: str) -> None:
        h = _Harness([A, B])
        h.load(A)
        h.end(reason)
        h.index.record_played.assert_not_called()

    @pytest.mark.parametrize("reason", _FAILED_LOADS)
    def test_does_not_scrobble(self, reason: str) -> None:
        h = _Harness([A, B])
        h.load(A)
        h.end(reason)
        h.net.scrobble.assert_not_called()

    def test_restored_track_that_never_loaded_is_not_scrobbled(self) -> None:
        """The logged incident: no file-loaded ever fired before the failure."""
        h = _Harness([A, B])
        h.end("error")
        h.net.scrobble.assert_not_called()
        h.index.record_played.assert_not_called()

    def test_skip_then_failed_load_does_not_scrobble_the_failed_track(
        self,
    ) -> None:
        """A was loaded and skipped before its threshold (reason=stop never
        reaches on_track_end), then B failed to load. The scrobbler still holds
        A's instance with a real timestamp, so only the end reason can stop a
        scrobble of B."""
        h = _Harness([A, B, C])
        h.load(A)
        h.queue.next()  # the user skipped to B; B fails to load
        h.end("error")
        h.net.scrobble.assert_not_called()
        assert h.queue.current() == C

    def test_consecutive_failures_advance_without_counting(self) -> None:
        h = _Harness([A, B, C])
        h.end("error")
        h.end("network")
        assert h.queue.current() == C
        assert h.engine.played == ["uri:b", "uri:c"]
        h.index.record_played.assert_not_called()
        h.net.scrobble.assert_not_called()

    def test_failure_on_the_last_track_stops_and_keeps_the_queue(self) -> None:
        h = _Harness([A])
        h.end("error")
        assert h.engine.stopped == 1
        h.index.clear_player_state.assert_called_once()
        h.index.clear_queue_state.assert_not_called()
        h.index.record_played.assert_not_called()
        assert h.queue.is_finished


# ---------------------------------------------------------------------------
# A clean end still counts and scrobbles (positive control)
# ---------------------------------------------------------------------------


class TestCleanEnd:
    def test_counts_the_finished_track(self) -> None:
        h = _Harness([A, B])
        h.load(A)
        h.end("eof")
        assert h.played_paths() == [A.file_path]

    def test_scrobbles_the_finished_track_with_its_start_time(self) -> None:
        h = _Harness([A, B])
        h.load(A)
        h.end("eof")
        h.net.scrobble.assert_called_once()
        kwargs = h.net.scrobble.call_args.kwargs
        assert kwargs["title"] == "a"
        assert kwargs["timestamp"] == 1_700_000_000

    def test_plays_the_next_track_when_no_lookahead(self) -> None:
        h = _Harness([A, B])
        h.end("eof")
        assert h.engine.played == ["uri:b"]
        assert h.started_paths() == [B.file_path]

    def test_gapless_transition_does_not_reload(self) -> None:
        h = _Harness([A, B])
        h.load(A)
        h.end("eof", had_lookahead=True)
        assert h.engine.played == []
        assert h.queue.current() == B
        assert h.played_paths() == [A.file_path]

    def test_unreachable_tracks_are_skipped(self) -> None:
        h = _Harness([A, _track("gone", reachable=False), C])
        h.end("eof")
        assert h.queue.current() == C
        assert h.engine.played == ["uri:c"]

    def test_failure_then_clean_end_counts_only_the_clean_one(self) -> None:
        h = _Harness([A, B, C])
        h.end("error")  # A never loaded
        h.load(B)
        h.end("eof")
        assert h.played_paths() == [B.file_path]
        assert [c.kwargs["title"] for c in h.net.scrobble.call_args_list] == ["b"]

    def test_end_with_an_empty_queue_stops_without_counting(self) -> None:
        h = _Harness([])
        h.end("eof")
        assert h.engine.stopped == 1
        h.index.record_played.assert_not_called()
        h.net.scrobble.assert_not_called()

    def test_scrobble_wrapper_without_inner_still_scrobbles(self) -> None:
        engine, queue = _FakeEngine(), PlaybackQueue()
        queue.load([A], 0)
        scrobbler, net = _make_scrobbler()
        scrobbler.on_track_changed(A)
        chain = make_scrobble_on_end(
            engine=engine,  # type: ignore[arg-type]
            queue=queue,
            scrobbler_ref=[scrobbler],
            inner=None,
        )
        engine.end("eof", chain)
        net.scrobble.assert_called_once()

    def test_no_scrobbler_still_advances_and_counts(self) -> None:
        h = _Harness([A, B], scrobbler=False)
        h.end("eof")
        assert h.played_paths() == [A.file_path]
        assert h.queue.current() == B


# ---------------------------------------------------------------------------
# The end of the queue keeps it as history (KAMP-794)
# ---------------------------------------------------------------------------


class TestQueueFinished:
    """The last track ending used to clear the queue and its saved state, so
    the user lost every track they had queued. A real LibraryIndex, not a
    mock, so the persisted row is what a restart would read (KAMP-737)."""

    def _harness(self, tmp_path: Path, tracks: list[Track]) -> _Harness:
        from kamp_core.library import LibraryIndex

        h = _Harness(tracks, scrobbler=False)
        index = LibraryIndex(tmp_path / "library.db")
        h.index = index  # type: ignore[assignment]
        h.chain = make_queue_advance(
            engine=h.engine,  # type: ignore[arg-type]
            queue=h.queue,
            index=index,
            uri_for=lambda t: f"uri:{t.title}",
        )
        return h

    def test_last_track_ending_keeps_every_track(self, tmp_path: Path) -> None:
        h = self._harness(tmp_path, [A, B])
        h.end("eof")
        h.end("eof")
        assert h.engine.stopped == 1
        assert h.queue.queue_tracks() == ([A, B], 2)
        assert h.queue.is_finished
        h.index.close()  # type: ignore[attr-defined]

    def test_finished_queue_is_persisted_for_a_restart(self, tmp_path: Path) -> None:
        h = self._harness(tmp_path, [A, B])
        h.index.save_player_state(1, 200.0)  # type: ignore[attr-defined]
        h.end("eof")
        h.end("eof")
        saved = h.index.load_queue_state()  # type: ignore[attr-defined]
        assert saved is not None
        _entries, order, pos, _shuffle, _repeat = saved
        assert (order, pos) == ([0, 1], 2)
        # The track position is meaningless once the queue has finished.
        assert h.index.load_player_state() is None  # type: ignore[attr-defined]
        h.index.close()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Composed through the real engine's end-file dispatch
# ---------------------------------------------------------------------------


class TestThroughRealEngine:
    """Guards the wiring, not only the factories: the real engine must expose
    the reason to the chain it fires (the KAMP-436 dead-wiring shape)."""

    def _engine(self) -> MpvPlaybackEngine:
        with patch("kamp_core.playback.MpvPlaybackEngine._start_mpv"):
            engine = MpvPlaybackEngine()
        engine._send_command = MagicMock(return_value=None)  # type: ignore[method-assign]
        engine.play = MagicMock()  # type: ignore[method-assign]
        engine.stop = MagicMock()  # type: ignore[method-assign]
        return engine

    def _wire(
        self, engine: MpvPlaybackEngine, queue: PlaybackQueue, index: MagicMock
    ) -> MagicMock:
        scrobbler, net = _make_scrobbler()
        advance = make_queue_advance(
            engine=engine, queue=queue, index=index, uri_for=lambda t: t.title
        )
        engine.on_track_end = make_scrobble_on_end(
            engine=engine, queue=queue, scrobbler_ref=[scrobbler], inner=advance
        )
        scrobbler.on_track_changed(queue.current())
        return net

    def test_error_end_file_advances_without_counting_or_scrobbling(self) -> None:
        engine, queue, index = self._engine(), PlaybackQueue(), MagicMock()
        queue.load([A, B], 0)
        net = self._wire(engine, queue, index)
        engine._handle_event({"event": "end-file", "reason": "error"})
        assert queue.current() == B
        engine.play.assert_called_once_with("b")  # type: ignore[attr-defined]
        index.record_played.assert_not_called()
        net.scrobble.assert_not_called()

    def test_eof_end_file_counts_and_scrobbles(self) -> None:
        engine, queue, index = self._engine(), PlaybackQueue(), MagicMock()
        queue.load([A, B], 0)
        net = self._wire(engine, queue, index)
        engine._handle_event({"event": "end-file", "reason": "eof"})
        assert queue.current() == B
        index.record_played.assert_called_once_with(A.file_path)
        net.scrobble.assert_called_once()
