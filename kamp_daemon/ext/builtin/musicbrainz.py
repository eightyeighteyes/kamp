"""First-party tagger: MusicBrainz metadata lookup.

Wraps the lookup logic in kamp_daemon.tagger using the public BaseTagger API.
Writing tags to audio files stays with the pipeline host (pipeline_impl.py)
— this extension only resolves metadata and returns enriched TrackMetadata.

AcoustID fingerprinting (tagger.py tier-0) is skipped because it requires
reading audio file data, which extensions do not have access to.
``tagger.choose_release`` is used instead: one album search the files confirm
completely (KAMP-894), else tier-1 (per-track recording search), else tier-2
(the album's name alone).

KAMP-874: :meth:`KampMusicBrainzTagger.resolve` is the one lookup seam. It
returns the choice (with its ranking and source), each file's place on the
release and the enriched tracks, so a caller that decides by evidence
(KAMP-862) sees what the pipeline wrote from. ``tag_release`` is its
``enriched``. Tests stub it through ``tests/mb_stubs.py``.
"""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Sequence

from kamp_daemon.ext.abc import BaseTagger
from kamp_daemon.ext.context import KampGround
from kamp_daemon.ext.types import TrackMetadata

if TYPE_CHECKING:
    # Only imported for type-checking; at runtime we use lazy imports inside
    # methods so the extension probe does not fire on musicbrainzngs side-effects.
    from kamp_core.release_scoring import ObservedTrack
    from kamp_daemon.tagger import ReleaseChoice, ReleaseInfo, TrackInfo

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Resolution:
    """One release lookup, start to finish (KAMP-874).

    *choice* is the lookup's own ``ReleaseChoice`` (never re-wrapped, so
    its ranking and source survive), *matches* each track's place on the
    release (``match_release_tracks``), and *enriched* the tracks with the
    release applied: exactly what ``tag_release`` returns.
    """

    choice: ReleaseChoice
    matches: list[TrackInfo | None]
    enriched: list[TrackMetadata]


class KampMusicBrainzTagger(BaseTagger):
    """Resolve track metadata via the MusicBrainz API.

    Album-level tagger: overrides tag_release() to resolve the whole release
    in a single MusicBrainz round-trip rather than N per-track queries.
    """

    def __init__(self, ctx: KampGround) -> None:
        self._ctx = ctx

    def tag(self, track: TrackMetadata) -> TrackMetadata:
        """Tag a single track — delegates to tag_release for album lookup."""
        results = self.tag_release([track])
        return results[0]

    def tag_release(
        self,
        tracks: list[TrackMetadata],
        copy_keys: Sequence[str] | None = None,
    ) -> list[TrackMetadata]:
        """Resolve metadata for all tracks in a release via MusicBrainz.

        Uses lazy imports so module-level import does not trigger the extension
        probe's dangerous-builtin stubs (musicbrainzngs is loaded at call time).

        Args:
            tracks: All tracks belonging to the same release, in track-number
                order. title/artist/album fields are used as search hints;
                disc_number/track_number place each track on the release.
            copy_keys: Optional, one per track: tracks sharing a key are
                copies of one track in other formats (the host passes the
                path without its extension). See :func:`match_release_tracks`.

        Returns:
            Updated TrackMetadata objects with title, artist (the track's own
            credit, else the file's: KAMP-866), album, album_artist, year, mbid
            (recording MBID), release_mbid, disc, totals and original date
            populated from MusicBrainz.  Raises TaggingError on lookup failure
            (propagated to host).
        """
        return self.resolve(tracks, copy_keys).enriched

    def resolve(
        self,
        tracks: list[TrackMetadata],
        copy_keys: Sequence[str] | None = None,
        *,
        claimed_mbids: Sequence[str] | None = None,
    ) -> Resolution:
        """Choose a release for *tracks*, pair them with it, and apply it.

        Same arguments, requests and errors as :meth:`tag_release`, which is
        this call's ``enriched``. ``choose_release`` is read through the
        module at call time, so the tag-compare evidence child's spy on it
        (and ``tests/mb_stubs.stub_choose``) fire.

        KAMP-862: *claimed_mbids* (the release MBIDs the files carry, when
        every readable file carries one) ranks those releases with
        ``tagger.rank_by_mbid`` instead, one lookup per distinct MBID and no
        search; also read through the module.
        """
        # Lazy import: probe runs at module import time; keep module-level clean.
        from kamp_daemon import tagger

        # Let TaggingError propagate — the host (pipeline_impl.py) decides
        # what a lookup failure means (KAMP-862: a hold).
        observed = observed_tracks(tracks)
        if claimed_mbids is not None:
            choice = tagger.rank_by_mbid(observed, list(claimed_mbids))
        else:
            choice = tagger.choose_release(observed)
        release = choice.release
        matches = match_release_tracks(tracks, release, copy_keys)
        enriched = [_apply_release(t, release, m) for t, m in zip(tracks, matches)]
        return Resolution(choice, matches, enriched)


