"""Gapless lookahead wiring for the main player.

These were closures inside ``_cmd_daemon``. They moved here (KAMP-809) so the
playback harness drives the daemon's own wiring instead of a copy of it, the
same reason the end-of-track handlers live in :mod:`kamp_daemon.track_end`.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from kamp_core.library import Track
    from kamp_core.playback import MpvPlaybackEngine, PlaybackQueue


def prefetch_remote_lookahead(
    engine: MpvPlaybackEngine, resolve: Callable[[Track], str | None], nxt: Track
) -> None:
    """Resolve *nxt*'s playable uri and wire it into mpv's slot-1 lookahead.

    The uri comes from the DB's preferred source: a CDN URL for a stream, or
    the local path of a downloaded purchase whose queue snapshot is stale
    (KAMP-790). *resolve* returns None when there is nothing mpv can open.
    preload_next_url() drops a result that arrives after the queue changed.
    """
    uri = resolve(nxt)
    if uri is not None and nxt.id is not None:
        engine.preload_next_url(uri, nxt.id)


def make_remote_lookahead(
    *,
    engine: MpvPlaybackEngine,
    queue: PlaybackQueue,
    resolve: Callable[[Track, int | None], str | None],
) -> Callable[[Track], None]:
    """Return ``engine.on_remote_lookahead``: resolve on a thread of its own.

    The engine calls the hook from every preload_next site, including mpv's
    reader thread and API handlers, and a resolve can be an HTTP request.

    *resolve* also gets the id of the track playing now, which slot 1 follows:
    repeat single must not arm the replay of a last free play (KAMP-820). It's
    an argument rather than something each resolver looks up, so neither the
    daemon nor the harness can forget it.
    """

    def _resolve_after_current(nxt: Track) -> str | None:
        current = queue.current()
        return resolve(nxt, current.id if current is not None else None)

    def _on_remote_lookahead(nxt: Track) -> None:
        threading.Thread(
            target=prefetch_remote_lookahead,
            args=(engine, _resolve_after_current, nxt),
            daemon=True,
        ).start()

    return _on_remote_lookahead


def make_preload_on_file_loaded(
    *, engine: MpvPlaybackEngine, queue: PlaybackQueue
) -> Callable[[], None]:
    """Return the ``engine.on_file_loaded`` that primes the next track.

    retry=True re-resolves a remote next track whose earlier resolve left slot
    1 empty (for example at restore, before the proxy relay was up).
    """

    def _on_file_loaded() -> None:
        engine.preload_next(queue.peek_next(), retry=True)

    return _on_file_loaded
