"""What Re-check's MusicBrainz lookup found for one unit (KAMP-863).

Pure and picklable: the preview child builds a :class:`RecheckLookup`, the
server keeps it in its preview cache, and the apply child re-plans from it,
so applying a preview never asks MusicBrainz again (an album search is up to
about 17 requests at 1/s, KAMP-856, and a second search could pick another
release than the one the user was shown).

Holds the release's parsed values, never the musicbrainzngs dict, so a
cache entry stays small (KAMP-863 review F11): one ``ReleaseValues``, the
KAMP-76 ranking's scores, and the review's top three candidates as JSON.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Mapping

if TYPE_CHECKING:  # pragma: no cover - types only
    from .album_evidence import LookupOutcome, MatchSource, ReleaseValues
    from .release_scoring import ReleaseRanking


@dataclass(frozen=True)
class RecheckLookup:
    """One unit's lookup: the match the evidence model weighs, or why none.

    *lookup* is how a lookup that found nothing ended (``none``, ``failed``
    or ``refused``, ``album_evidence.LookupOutcome``). *requested* is False
    when nothing was sent at all (the MusicBrainz cooldown, KAMP-808): such
    a lookup must never start or extend the cooldown.
    """

    lookup: "LookupOutcome" = "none"
    ranking: "ReleaseRanking | None" = None
    release: "ReleaseValues | None" = None
    source: "MatchSource" = ""
    #: rel path -> (disc, position) on the release, for the paired files.
    pairing: Mapping[str, tuple[int, int]] | None = None
    #: The review's candidates (``curation_proposal.candidates_json``).
    candidates: tuple[Mapping[str, Any], ...] = ()
    requested: bool = True
    musicbrainz_available: bool = True
    #: Seconds until MusicBrainz may be asked again (0 when it may now).
    retry_after: float = 0.0

    @property
    def matched(self) -> bool:
        return self.ranking is not None and self.release is not None

    @property
    def release_mbid(self) -> str:
        return self.release.mbid if self.release is not None else ""

    @classmethod
    def unavailable(cls, retry_after: float) -> "RecheckLookup":
        """MusicBrainz is cooling down: nothing sent, the album is held."""
        return cls(
            lookup="failed",
            requested=False,
            musicbrainz_available=False,
            retry_after=retry_after,
        )