def observed_tracks(tracks: Sequence[TrackMetadata]) -> list["ObservedTrack"]:
    """The lookup's view of *tracks*.

    Only artist, title and album go into the queries (unchanged by
    KAMP-76). The rest is evidence: KAMP-76 scores each candidate release
    against the files' numbers, discs and lengths. Shared with the
    tag-compare evidence child's direct ``rank_by_mbid`` calls (KAMP-861).
    """
    from kamp_core.release_scoring import ObservedTrack

    return [
        ObservedTrack(
            title=t.title,
            artist=t.artist,
            album=t.album,
            album_artist=t.album_artist,
            track_number=t.track_number,
            disc_number=t.disc_number,
            duration=t.duration,
        )
        for t in tracks
    ]


def match_release_tracks(
    tracks: Sequence[TrackMetadata],
    release: ReleaseInfo,
    copy_keys: Sequence[str] | None = None,
) -> list[TrackInfo | None]:
    """Each track's place on *release*, or None when it can't be told (KAMP-837).

    Pure. A wrong match writes another track's title and recording id, which
    is worse than none, so every rule has a None path:

    - A single-medium release: track n is the medium's track n, whatever disc
      the file says (an odd disc tag on a one-disc album still matches).
    - A multi-medium release and a file that names its disc: exactly
      ``{disc}-{n}``, never a track of another disc.
    - No file names a disc and the numbers don't repeat: the old disc-1
      mapping (a single-disc rip matched to a 2CD edition).
    - Otherwise a file with no disc: the release's only track numbered n.
    - Two different tracks landing on one release track: both None (a
      duplicate number, or two albums in one drop). Tracks sharing a
      *copy_keys* entry are one track in two formats and are exempt.
    - Track number 0: None (title-only matching is deferred).
    """
    if copy_keys is not None and len(copy_keys) != len(tracks):
        raise ValueError("copy_keys must have one entry per track")
    identity: list[object] = (
        list(copy_keys) if copy_keys is not None else list(range(len(tracks)))
    )
    single_medium = len({info.disc for info in release.tracks.values()}) <= 1
    by_number: dict[int, list[TrackInfo]] = {}
    for info in release.tracks.values():
        by_number.setdefault(info.number, []).append(info)
    # Numbers per distinct track (copies count once).
    numbers = {(identity[i], t.track_number) for i, t in enumerate(tracks)}
    numbered = [n for _, n in numbers if n]
    old_mapping = not any(t.disc_number for t in tracks) and len(numbered) == len(
        set(numbered)
    )

    def place(t: TrackMetadata) -> TrackInfo | None:
        n = t.track_number
        if not n:
            return None
        if single_medium or old_mapping:
            found = release.tracks.get(f"1-{n}")
            return found or next(iter(by_number.get(n, [])), None)
        if t.disc_number:
            return release.tracks.get(f"{t.disc_number}-{n}")
        candidates = by_number.get(n, [])
        return candidates[0] if len(candidates) == 1 else None

    matches = [place(t) for t in tracks]
    claimed: dict[tuple[int, int], set[object]] = {}
    for i, m in enumerate(matches):
        if m is not None:
            claimed.setdefault((m.disc, m.number), set()).add(identity[i])
    return [
        m if m is not None and len(claimed[(m.disc, m.number)]) == 1 else None
        for m in matches
    ]


def _apply_release(
    original: TrackMetadata, release: ReleaseInfo, track_info: TrackInfo | None
) -> TrackMetadata:
    """Map a ReleaseInfo onto a TrackMetadata, preserving unmatched fields.

    *track_info* is the track's place on the release (or None, from
    :func:`match_release_tracks`). The album-level names (album, album
    artist) are the release's on every track, matched or not, exactly as
    before KAMP-837: the host's conflict gate reads them, and MusicBrainz
    precedence is a user-owned policy. An unmatched track keeps its own
    disc, and its totals are 0 (unknown), so the host leaves the file's
    totals alone.

    KAMP-866: the track artist is the track's own credit. A track with no
    credit (unmatched, or a body without ``artist-credits``) keeps the
    file's artist: the release's album artist is not a track artist, and
    writing it turned every "A feat. B" into "A" and would turn every
    compilation track into "Various Artists".
    """
    disc = track_info.disc if track_info else original.disc_number
    credited = track_info.artist if track_info else ""
    return dataclasses.replace(
        original,
        title=track_info.title if track_info and track_info.title else original.title,
        artist=credited or original.artist,
        album=release.title,
        album_artist=release.album_artist,
        release_date=release.release_date,
        track_number=track_info.number if track_info else original.track_number,
        mbid=track_info.recording_mbid if track_info else "",
        release_mbid=release.mbid,
        release_group_mbid=release.release_group_mbid,
        disc_number=disc,
        # A disc total only beside a disc number it covers (never "?/2" or
        # "3/2"; an unmatched bonus disc keeps the file's own total).
        total_discs=release.total_discs if 0 < disc <= release.total_discs else 0,
        total_tracks=track_info.total_tracks if track_info else 0,
        original_date=release.original_date,
    )
