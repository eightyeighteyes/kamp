"""Serve the real Kamp app on a scratch state dir, with no daemon (KAMP-807).

Usage:
    .venv/bin/python scripts/kamp_harness_server.py --home <scratch dir> \
        [--disconnected] [--seed-wishlist N] [--port 47483] \
        [--real-engine [--audio-port 47499]]

--real-engine (KAMP-809) swaps the mocked engine for a real mpv with no sound
device, wired with the daemon's own end-of-track, lookahead and restore code,
and seeds wishlist albums whose stream links point at a local tone server (see
scripts/harness_playback.py). scripts/verify_wishlist_playback.py drives it.

Why not just start a daemon: on macOS dev a daemon reads the Bandcamp session
from the Login Keychain whatever HOME says, and `core.start()` then runs a live
sync against the endpoint family that rate-limits hardest (claude.md, KAMP-806).
This runs the real `create_app` instead, over a real `LibraryIndex` on a fresh
synthetic DB, with:

* HOME pointed at the scratch dir, so the state dir, `.token` and art cache
  are scratch, and so is everything Electron main reads when it is launched
  with the same HOME;
* every outbound `requests` call refused, and the art CDN fetch replaced with
  a generated JPEG, so nothing reaches Bandcamp;
* `bandcamp.connected` set from a flag (no session involved);
* `ui.*` writes persisted to the DB and read back at startup, so a restart is a
  real restart of the persisted state;
* harness-only routes under `/__harness/` (defined here, never in the app).

Never point --home at a real home directory. The script refuses the caller's
own HOME and refuses to start if the port is already taken, because Electron
would then attach to whatever is there.

Harness routes (POST, JSON, same token as the API):
  /__harness/ping                     -> {"harness": true}
  /__harness/wishlist/walked-at       {"age_seconds": float | null}
  /__harness/wishlist/clear           -> clears rows and the stamp, publishes
  /__harness/wishlist/add             {"tralbum_id", "tralbum_type", ...}
  /__harness/config-delay             {"seconds": float}
  /__harness/buy                      {"tralbum_id", "sync"?: bool} -> own it;
                                      with sync, promote + upsert the album
                                      and fire library.changed (KAMP-826)

With --real-engine:
  /__harness/engine                   -> mpv's path and playlist, slot-1 url
  /__harness/audio/requests           -> every request mpv made to the tones
  /__harness/save-state               -> write the queue and position now
  /__harness/backdate                 {"track_id"} -> age its cached link
  /__harness/track-stats              {"ids"} -> play counts, source rows
"""

from __future__ import annotations

import argparse
import asyncio
import io
import os
import secrets
import socket
import sys
import threading
import time
from email.utils import formatdate
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

# Run as a plain script, so put the repo root on the path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _port_free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def _refuse(msg: str) -> None:
    sys.exit(f"kamp_harness_server: {msg}")


def _jpeg(seed: int) -> bytes:
    from PIL import Image

    img = Image.new(
        "RGB", (64, 64), ((seed * 53) % 256, (seed * 97) % 256, (seed * 31) % 256)
    )
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _seed_wishlist(index: Any, n: int) -> None:
    """N rows, newest first: every 25th a single track, two with no parseable
    date, and one the user already owns (it must never be shown)."""
    now = time.time()
    rows = []
    for i in range(n):
        tid = str(1_000_000 + i)
        rows.append(
            {
                "tralbum_id": tid,
                "tralbum_type": "t" if i % 25 == 24 else "a",
                "band_name": f"Harness Artist {i:04d}",
                "item_title": f"Harness Record {i:04d}",
                "item_url": f"https://harness-artist-{i}.bandcamp.com/album/r{i}",
                "item_art_id": str(2_000_000 + i),
                # i == 3 and i == 4 carry no usable date: they sort last.
                "added": (
                    ""
                    if i == 3
                    else (
                        "not a date"
                        if i == 4
                        else formatdate(now - i * 3600, usegmt=True)
                    )
                ),
            }
        )
    index.upsert_wishlist_items(rows, walked_at=now)
    index.set_wishlist_walked_at(now)
    # Owned: its tralbum_id is in the collection, so the API filters it out.
    index.upsert_collection_item(
        "9000000001",
        mode="remote",
        band_name="Harness Artist 0007",
        item_title="Harness Record 0007",
        tralbum_id=str(1_000_000 + 7),
        album_url="https://harness-artist-7.bandcamp.com/album/r7",
    )


