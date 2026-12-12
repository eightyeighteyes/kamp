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
from pydantic import BaseModel

from kamp_core.discovery_api import (
    _WISHLIST_STATUS,
    ART_SIZES,
    DEFAULT_ART_SIZE,
    _fetch_art_bytes,
    cached_art_response,
)
from kamp_core.proxy_hosts import strict_https_host

if TYPE_CHECKING:  # pragma: no cover - types only
    from kamp_core.library import LibraryIndex

logger = logging.getLogger(__name__)

#: WebSocket event name. Carries the whole list, like ``discovery.crate``: a
#: reconnecting client needs no replay, only the REST snapshot.
WISHLIST_EVENT = "wishlist.items"


class MaterializeRequest(BaseModel):
    """Body of POST /api/v1/wishlist/materialize (KAMP-809)."""

    tralbum_id: str
    tralbum_type: str = "a"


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


def wishlist_art_response(
    index: "LibraryIndex",
    art_cache_dir: Path | None,
    tralbum_id: str,
    tralbum_type: str,
    *,
    size: int = DEFAULT_ART_SIZE,
    fetch: Callable[[str], bytes | None] | None = None,
) -> Response:
    """Serve one wishlist release's cover, from the cache or the art CDN.

    Shared by the wishlist grid's art route and the library art route, which
    serves it for a materialized wishlist track on Now Playing and the queue
    (KAMP-809), so both read the same file. The URL is built here from the
    stored numeric art id, never taken from stored data or the client, so there
    is no host to validate. Every failure is a 404: callers draw a placeholder.
    """
    if art_cache_dir is None:
        raise HTTPException(status_code=404, detail="No art found")
    art_id = index.wishlist_art_id(tralbum_id, tralbum_type)
    if art_id is None or not _ART_ID.match(art_id):
        raise HTTPException(status_code=404, detail="No art found")
    url = f"https://f4.bcbits.com/img/a{art_id}_{size}.jpg"
    # Shares the Crate's cache directory: the URL is the key, so an album
    # that is both a crate pick and wishlisted is cached once.
    return cached_art_response(
        url, art_cache_dir / "discovery", fetch or _fetch_art_bytes
    )


