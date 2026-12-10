"""End-of-track handlers for the main player's ``engine.on_track_end`` chain.

These used to be closures inside ``_cmd_daemon``, which no test could reach.
They live here as factories so the chain's behaviour can be tested with a real
``PlaybackQueue`` and ``Scrobbler`` (KAMP-732).

``on_track_end`` fires for two different events: a track that played to its
end, and a track mpv could not open or buffer (an expired stream URL, a 403, a
dropped connection). Both must advance the queue, or a dead URL stalls playback
forever. Only the first one is a *play*: it gets a scrobble and a play count.
The engine records why the file ended in ``last_end_reason`` before firing the
chain. The handlers read it there rather than taking a new parameter, because
the chain is built by capture-and-reassign at four sites and every link would
have to change in step (see the comment at the end-file branch in
``kamp_core/playback.py``).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Callable, Protocol

if TYPE_CHECKING:
    from pathlib import Path

    from kamp_core.library import Track
    from kamp_core.playback import PlaybackQueue
    from kamp_core.scrobbler import Scrobbler

logger = logging.getLogger(__name__)

TrackEndCallback = Callable[[bool], None]

# mpv's end-file reason for a file that played to its end. Every other reason
# that reaches on_track_end ("error", "network", "redirect") is a failed load.
_CLEAN_END = "eof"


class _Engine(Protocol):
    @property
    def last_end_reason(self) -> str: ...

    def play(self, uri: str) -> None: ...

    def stop(self) -> None: ...


class _PlayStats(Protocol):
    def record_played(self, file_path: Path) -> None: ...

    def record_track_started(self, file_path: Path) -> None: ...

    def clear_player_state(self) -> None: ...

    def clear_queue_state(self) -> None: ...


def ended_cleanly(engine: _Engine) -> bool:
    """True when the file that just ended played to its end, not a failed load."""
    return engine.last_end_reason == _CLEAN_END


def make_queue_advance(
    *,
    engine: _Engine,
    queue: PlaybackQueue,
    index: _PlayStats,
    uri_for: Callable[[Track], str],
) -> TrackEndCallback:
    """Return the innermost handler: count the finished play, then advance.

    *uri_for* resolves a track to what mpv should load. It is a callable rather
    than the stream helpers themselves because the daemon defines those helpers
    after it wires this handler, so they must be looked up at call time.

    The handler's argument, had_lookahead, is True when mpv already moved
    gaplessly to the next track. Calling engine.play() then would clobber that
    with a loadfile replace.
    """

    def _on_track_end(had_lookahead: bool) -> None:
        finished = queue.current()
        track = queue.next()
        if finished is not None:
            if ended_cleanly(engine):
                index.record_played(finished.file_path)
            else:
                # A track that never loaded was not played: counting it would
                # inflate play_count, which seeds the Crate (KAMP-732).
                logger.info(
                    "track end: reason=%s, not counting a play for %s",
                    engine.last_end_reason,
                    finished.file_path,
                )
        # Skip over unreachable stub tracks (remote tracks missing from the DB).
        # Keep advancing until we find a playable track or exhaust the queue.
        while track is not None and not track.reachable:
            track = queue.next()
        if track:
            # Write last_played for the incoming track before the notification
            # chain fires so LastPlayedModule sees it on its next re-fetch.
            index.record_track_started(track.file_path)
            if not had_lookahead:
                engine.play(uri_for(track))
            # If had_lookahead: mpv already transitioned gaplessly. file-loaded
            # will fire shortly and preload_next will queue the new next track.
        else:
            engine.stop()
            # Queue exhausted: reset the in-memory queue so a later add or
            # play-next starts fresh rather than appending to stale tracks.
            queue.clear()
            # Clear saved state so a restart starts fresh rather than restoring
            # the last track a few seconds from its end.
            index.clear_player_state()
            index.clear_queue_state()

    return _on_track_end


def make_scrobble_on_end(
    *,
    engine: _Engine,
    queue: PlaybackQueue,
    scrobbler_ref: list[Scrobbler | None],
    inner: TrackEndCallback | None,
) -> TrackEndCallback:
    """Wrap *inner* so a track that played to its end is scrobbled first.

    Runs before *inner* advances the queue, so queue.current() is still the
    finishing track. *scrobbler_ref* is a box because the connect and disconnect
    endpoints swap the scrobbler at runtime without re-wiring the chain.

    A failed load is not scrobbled (KAMP-732). The scrobbler's own guard covers
    only an instance that never started. When a track is skipped before its
    threshold and the next one fails to load, the scrobbler still holds the
    skipped track's instance, so only this check stops a ghost scrobble.
    """

    def _on_track_end_scrobble(had_lookahead: bool) -> None:
        scrobbler = scrobbler_ref[0]
        if scrobbler is not None and ended_cleanly(engine):
            scrobbler.on_track_ended(queue.current())
        if inner is not None:
            inner(had_lookahead)

    return _on_track_end_scrobble
