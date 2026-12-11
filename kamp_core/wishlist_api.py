"""Wishlist REST + WebSocket surface (KAMP-806).

The read side of the Bandcamp wishlist, for the Wishlist view (KAMP-807). It
lives in its own module for the same reason as :mod:`kamp_core.discovery_api`:
``create_app`` is already thousands of lines, so routes close over ``index`` and
a ``broadcast`` callable handed in by ``create_app``.

**Nothing here walks the wishlist.** The walk hits the ``fancollection``
endpoint family behind the KAMP-637/639 429 cascade, and this module has no
session, no governor and no import of :mod:`kamp_daemon` -- so a read cannot
start one even by accident. The rows arrive from the background walker in the
daemon (after each Bandcamp sync, and behind crate builds), and the daemon calls
``app.state.wishlist_publish`` when a walk may have changed them.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Callable, TYPE_CHECKING
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Response

from kamp_core.discovery_api import (
    ART_SIZES,
    DEFAULT_ART_SIZE,
    _fetch_art_bytes,
    cached_art_response,
)

if TYPE_CHECKING:  # pragma: no cover - types only
    from kamp_core.library import LibraryIndex

logger = logging.getLogger(__name__)

#: WebSocket event name. Carries the whole list, like ``discovery.crate``: a
#: reconnecting client needs no replay, only the REST snapshot.
WISHLIST_EVENT = "wishlist.items"

# item_art_id is remote data that ends up in a URL the daemon fetches.
_ART_ID = re.compile(r"^\d+$")


def _art_path(item: dict[str, Any]) -> str | None:
    """The proxy path for *item*'s cover, or None when it has no art id.

    A local path, not the CDN URL: the renderer CSP does not allow
    f4.bcbits.com, and Electron adds the auth token to local <img> requests.
    """
    if not _ART_ID.match(str(item.get("item_art_id") or "")):
        return None
    query = urlencode(
        {"tralbum_id": item["tralbum_id"], "tralbum_type": item["tralbum_type"]}
    )
    return f"/api/v1/wishlist/art?{query}"


def register_wishlist_routes(
    app: FastAPI,
    *,
    index: "LibraryIndex",
    broadcast: Callable[[dict[str, Any]], None],
    art_cache_dir: Path | None = None,
    fetch_bytes: Callable[[str], bytes | None] | None = None,
) -> None:
    """Register the wishlist routes on *app*.

    Exposes ``app.state.wishlist_publish``, which pushes the current snapshot to
    every client. The daemon calls it after a walk and after kamp's own
    wishlist writes.
    """

    def _snapshot() -> dict[str, Any]:
        """What both GET /api/v1/wishlist and the WS event carry.

        One function, so the two shapes agree by construction. ``walked_at`` is
        the last *complete* walk, or None if there has never been one, which
        lets the view tell "never loaded" from "empty" and show a stale state.
        """
        items = index.wishlist_items()
        for item in items:
            item["art_url"] = _art_path(item)
        return {"items": items, "walked_at": index.wishlist_walked_at()}

    def _publish() -> None:
        broadcast({"type": WISHLIST_EVENT, **_snapshot()})

    app.state.wishlist_publish = _publish

    @app.get("/api/v1/wishlist")
    def get_wishlist() -> dict[str, Any]:
        """The persisted wishlist, newest first, without owned releases.

        Reads the table and nothing else. See the module docstring for why a
        read must never walk, however stale ``walked_at`` is.
        """
        return _snapshot()

    _fetch = fetch_bytes or _fetch_art_bytes

    @app.get("/api/v1/wishlist/art")
    def get_wishlist_art(
        tralbum_id: str, tralbum_type: str = "a", s: int = DEFAULT_ART_SIZE
    ) -> Response:
        """Proxy and cache one wishlist cover from the Bandcamp art CDN.

        The URL is built here from the stored numeric art id, never taken from
        stored data or the client, so there is no host to validate. Every
        failure is a 4xx: the view draws a placeholder either way.
        """
        if s not in ART_SIZES:
            raise HTTPException(status_code=400, detail=f"Unsupported art size: {s}")
        if art_cache_dir is None:
            raise HTTPException(status_code=404, detail="No art found")
        art_id = index.wishlist_art_id(tralbum_id, tralbum_type)
        if art_id is None or not _ART_ID.match(art_id):
            raise HTTPException(status_code=404, detail="No art found")
        url = f"https://f4.bcbits.com/img/a{art_id}_{s}.jpg"
        # Shares the Crate's cache directory: the URL is the key, so an album
        # that is both a crate pick and wishlisted is cached once.
        return cached_art_response(url, art_cache_dir / "discovery", _fetch)
