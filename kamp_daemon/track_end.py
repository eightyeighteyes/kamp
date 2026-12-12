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
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from kamp_core.library import LibraryIndex, Track
    from kamp_core.playback import MpvPlaybackEngine, PlaybackQueue
    from kamp_core.scrobbler import Scrobbler

logger = logging.getLogger(__name__)

TrackEndCallback = Callable[[bool], None]

# mpv's end-file reason for a file that played to its end. Every other reason
# that reaches on_track_end ("error", "network", "redirect") is a failed load.
_CLEAN_END = "eof"


def ended_cleanly(engine: MpvPlaybackEngine) -> bool:
    """True when the file that just ended played to its end, not a failed load."""
    return engine.last_end_reason == _CLEAN_END


def _playable(index: LibraryIndex, track: Track) -> bool:
    """True when the queue may start *track*: reachable, and available in the DB."""
    if not track.reachable:
        return False
    if not track.id:
        return True  # nothing to re-read; the snapshot is all there is
    fresh = index.get_track_by_id(track.id)
    if fresh is None:
        return True  # let the resolver decide, as before
    if not fresh.is_available:
        logger.info("track end: skipping unavailable track %s", track.id)
        return False
    return True


def _first_playable(
    index: LibraryIndex, queue: PlaybackQueue, track: Track | None
) -> Track | None:
    """Advance past tracks that can't play, or None when none can.

    Skips unreachable stub tracks (remote tracks missing from the DB) and
    tracks unavailable NOW: a pre-order, a retired wishlist track, or one at
    its streaming limit (KAMP-814). Reads the DB, not the queue's snapshot
    (KAMP-790), which can be hours old.

    At most one pass over the queue (KAMP-820). Under repeat single next()
    returns the same track forever, and under repeat queue or album a queue
    with nothing playable cycles forever; both used to spin this loop.
    """
    tried = 0
    while track is not None and not _playable(index, track):
        tried += 1
        if tried >= max(queue.track_count, 1):
            return None
        track = queue.next()
    return track


def make_queue_advance(
    *,
    engine: MpvPlaybackEngine,
    queue: PlaybackQueue,
    index: LibraryIndex,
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
        head = queue.next()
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
        track = _first_playable(index, queue, head)
        # When the first candidate was refused, mpv may already be playing it
        # gaplessly (KAMP-820). The lookahead refuses only tracks unavailable
        # when it armed slot 1, but a track can turn unavailable during the
        # very play before it: repeat single replaying a track whose last free
        # play just ended.
        skipped = track is not head
        if track:
            # Write last_played for the incoming track before the notification
            # chain fires so LastPlayedModule sees it on its next re-fetch.
            index.record_track_started(track.file_path)
            if not had_lookahead or skipped:
                # A replace load also drops whatever mpv moved onto gaplessly.
                engine.play(uri_for(track))
            # Otherwise mpv already transitioned gaplessly. file-loaded will
            # fire shortly and preload_next will queue the new next track.
        else:
            engine.stop()
            # Nothing playable: the queue is exhausted, or every track left is
            # unavailable. Keep every track as history (KAMP-794). An exhausted
            # queue is now finished (one past the end), so a later add plays
            # the added track, and Previous or Play can pick the history up.
            # Under repeat single it stays on the capped track, which is what
            # shows the streaming-limit nudge (KAMP-820).
            # The track position is meaningless now; drop it so a restart does
            # not cue the last track a few seconds from its end.
            index.clear_player_state()
            # Persist the finished queue now: the state saver only writes on
            # change, but this is the moment a restart must see.
            index.save_queue_state(*queue.get_state())

    return _on_track_end


def make_scrobble_on_end(
    *,
    engine: MpvPlaybackEngine,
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
