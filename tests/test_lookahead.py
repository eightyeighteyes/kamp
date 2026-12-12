"""Tests for kamp_daemon.lookahead: the daemon's gapless lookahead wiring.

Extracted from ``_cmd_daemon`` in KAMP-809 so the playback harness runs the
daemon's own wiring. These pin what the closures did.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from kamp_core.library import Track
from kamp_daemon.lookahead import (
    make_preload_on_file_loaded,
    make_remote_lookahead,
    prefetch_remote_lookahead,
)


def _track(track_id: int | None) -> Track:
    t = Track(
        file_path=Path("bandcamp://wishlist/a1/1"),
        title="T",
        artist="A",
        album_artist="A",
        album="R",
        release_date="",
        track_number=1,
        disc_number=1,
        ext="mp3",
        embedded_art=False,
        mb_release_id="",
        mb_recording_id="",
    )
    t.id = track_id
    return t


def test_a_resolved_uri_arms_slot_one_for_that_track() -> None:
    engine = MagicMock()
    prefetch_remote_lookahead(engine, lambda _t: "https://cdn/x.mp3", _track(7))
    engine.preload_next_url.assert_called_once_with("https://cdn/x.mp3", 7)


def test_nothing_playable_arms_nothing() -> None:
    engine = MagicMock()
    prefetch_remote_lookahead(engine, lambda _t: None, _track(7))
    prefetch_remote_lookahead(engine, lambda _t: "https://cdn/x.mp3", _track(None))
    engine.preload_next_url.assert_not_called()


def test_the_hook_resolves_off_the_calling_thread() -> None:
    engine = MagicMock()
    caller = threading.get_ident()
    seen: list[int] = []
    done = threading.Event()

    def resolve(_t: Any, _playing: int | None) -> str:
        seen.append(threading.get_ident())
        return "https://cdn/x.mp3"

    engine.preload_next_url.side_effect = lambda *_a: done.set()
    make_remote_lookahead(engine=engine, queue=MagicMock(), resolve=resolve)(_track(3))
    assert done.wait(5)
    assert seen and seen[0] != caller


def test_the_resolver_is_told_which_track_is_playing() -> None:
    """KAMP-820: repeat single's slot 1 is the playing track itself."""
    from kamp_core.playback import PlaybackQueue

    engine = MagicMock()
    queue = PlaybackQueue()
    queue.load([_track(4), _track(5)])
    got: list[int | None] = []
    done = threading.Event()

    def resolve(_t: Any, playing: int | None) -> str:
        got.append(playing)
        done.set()
        return "https://cdn/x.mp3"

    make_remote_lookahead(engine=engine, queue=queue, resolve=resolve)(_track(5))
    assert done.wait(5)
    assert got == [4]


def test_file_loaded_primes_the_next_track_with_retry() -> None:
    engine, queue = MagicMock(), MagicMock()
    nxt = _track(9)
    queue.peek_next.return_value = nxt
    make_preload_on_file_loaded(engine=engine, queue=queue)()
    engine.preload_next.assert_called_once_with(nxt, retry=True)
