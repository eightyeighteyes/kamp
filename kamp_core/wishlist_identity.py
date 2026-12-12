"""How a wishlist track is addressed, and which album pages may be fetched.

KAMP-804 chose the storage model: a wishlist track played or queued gets real
``tracks`` / ``track_sources`` / ``track_stats`` rows and no ``albums`` row.
Its source carries:

* ``provider = 'bandcamp_wishlist'``;
* ``provider_item_id = '<type><tralbum_id>'``, e.g. ``a1003242287``. Never
  numeric, so the view's derived ``sale_item_id`` can't equal a real sale id;
  the scan's reconcile and the v46 collapse key on that column;
* ``uri = bandcamp://wishlist/<type><tralbum_id>/<position>``. The first
  segment is not numeric, so an older resolver can't read a tralbum id as an
  owned sale id and refresh against the wrong album (the KAMP-804 probe). The
  last is the track's 1-based page position, distinct by construction;
  ``track_num`` can repeat on a page.

Lives in ``kamp_core`` because the resolver and the art route (server) and
``WishlistTracklists`` (daemon) all need it, and kamp_core can't import
kamp_daemon.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from kamp_core.proxy_hosts import (
    ALLOWED_PROXY_HOSTS,
    proxy_host_allowed,
    strict_https_host,
)

if TYPE_CHECKING:  # pragma: no cover - types only
    from kamp_core.library import LibraryIndex

WISHLIST_PROVIDER = "bandcamp_wishlist"

_URI = re.compile(r"^wishlist/([at])(\d+)/([1-9]\d*)$")


def provider_item_id(tralbum_type: str, tralbum_id: str) -> str:
    return f"{tralbum_type}{tralbum_id}"


def wishlist_track_uri(tralbum_type: str, tralbum_id: str, position: int) -> str:
    return f"bandcamp://wishlist/{tralbum_type}{tralbum_id}/{position}"


def parse_wishlist_uri(uri: str) -> tuple[str, str, int] | None:
    """``(tralbum_type, tralbum_id, position)`` for a wishlist track URI, else None.

    Tolerates the slash forms Path() produces (``bandcamp:/`` on POSIX,
    ``bandcamp:\\`` on Windows), as ``_canonical_track_uri`` does.
    """
    if not uri.startswith("bandcamp:"):
        return None
    rest = uri.split("bandcamp:", 1)[1].lstrip("/\\").replace("\\", "/")
    match = _URI.match(rest)
    if match is None:
        return None
    return match.group(1), match.group(2), int(match.group(3))


def wishlist_url_allowed(index: "LibraryIndex", url: str) -> bool:
    """True if a wishlist album page at *url* may be fetched.

    The relay validator's own rule (KAMP-638/813): Bandcamp's hosts, or the
    exact custom domain of a wishlist row a walk has stamped. On macOS dev
    requests go direct, not through the relay, so this is the only gate there.
    One function for the page fetch and the stream refresh alike.
    """
    host = strict_https_host(url)
    return host is not None and proxy_host_allowed(
        host, ALLOWED_PROXY_HOSTS, index.wishlist_album_hosts()
    )
