"""Whether the main player may start a queued track right now.

The one availability rule for starting a track already on the queue: the
end-of-track chain (``kamp_daemon/track_end.py``) and the transport endpoints
(``kamp_core/server.py``: skip-to, next, previous, resume) all go through it,
so a capped wishlist track, a pre-order or a retired track can't be started
by one path and refused by another (KAMP-821, the KAMP-436 shape).

Reads the DB, never the queue's snapshot, which can be hours old (KAMP-790):
a wishlist track queued while playable reads ``is_available=True`` forever.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from kamp_core.library import LibraryIndex, Track
    from kamp_core.playback import PlaybackQueue

logger = logging.getLogger(__name__)


def playable_now(index: LibraryIndex, track: Track) -> bool:
    """True when *track* may start: reachable, and available in the DB now."""
    if not track.reachable:
        return False
    if not track.id:
        return True  # nothing to re-read; the snapshot is all there is
    fresh = index.get_track_by_id(track.id)
    if fresh is None:
        return True  # let the resolver decide, as before
    if not fresh.is_available:
        logger.info("playback: track %s is unavailable now; not starting it", track.id)
        return False
    return True


def first_playable(
    index: LibraryIndex,
    queue: PlaybackQueue,
    track: Track | None,
    step: Callable[[], Track | None],
) -> Track | None:
    """Step past tracks that can't play, or None when none can.

    *track* is where the queue already moved to; *step* moves it once more
    (``queue.next`` or ``queue.prev``).

    At most one pass over the queue (KAMP-820). Under repeat single next()
    returns the same track forever, and under repeat queue or album a queue
    with nothing playable cycles forever; both used to spin this loop.
    """
    tried = 0
    while track is not None and not playable_now(index, track):
        tried += 1
        if tried >= max(queue.track_count, 1):
            return None
        track = step()
    return track
