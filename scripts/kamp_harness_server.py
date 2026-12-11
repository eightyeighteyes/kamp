"""Serve the real Kamp app on a scratch state dir, with no daemon (KAMP-807).

Usage:
    .venv/bin/python scripts/kamp_harness_server.py --home <scratch dir> \
        [--disconnected] [--seed-wishlist N] [--port 47483]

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
"""

from __future__ import annotations

import argparse
import asyncio
import io
import os
import secrets
import socket
import sys
import time
from email.utils import formatdate
from pathlib import Path
from typing import Any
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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--home", type=Path, required=True)
    ap.add_argument("--port", type=int, default=47483)
    ap.add_argument("--disconnected", action="store_true")
    ap.add_argument("--seed-wishlist", type=int, default=0)
    args = ap.parse_args()

    home = args.home.resolve()
    real_home = Path(os.path.expanduser("~")).resolve()
    if home == real_home or home in real_home.parents:
        _refuse(f"--home {home} is (or contains) the real home directory")
    if not _port_free(args.port):
        _refuse(f"port {args.port} is in use; quit Kamp first")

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

    db_path = state / "library.db"
    fresh = not db_path.exists()
    index = LibraryIndex(db_path)
    if fresh and args.seed_wishlist:
        _seed_wishlist(index, args.seed_wishlist)

    token_file = state / ".token"
    if not token_file.exists():
        token_file.write_text(secrets.token_hex(32))
        token_file.chmod(0o600)
    token = token_file.read_text().strip()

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
        queue=PlaybackQueue(),
        library_path=music,
        ui_active_view=index.get_setting("ui.active_view") or "library",
        on_ui_state_set=_on_ui_state_set,
        config_values={
            "bandcamp.connected": not args.disconnected,
            "paths.library": str(music),
        },
        art_cache_dir=state / "art_cache",
        auth_token=token,
    )

    control: dict[str, float] = {"config_delay": 0.0}

    @app.middleware("http")
    async def _delay_config(request: Request, call_next: Any) -> Any:
        if request.url.path == "/api/v1/config" and control["config_delay"] > 0:
            await asyncio.sleep(control["config_delay"])
        return await call_next(request)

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
        f" connected={not args.disconnected} fresh_db={fresh}",
        flush=True,
    )
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
