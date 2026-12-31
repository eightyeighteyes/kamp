"""The top-level views the UI may persist as ``ui.active_view``.

One set for both allowlists: the server's POST validation and the config
key's choices. They used to be two hand-kept tuples, and a view missing from
either silently reverted to Library on relaunch. This module has no imports so
``kamp_daemon.config`` (loaded by spawn workers) can use it without pulling
in FastAPI, and ``kamp_core.server`` can use it without importing
``kamp_daemon`` at module level.

The TypeScript twin is ``ActiveView`` in ``kamp_ui/src/renderer/src/api/client.ts``.
"""

ACTIVE_VIEWS: frozenset[str] = frozenset(
    {
        "home",
        "library",
        "review",
        "playlists",
        "now-playing",
        "downloads",
        "crate",
        "wishlist",
    }
)