# ---------------------------------------------------------------------------
# A fake Bandcamp for the album page (KAMP-808)
# ---------------------------------------------------------------------------

#: Seeded rows with pages of their own, so the harness can find them.
CUSTOM_WALKED = ("1900001", "https://music.harness-custom.com/album/walked")
CUSTOM_UNWALKED = ("1900002", "https://music.harness-unwalked.com/album/x")


def _tralbum_html(
    tracks: list[dict[str, Any]],
    item_type: str = "album",
    play_cap: int | None = None,
) -> str:
    import html as html_lib
    import json as json_lib

    blob: dict[str, Any] = {"item_type": item_type, "trackinfo": tracks}
    if play_cap is not None:
        # Bandcamp's own shape (KAMP-805).
        blob["play_cap_data"] = {
            "streaming_limits_enabled": True,
            "streaming_limit": play_cap,
        }
    return f'<div data-tralbum="{html_lib.escape(json_lib.dumps(blob), quote=True)}">'


def _stream(n: int) -> dict[str, str]:
    # A far-future ts keeps the cache's stream-expiry cap out of the way.
    return {"mp3-128": f"https://t4.bcbits.com/stream/h/mp3-128/{n}?ts=4102444800"}


class FakeClock:
    """The governor's clock, advanced by a harness route, so a 429 earned in
    one check never leaves a real cooldown behind for the next."""

    def __init__(self) -> None:
        self.t = 1000.0

    def now(self) -> float:
        return self.t

    def wait(self, timeout: float) -> bool:
        self.t += timeout
        return False


class FakeResponse:
    def __init__(self, text: str, status_code: int) -> None:
        self.text = text
        self.status_code = status_code


class FakeBandcamp:
    """Answers album-page GETs from canned pages and counts them.

    A plain object with ``.get``, never a ``requests.Session``: the server
    patches ``requests.Session.request`` to refuse every outbound call, and
    this must stay the only thing that "reaches" Bandcamp.
    """

    def __init__(self) -> None:
        self.pages: dict[str, str] = {}
        # Pages built per request (KAMP-809): each fetch signs fresh links.
        self.factories: dict[str, Any] = {}
        self.requests: list[str] = []
        self.rate_limited = False
        self._lock = threading.Lock()

    def get(self, url: str, timeout: int = 30) -> FakeResponse:
        with self._lock:
            self.requests.append(url)
        if self.rate_limited:
            return FakeResponse("", 429)
        if url in self.factories:
            return FakeResponse(self.factories[url](), 200)
        # Any seeded row without a page of its own gets a plain two-track page.
        body = self.pages.get(url) or _tralbum_html(
            [
                {
                    "track_num": 1,
                    "title": "Side A",
                    "duration": 201.0,
                    "file": _stream(1),
                },
                {
                    "track_num": 2,
                    "title": "Side B",
                    "duration": 187.0,
                    "file": _stream(2),
                },
            ]
        )
        return FakeResponse(body, 200)


def _register_pages(bc: FakeBandcamp) -> None:
    """Pages that exercise every track status and numbering rule. In memory,
    so registered on every start, restarts included."""
    bc.pages["https://harness-artist-0.bandcamp.com/album/r0"] = _tralbum_html(
        [
            {"track_num": 1, "title": "Plays", "duration": 200.0, "file": _stream(1)},
            {
                "track_num": 2,
                "title": "Artist Turned Off",
                "duration": 180.0,
                "file": None,
                "streaming": None,
                "unreleased_track": False,
            },
            {
                "track_num": 3,
                "title": "Coming Soon",
                "file": None,
                "unreleased_track": True,
            },
        ]
    )
    bc.pages["https://harness-artist-1.bandcamp.com/album/r1"] = _tralbum_html(
        [
            {"track_num": None, "title": f"Unnumbered {i}", "file": _stream(i)}
            for i in range(1, 4)
        ]
    )
    bc.pages["https://harness-artist-24.bandcamp.com/album/r24"] = _tralbum_html(
        [{"track_num": None, "title": "The Single", "file": _stream(1)}],
        item_type="track",
    )
    bc.pages[CUSTOM_WALKED[1]] = _tralbum_html(
        [{"track_num": 1, "title": "From A Custom Domain", "file": _stream(1)}]
    )


