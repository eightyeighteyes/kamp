"""One process sends every MusicBrainz request the daemon makes (KAMP-861).

Placeholder for the broker; the allowlist comes first so the tagger's
transport seam can be checked against it.
"""

from __future__ import annotations

#: The musicbrainzngs functions the broker will call. Both ends check it:
#: the client refuses to send anything else, and the server never calls a
#: name outside it. ``get_recording_by_id`` is tier 0's (AcoustID).
ALLOWED: frozenset[str] = frozenset(
    {
        "search_recordings",
        "search_releases",
        "get_release_by_id",
        "get_recording_by_id",
    }
)
