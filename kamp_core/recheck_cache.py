"""The server's Re-check preview cache (KAMP-863).

Apply writes exactly what the preview showed, from the preview's own
lookup, so it never asks MusicBrainz a second time (an album search is
up to about 17 requests at 1/s, and a second search could choose another
release). The client names an entry by the preview's opaque token and
never sends the lookup back (KAMP-554: a client can only name what the
server holds). A miss is ``preview_expired``, never a silent re-plan.

**Two pools.** ``kamp recheck --all --apply`` previews and applies one
unit at a time, so it needs one live entry; a pool of its own means a long
CLI run can never evict a preview the user is looking at in the UI.

Sizing is a guess, to revisit with real use (KAMP-863 review F11/F13): an
entry holds one release's parsed values, the ranking's scores and three
candidates as JSON, a few tens of KB for a normal album, so the UI pool's
16 entries stay well under a megabyte. 30 minutes covers a user reading a
long preview; 10 minutes covers the CLI's preview-then-apply of one unit.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Literal, Mapping

from .recheck import RecheckUnit
from .recheck_lookup_types import RecheckLookup

Origin = Literal["ui", "cli"]

#: (entries, seconds) per origin.
POOLS: Mapping[str, tuple[int, float]] = {
    "ui": (16, 30 * 60.0),
    "cli": (2, 10 * 60.0),
}


@dataclass(frozen=True)
class CachedPreview:
    """What an apply of one preview needs, held only by the server."""

    unit: RecheckUnit
    lookup: RecheckLookup | None
    plan: Mapping[str, Any]
    origin: str
    expires: float


class RecheckPreviewCache:
    """Previews by token, LRU per origin pool, each entry with an expiry."""

    def __init__(
        self,
        pools: Mapping[str, tuple[int, float]] = POOLS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.pools = dict(pools)
        self.clock = clock
        self._items: dict[str, OrderedDict[str, CachedPreview]] = {
            origin: OrderedDict() for origin in self.pools
        }
        self._lock = threading.Lock()

    def put(
        self,
        token: str,
        *,
        unit: RecheckUnit,
        lookup: RecheckLookup | None,
        plan: Mapping[str, Any],
        origin: str,
    ) -> None:
        size, ttl = self.pools[origin]
        entry = CachedPreview(unit, lookup, plan, origin, self.clock() + ttl)
        with self._lock:
            pool = self._items[origin]
            pool[token] = entry
            pool.move_to_end(token)
            while len(pool) > size:
                pool.popitem(last=False)

    def get(self, token: str) -> CachedPreview | None:
        """The live entry for *token* in any pool, or None."""
        now = self.clock()
        with self._lock:
            for pool in self._items.values():
                entry = pool.get(token)
                if entry is None:
                    continue
                if entry.expires < now:
                    del pool[token]
                    continue
                return entry
        return None

    def pop(self, token: str) -> None:
        """Forget *token* everywhere (it was applied)."""
        with self._lock:
            for pool in self._items.values():
                pool.pop(token, None)

    def __len__(self) -> int:
        with self._lock:
            return sum(len(p) for p in self._items.values())