def _seed_custom_rows(index: Any) -> None:
    """Two custom-domain rows: one a walk stamped (trusted), one it didn't."""
    newest = formatdate(time.time() + 3600, usegmt=True)
    index.upsert_wishlist_items(
        [
            {
                "tralbum_id": CUSTOM_WALKED[0],
                "tralbum_type": "a",
                "band_name": "Custom Domain Artist",
                "item_title": "Walked Custom Record",
                "item_url": CUSTOM_WALKED[1],
                "added": newest,
            }
        ],
        walked_at=time.time(),
    )
    # No walk has seen this one: it carries a URL nobody authenticated.
    index.add_wishlist_item(
        CUSTOM_UNWALKED[0],
        "a",
        band_name="Unwalked Artist",
        item_title="Unwalked Custom Record",
        item_url=CUSTOM_UNWALKED[1],
    )


# ---------------------------------------------------------------------------
# Wishlist albums that really play (KAMP-809, --real-engine)
# ---------------------------------------------------------------------------

#: tralbum_id -> (title, one entry per track: "ok" plays, "missing" 404s).
PLAY_ALBUMS: dict[str, tuple[str, list[str]]] = {
    "1950001": ("Harness Play One", ["ok", "ok", "ok"]),
    "1950002": ("Harness Play Fail", ["ok", "missing", "ok"]),
    "1950003": ("Harness Play Refresh", ["ok", "ok"]),
    "1950004": ("Harness Play Restart", ["ok", "ok"]),
    # "unreleased" has no stream at all: a pre-order track.
    "1950005": ("Harness Play Preorder", ["ok", "unreleased"]),
    # KAMP-814: its page sets a streaming limit (PLAY_CAPS).
    "1950006": ("Harness Play Capped", ["ok", "ok"]),
    # KAMP-820: repeat single on a limited track.
    "1950007": ("Harness Play Repeat Capped", ["ok"]),
}

#: tralbum_id -> the page's streaming limit (play_cap_data), KAMP-814.
PLAY_CAPS: dict[str, int] = {"1950006": 1, "1950007": 2}


def play_album_url(tid: str) -> str:
    return f"https://harness-play-{tid}.bandcamp.com/album/p{tid}"


def tone_name(tid: str, position: int) -> str:
    return f"{tid}-{position}"


def _seed_play_albums(index: Any) -> None:
    newest = time.time() + 7200
    index.upsert_wishlist_items(
        [
            {
                "tralbum_id": tid,
                "tralbum_type": "a",
                "band_name": "Harness Player",
                "item_title": title,
                "item_url": play_album_url(tid),
                "item_art_id": str(3_000_000 + i),
                "added": formatdate(newest - i * 60, usegmt=True),
            }
            for i, (tid, (title, _tracks)) in enumerate(PLAY_ALBUMS.items())
        ],
        walked_at=time.time(),
    )