def register_wishlist_routes(
    app: FastAPI,
    *,
    index: "LibraryIndex",
    broadcast: Callable[[dict[str, Any]], None],
    art_cache_dir: Path | None = None,
    fetch_bytes: Callable[[str], bytes | None] | None = None,
    tracks: Callable[[str, str], dict[str, Any]] | None = None,
    materialize: Callable[[str, str], dict[str, Any]] | None = None,
    remove: Callable[[str, str], str] | None = None,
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

    @app.get("/api/v1/wishlist/tracks")
    def get_wishlist_tracks(tralbum_id: str, tralbum_type: str = "a") -> dict[str, Any]:
        """One wishlist album's track list, fetched when its page opens (KAMP-808).

        *tracks* is the daemon's ``WishlistTracklists`` behind a plain-dict
        adapter (``kamp_core`` cannot import ``kamp_daemon``). A sync def, so
        the page fetch runs on the threadpool, not the event loop.

        Two things never cross into the renderer: a track's ``stream_url`` (a
        signed CDN URL, only KAMP-809's resolver may use it), and an
        ``item_url`` that fails the relay's strict parse. ``buy_url`` is the
        vetted form, so remote data reaches ``openExternal`` only as a plain
        https URL on a real DNS host.
        """
        if tracks is None:
            # No provider (a test app, or a daemon built without Bandcamp):
            # still a 404 for a row that doesn't exist.
            if index.wishlist_item(tralbum_id, tralbum_type) is None:
                raise HTTPException(status_code=404, detail="Not on the wishlist")
            return {"status": "not_connected", "tracks": [], "buy_url": None}

        result = tracks(tralbum_id, tralbum_type)
        if result.get("status") == "not_found":
            raise HTTPException(status_code=404, detail="Not on the wishlist")
        url = str(result.get("item_url") or "")
        # KAMP-814: Bandcamp's page calls every streamable track playable; Kamp
        # stops at the limit, so a track at it reads 'capped' here.
        capped = index.wishlist_capped_positions(tralbum_id, tralbum_type)

        def _status(t: dict[str, Any]) -> Any:
            if t.get("status") == "playable" and t.get("position") in capped:
                return "capped"
            return t.get("status")

        return {
            "status": result.get("status", "unavailable"),
            "retry_after": float(result.get("retry_after") or 0.0),
            "reason": str(result.get("reason") or ""),
            "buy_url": url if strict_https_host(url) else None,
            # A whitelist, not a blocklist: a field added to the daemon's
            # track later must be chosen to reach the renderer.
            "tracks": [
                {
                    **{
                        k: t.get(k)
                        for k in ("position", "track_num", "title", "duration")
                    },
                    "status": _status(t),
                }
                for t in result.get("tracks") or []
            ],
        }

    @app.post("/api/v1/wishlist/materialize")
    def materialize_wishlist(req: MaterializeRequest) -> dict[str, Any]:
        """Give a wishlist album's tracks real rows, for the queue (KAMP-809).

        The renderer then plays or queues the returned ids through the
        existing id-based queue endpoints, so the queue, restore, lookahead and
        scrobbling need nothing wishlist-specific. *materialize* is the
        daemon's ``WishlistTracklists.materialize`` (it reuses the page the
        album view already fetched). A sync def: the fetch, if any, runs on the
        threadpool.
        """
        if materialize is None:
            if index.wishlist_item(req.tralbum_id, req.tralbum_type) is None:
                raise HTTPException(status_code=404, detail="Not on the wishlist")
            return {"status": "not_connected", "tracks": []}
        result = materialize(req.tralbum_id, req.tralbum_type)
        if result.get("status") == "not_found":
            raise HTTPException(status_code=404, detail="Not on the wishlist")
        return {
            "status": result.get("status", "unavailable"),
            "retry_after": float(result.get("retry_after") or 0.0),
            "reason": str(result.get("reason") or ""),
            "tracks": [
                {k: t.get(k) for k in ("id", "position", "track_num", "status")}
                for t in result.get("tracks") or []
            ],
        }

    @app.get("/api/v1/wishlist/references")
    def get_wishlist_references(
        tralbum_id: str, tralbum_type: str = "a"
    ) -> dict[str, int]:
        """How many of a release's tracks sit in how many playlists (KAMP-811).

        The view asks before a removal, so it can say "N tracks are in M
        playlists. They'll stay there, unavailable." A read of local rows only.
        """
        n_tracks, n_playlists = index.wishlist_playlist_references(
            tralbum_id, tralbum_type
        )
        return {"tracks": n_tracks, "playlists": n_playlists}

    @app.post("/api/v1/wishlist/remove")
    def remove_from_wishlist(req: MaterializeRequest) -> dict[str, Any]:
        """Take a release off the Bandcamp wishlist, then out of Kamp (KAMP-811).

        *remove* is the daemon's ``remove_wishlist_row`` behind the session and
        walker. Bandcamp is asked first and the local rows change only after it
        confirms, so a refusal leaves everything as it was. A refusal is the
        Crate's status for the same reason (``_WISHLIST_STATUS``), with the
        machine reason as the detail: the renderer writes the words. A sync def,
        so the two Bandcamp requests run on the threadpool.
        """
        if remove is None:
            raise HTTPException(status_code=503, detail="not_connected")
        reason = remove(req.tralbum_id, req.tralbum_type)
        if reason != "ok":
            status = 404 if reason == "not_found" else _WISHLIST_STATUS.get(reason, 502)
            raise HTTPException(status_code=status, detail=reason)
        _publish()
        return {"ok": True}

    @app.get("/api/v1/wishlist/art")
    def get_wishlist_art(
        tralbum_id: str, tralbum_type: str = "a", s: int = DEFAULT_ART_SIZE
    ) -> Response:
        """Proxy and cache one wishlist cover from the Bandcamp art CDN."""
        if s not in ART_SIZES:
            raise HTTPException(status_code=400, detail=f"Unsupported art size: {s}")
        return wishlist_art_response(
            index, art_cache_dir, tralbum_id, tralbum_type, size=s, fetch=fetch_bytes
        )