def _register_play_pages(bc: FakeBandcamp, audio: Any) -> None:
    """A page per playback album, built per request so every fetch signs
    fresh links (a nonce in each says which fetch it came from)."""
    from harness_playback import TRACK_SECONDS

    fetches: dict[str, int] = {}

    def factory(tid: str) -> Any:
        def build() -> str:
            fetches[tid] = fetches.get(tid, 0) + 1
            now = time.time()
            tracks = []
            for pos, kind in enumerate(PLAY_ALBUMS[tid][1], start=1):
                name = tone_name(tid, pos)
                track: dict[str, Any] = {
                    "track_num": pos,
                    "title": f"Play Track {pos}",
                    "duration": float(TRACK_SECONDS),
                }
                if kind == "unreleased":
                    track.update(file=None, unreleased_track=True)
                elif kind == "missing":
                    track["file"] = {"mp3-128": audio.missing_url(name, now)}
                else:
                    track["file"] = {
                        "mp3-128": audio.url(name, now, f"f{fetches[tid]}")
                    }
                tracks.append(track)
            return _tralbum_html(tracks, play_cap=PLAY_CAPS.get(tid))

        return build

    for tid in PLAY_ALBUMS:
        bc.factories[play_album_url(tid)] = factory(tid)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--home", type=Path, required=True)
    ap.add_argument("--port", type=int, default=47483)
    ap.add_argument("--disconnected", action="store_true")
    ap.add_argument("--seed-wishlist", type=int, default=0)
    # KAMP-809: a real mpv (no sound device) and a local stream server.
    ap.add_argument("--real-engine", action="store_true")
    # Fixed, so a link saved before a restart still names the server after it
    # and only its age decides whether it plays.
    ap.add_argument("--audio-port", type=int, default=47499)
    args = ap.parse_args()

    home = args.home.resolve()
    real_home = Path(os.path.expanduser("~")).resolve()
    if home == real_home or home in real_home.parents:
        _refuse(f"--home {home} is (or contains) the real home directory")
    if not _port_free(args.port):
        _refuse(f"port {args.port} is in use; quit Kamp first")
    if args.real_engine and not _port_free(args.audio_port):
        _refuse(f"audio port {args.audio_port} is in use")

    # Everything below resolves the state dir through HOME (kamp_daemon.config
    # _state_dir expands ~ at call time), so set it before any of it runs.
    os.environ["HOME"] = str(home)
    state = home / ".local" / "share" / "kamp"
    state.mkdir(parents=True, exist_ok=True)

    # No Bandcamp: refuse every outbound requests call.
    import requests

    def _no_network(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("kamp_harness_server: outbound network is disabled")

    # setattr rather than assignment: no type: ignore, whose need differs by
    # platform (claude.md, the mypy --platform lesson).
    setattr(requests.Session, "request", _no_network)

    # The art proxy binds its fetcher when the routes register, so patch first.
    import kamp_core.wishlist_api as wishlist_api
    import kamp_core.discovery_api as discovery_api

    def _fake_art(url: str) -> bytes | None:
        return _jpeg(abs(hash(url)) % 997)

    setattr(wishlist_api, "_fetch_art_bytes", _fake_art)
    setattr(discovery_api, "_fetch_art_bytes", _fake_art)

    import uvicorn
    from fastapi import Request

    from kamp_core.library import LibraryIndex
    from kamp_core.playback import PlaybackQueue, PlaybackState
    from kamp_core.server import create_app

    from kamp_daemon.bandcamp_ratelimit import BandcampGovernor
    from kamp_daemon.discovery_sources import BandcampDiscoverySource
    from kamp_daemon.wishlist import WishlistTracklists

    db_path = state / "library.db"
    fresh = not db_path.exists()
    index = LibraryIndex(db_path)
    bandcamp = FakeBandcamp()
    _register_pages(bandcamp)
    if fresh and args.seed_wishlist:
        _seed_wishlist(index, args.seed_wishlist)
        _seed_custom_rows(index)

    audio: Any = None
    if args.real_engine:
        from harness_playback import AudioServer, make_tones

        audio_dir = home / "audio"
        make_tones(
            audio_dir,
            [
                tone_name(tid, pos)
                for tid, (_t, kinds) in PLAY_ALBUMS.items()
                for pos, kind in enumerate(kinds, start=1)
                if kind != "unreleased"
            ],
        )
        audio = AudioServer(args.audio_port, audio_dir)
        _register_play_pages(bandcamp, audio)
        # Also when the DB came from a mock-engine run (a CDP driver phase
        # before this one shares the scratch home), which never seeded them.
        if fresh or index.wishlist_item(next(iter(PLAY_ALBUMS)), "a") is None:
            _seed_play_albums(index)

    # KAMP-808: the real WishlistTracklists over the real discovery source and
    # parser. Only the session is fake, and the governor's clock.
    gov_clock = FakeClock()
    governor = BandcampGovernor(clock=gov_clock)

    def _source() -> Any:
        if args.disconnected:
            return None
        # cast: FakeBandcamp is deliberately not a requests.Session (that class
        # is patched to refuse everything); it only has the .get the source uses.
        return BandcampDiscoverySource(cast(Any, bandcamp), governor=governor)

    tracklists = WishlistTracklists(index, _source)

    # KAMP-811: the real remove_wishlist_row, with only the Bandcamp write
    # replaced. The write's own protocol (page GET, crumbs, form POST) has
    # unit tests against canned pages; this checks Kamp's side of a removal.
    from kamp_daemon.discovery import SAVE_REMOTE
    from kamp_daemon.discovery_sources import RateLimitedError
    from kamp_daemon.wishlist import remove_wishlist_row

    class _FakeWishlistWriter:
        capabilities = frozenset({SAVE_REMOTE})

        def __init__(self) -> None:
            self.removals: list[str] = []

        def unsave_remote(self, candidate: Any, **_kw: Any) -> bool:
            if bandcamp.rate_limited:
                raise RateLimitedError("harness: rate limited")
            self.removals.append(candidate.provider_item_id)
            return True

    writer = _FakeWishlistWriter()

    def _remove(tid: str, ttype: str) -> str:
        if args.disconnected:
            return remove_wishlist_row(None, index, tid, ttype)
        return remove_wishlist_row(writer, index, tid, ttype)

    token_file = state / ".token"
    if not token_file.exists():
        token_file.write_text(secrets.token_hex(32))
        token_file.chmod(0o600)
    token = token_file.read_text().strip()

    queue = PlaybackQueue()
    engine: Any
    if args.real_engine:
        from harness_playback import HeadlessEngine, wire_engine

        from kamp_core.server import resolve_lookahead_uri, resolve_playback_uri

        engine = HeadlessEngine("mpv", metering=False)

        # The daemon's resolver, with the wishlist refresh it passes. No HEAD
        # check: the stream server is http://, which the check skips anyway.
        def _resolve(t: Any) -> str:
            return resolve_playback_uri(
                t, index, None, None, refresh_wishlist_stream=tracklists.refresh_stream
            )

        def _resolve_next(t: Any, playing_id: int | None) -> str | None:
            return resolve_lookahead_uri(
                t,
                index,
                None,
                None,
                refresh_wishlist_stream=tracklists.refresh_stream,
                playing_id=playing_id,
            )

        wire_engine(
            engine=engine,
            queue=queue,
            index=index,
            resolve=_resolve,
            resolve_next=_resolve_next,
        )
    else:
        engine = MagicMock()
        engine.state = PlaybackState()
        engine.current_position.side_effect = lambda: engine.state.position

    def _on_ui_state_set(key: str, value: str) -> None:
        index.set_setting(key, value)

    # A configured library path keeps the renderer past onboarding, which it
    # decides from paths.library once the splash clears.
    music = home / "Music"
    music.mkdir(exist_ok=True)

    app = create_app(
        index=index,
        engine=engine,
        queue=queue,
        library_path=music,
        ui_active_view=index.get_setting("ui.active_view") or "library",
        on_ui_state_set=_on_ui_state_set,
        config_values={
            "bandcamp.connected": not args.disconnected,
            "paths.library": str(music),
        },
        art_cache_dir=state / "art_cache",
        auth_token=token,
        wishlist_tracks=lambda tid, ttype: tracklists.get(tid, ttype).to_dict(),
        wishlist_materialize=tracklists.materialize,
        wishlist_remove=_remove,
        refresh_wishlist_stream=tracklists.refresh_stream,
    )

    if args.real_engine:
        _real_engine_routes(app, index, queue, engine, audio)
        # The daemon pushes track.changed after each advance (its notify
        # wrapper); the renderer's queue panel follows that event.
        inner = engine.on_track_end

        def _notify(had_lookahead: bool) -> None:
            inner(had_lookahead)
            app.state.notify_track_changed()

        engine.on_track_end = _notify

        from kamp_daemon.queue_state import restore_saved_queue

        # The daemon's restore, through the same resolver (KAMP-809).
        restore_saved_queue(index, queue, engine, resolve=_resolve)
        if queue.current() is not None:
            engine.preload_next(queue.peek_next())

    control: dict[str, float] = {"config_delay": 0.0, "tracks_hits": 0}

    @app.middleware("http")
    async def _delay_config(request: Request, call_next: Any) -> Any:
        if request.url.path == "/api/v1/config" and control["config_delay"] > 0:
            await asyncio.sleep(control["config_delay"])
        # Renderer-side reuse is invisible in Bandcamp request counts (the
        # daemon caches too), so count the renderer's own calls here.
        if request.url.path == "/api/v1/wishlist/tracks":
            control["tracks_hits"] += 1
        return await call_next(request)

    @app.post("/__harness/tracks-hits")
    def _tracks_hits() -> dict[str, Any]:
        return {"count": int(control["tracks_hits"])}

    def _publish() -> None:
        app.state.wishlist_publish()

    @app.post("/__harness/ping")
    def _ping() -> dict[str, Any]:
        return {"harness": True, "home": str(home)}

    @app.post("/__harness/wishlist/walked-at")
    def _walked_at(body: dict[str, Any]) -> dict[str, Any]:
        age = body.get("age_seconds")
        if age is None:
            index._conn.execute(
                "DELETE FROM settings WHERE key = ?", ("bandcamp.wishlist_walked_at",)
            )
            index._conn.commit()
        else:
            index.set_wishlist_walked_at(time.time() - float(age))
        _publish()
        return {"walked_at": index.wishlist_walked_at()}

    @app.post("/__harness/wishlist/clear")
    def _clear() -> dict[str, Any]:
        index.clear_wishlist()
        _publish()
        return {"ok": True}

    @app.post("/__harness/bandcamp/requests")
    def _bc_requests(body: dict[str, Any]) -> dict[str, Any]:
        """Album-page GETs so far, optionally only those for one URL."""
        url = body.get("url")
        hits = [u for u in bandcamp.requests if url is None or u == url]
        return {"count": len(hits)}

    @app.post("/__harness/record-play")
    def _record_play(body: dict[str, Any]) -> dict[str, Any]:
        """One complete play of a track, as a clean end records it (KAMP-819)."""
        track = index.get_track_by_id(int(body["track_id"]))
        if track is None:
            return {"ok": False}
        index.record_track_started(track.file_path)
        index.record_played(track.file_path)
        _publish()
        return {"ok": True}

    @app.post("/__harness/bandcamp/removals")
    def _bc_removals() -> dict[str, Any]:
        """Wishlist removals Bandcamp was asked for (KAMP-811)."""
        return {"removals": list(writer.removals)}

    @app.post("/__harness/bandcamp/rate-limit")
    def _bc_rate_limit(body: dict[str, Any]) -> dict[str, Any]:
        bandcamp.rate_limited = bool(body.get("on"))
        return {"rate_limited": bandcamp.rate_limited}

    @app.post("/__harness/governor/advance")
    def _gov_advance(body: dict[str, Any]) -> dict[str, Any]:
        gov_clock.t += float(body.get("seconds") or 0)
        return {"blocked_for": governor.blocked_for("album_page")}

    @app.post("/__harness/buy")
    def _buy(body: dict[str, Any]) -> dict[str, Any]:
        """Record a purchase the way the sync does, then push the snapshot.

        With ``sync: true``, also do what the stream sync does next for the
        new sale item (KAMP-826): promote the wishlist tracks (KAMP-812),
        upsert the owned album's tracks over them, and fire library.changed
        the way the daemon's on_tracks_indexed does.
        """
        tid = str(body["tralbum_id"])
        sid = f"9{tid}"
        index.upsert_collection_item(
            sid,
            mode="remote",
            tralbum_id=tid,
            album_url="https://x.bandcamp.com/a",
        )
        promoted = 0
        if body.get("sync"):
            promoted = _sync_purchase(index, sid, tid)
            app.state.notify_library_changed()
        _publish()
        return {"ok": True, "promoted": promoted}

    @app.post("/__harness/wishlist/add")
    def _add(body: dict[str, Any]) -> dict[str, Any]:
        index.upsert_wishlist_items([body], walked_at=time.time())
        _publish()
        return {"ok": True}

    @app.post("/__harness/config-delay")
    def _config_delay(body: dict[str, Any]) -> dict[str, Any]:
        control["config_delay"] = float(body.get("seconds") or 0)
        return {"ok": True}

    print(
        f"kamp_harness_server: home={home} port={args.port}"
        f" connected={not args.disconnected} fresh_db={fresh}"
        f" real_engine={args.real_engine}",
        flush=True,
    )
    if args.real_engine:
        # A shutdown hook, not a finally: uvicorn re-raises SIGTERM after it
        # stops, which ends the process before a finally after run() could
        # run, and every stop left its mpv behind.
        app.router.on_shutdown.append(engine.shutdown)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    return 0


def _sync_purchase(index: Any, sid: str, tid: str) -> int:
    """The stream sync's handling of a bought wishlist album, for an album.

    Promotes the materialized wishlist tracks onto ``bandcamp://<sid>/<n>``,
    then upserts the owned album's tracks there, as ``sync_collection_stream``
    does. The owned names are the wishlist row's, as Bandcamp's collection
    reports them. Returns the number of tracks promoted.
    """
    from kamp_core.library import Track
    from kamp_core.wishlist_identity import WISHLIST_PROVIDER, provider_item_id

    item = index.wishlist_item(tid, "a", include_owned=True)
    rows = index._conn.execute(
        "SELECT t.track_number, t.title, s.duration FROM track_sources s"
        " JOIN tracks t ON t.id = s.track_id"
        " WHERE s.provider = ? AND s.provider_item_id = ?",
        (WISHLIST_PROVIDER, provider_item_id("a", tid)),
    ).fetchall()
    promoted = int(index.promote_wishlist_tracks(sid, tid, "a", time.time()))
    owned = [
        Track(
            file_path=Path(f"bandcamp://{sid}/{int(r['track_number'])}"),
            title=str(r["title"]),
            artist=str(item["band_name"]),
            album_artist=str(item["band_name"]),
            album=str(item["item_title"]),
            release_date="",
            track_number=int(r["track_number"]),
            disc_number=1,
            ext="mp3",
            embedded_art=False,
            mb_release_id="",
            mb_recording_id="",
            source="bandcamp",
            date_added=time.time(),
            is_available=True,
            duration=float(r["duration"] or 0.0),
        )
        for r in rows
    ]
    index.upsert_many(owned)
    return promoted


def _real_engine_routes(
    app: Any, index: Any, queue: Any, engine: Any, audio: Any
) -> None:
    """Harness routes for --real-engine: read mpv and the stream server, and
    set up the states a check needs."""
    from harness_playback import mpv_get

    from kamp_core.wishlist_identity import parse_wishlist_uri
    from kamp_daemon.queue_state import QueueStateWriter

    @app.post("/__harness/engine")
    def _engine() -> dict[str, Any]:
        playlist = mpv_get(engine, "playlist") or []
        return {
            "path": mpv_get(engine, "path"),
            "playlist": [e.get("filename") for e in playlist],
            "lookahead_url": getattr(engine, "_lookahead_url"),
            "playing": engine.state.playing,
            "last_end_reason": engine.last_end_reason,
        }

    @app.post("/__harness/audio/requests")
    def _audio_requests() -> dict[str, Any]:
        return {"requests": audio.log()}

    @app.post("/__harness/save-state")
    def _save_state() -> dict[str, Any]:
        """What the daemon's state saver writes, now, instead of within 5 s."""
        QueueStateWriter(index, queue).tick()
        current = queue.current()
        if current is not None:
            index.save_player_state(current.id, engine.state.position)
        return {"ok": True}

    @app.post("/__harness/backdate")
    def _backdate(body: dict[str, Any]) -> dict[str, Any]:
        """Age a track's cached stream link past expiry, as two days closed would."""
        tid = int(body["track_id"])
        row = index._conn.execute(
            "SELECT id, uri FROM track_sources WHERE track_id = ? AND kind = 'stream'",
            (tid,),
        ).fetchone()
        ref = parse_wishlist_uri(str(row["uri"]))
        assert ref is not None, row["uri"]
        _type, tralbum_id, position = ref
        stale = audio.url(
            tone_name(tralbum_id, position), time.time() - 2 * 86400, "stale"
        )
        index.update_stream_url_for_source(int(row["id"]), stale, 1.0)
        return {"stale_url": stale}

    @app.post("/__harness/rebuild-fts")
    def _rebuild_fts() -> dict[str, Any]:
        """What the scanner does after every scan, now (KAMP-810)."""
        index._rebuild_fts()
        index._conn.commit()
        return {"ok": True}

    @app.post("/__harness/track-stats")
    def _track_stats(body: dict[str, Any]) -> dict[str, Any]:
        ids = [int(i) for i in body["ids"]]
        marks = ",".join("?" * len(ids))
        counts = {
            int(r["id"]): int(r["play_count"] or 0)
            for r in index._conn.execute(
                f"SELECT id, play_count FROM tracks_with_stats WHERE id IN ({marks})",
                ids,
            )
        }
        sources = index._conn.execute(
            f"SELECT COUNT(*) FROM track_sources WHERE track_id IN ({marks})", ids
        ).fetchone()[0]
        return {"play_counts": counts, "sources": int(sources)}


if __name__ == "__main__":
    sys.exit(main())
