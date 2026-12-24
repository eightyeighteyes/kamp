"""Per-album evidence: fix, fix and flag, or hold (KAMP-839).

Pure: no file, network, DB or clock, and none of musicbrainzngs, mutagen or
sqlite3 (a fresh-interpreter test checks it). The caller reads the files,
asks MusicBrainz and reads provenance; this module only weighs what they
found. Nothing here is wired into the import pipeline or Re-check yet
(KAMP-842).
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal, Mapping

from .album_normalizer import PATCH_FIELDS

# ---------------------------------------------------------------- reasons


class Reason(StrEnum):
    """Why an album is flagged or held: a stable code, never the words.

    KAMP-841 stores these codes, so rewording :data:`REASON_TEXT` needs no
    data migration. Codes shared with Re-check (``recheck.REASONS``) are the
    same strings and keep Re-check's words (a test guards the drift).
    """

    NO_TRACK_NUMBERS = "no_track_numbers"
    YEAR_CONFLICT = "year_conflict"
    LOW_CONFIDENCE_MATCH = "low_confidence_match"
    NO_MATCH_FOUND = "no_match_found"
    SEVERAL_CLOSE_MATCHES = "several_close_matches"
    MISSING_ARTIST_OR_ALBUM = "missing_artist_or_album"
    INCOMPLETE_TRACKLIST = "incomplete_tracklist"
    # Internal codes, outside the ticket's seven. Their words need the
    # user's confirmation (KAMP-839 build report).
    #: A file could not be read: unknown, never empty (KAMP-798).
    UNREADABLE_TRACKS = "unknown_tracks_present"
    #: Tier 2 (the album search) found a release but ranks nothing, so
    #: there is no evidence to weigh until KAMP-842 ranks it.
    UNRANKED_MATCH = "unranked_match"
    #: A field the user edited differs from MusicBrainz's value: kept.
    USER_EDIT_KEPT = "user_edit_kept"


#: The ticket's seven reasons, in the ticket's order.
REASONS: tuple[Reason, ...] = (
    Reason.NO_TRACK_NUMBERS,
    Reason.YEAR_CONFLICT,
    Reason.LOW_CONFIDENCE_MATCH,
    Reason.NO_MATCH_FOUND,
    Reason.SEVERAL_CLOSE_MATCHES,
    Reason.MISSING_ARTIST_OR_ALBUM,
    Reason.INCOMPLETE_TRACKLIST,
)

#: Codes outside the seven, in report order.
INTERNAL_REASONS: tuple[Reason, ...] = (
    Reason.UNREADABLE_TRACKS,
    Reason.UNRANKED_MATCH,
    Reason.USER_EDIT_KEPT,
)

#: The order a decision lists its reasons in.
REASON_ORDER: tuple[Reason, ...] = REASONS + INTERNAL_REASONS

#: The words a user sees for each code. The seven are the ticket's; the
#: internal three are drafts (unreadable reuses Re-check's wording).
REASON_TEXT: Mapping[Reason, str] = {
    Reason.NO_TRACK_NUMBERS: "No track numbers",
    Reason.YEAR_CONFLICT: "Tracks disagree on year",
    Reason.LOW_CONFIDENCE_MATCH: "Low-confidence match",
    Reason.NO_MATCH_FOUND: "No match found",
    Reason.SEVERAL_CLOSE_MATCHES: "Several close matches",
    Reason.MISSING_ARTIST_OR_ALBUM: "Missing artist or album title",
    Reason.INCOMPLETE_TRACKLIST: "Incomplete tracklist",
    Reason.UNREADABLE_TRACKS: "Some files could not be read",
    Reason.UNRANKED_MATCH: "Matched by album name only",
    Reason.USER_EDIT_KEPT: "Kept your edits",
}

# ---------------------------------------------------------------- field classes

FieldClass = Literal["local", "mb", "never"]

_LOCAL_AND_MB: frozenset[FieldClass] = frozenset({"local", "mb"})
_MB: frozenset[FieldClass] = frozenset({"mb"})
_NEVER: frozenset[FieldClass] = frozenset({"never"})

#: What may write each field. The classes overlap (review F1): a field the
#: normaliser repairs locally (``local``) is still one a confident match
#: overwrites (``mb``). ``never`` is apart from both: neither writer touches
#: genre, comments, ratings, lyrics, ReplayGain or artwork. Whether the
#: writer actually writes the MBIDs, the original date and the disc total
#: is KAMP-857's; this table only says MusicBrainz may.
FIELD_CLASSES: Mapping[str, frozenset[FieldClass]] = {
    **{name: _LOCAL_AND_MB for name in PATCH_FIELDS},
    "artist": _MB,
    "title": _MB,
    "original_date": _MB,
    "release_mbid": _MB,
    "release_group_mbid": _MB,
    "recording_mbid": _MB,
    "label": _MB,
    "genre": _NEVER,
    "comment": _NEVER,
    "rating": _NEVER,
    "lyrics": _NEVER,
    "replaygain": _NEVER,
    "artwork": _NEVER,
}


def _with_class(cls: FieldClass) -> frozenset[str]:
    return frozenset(n for n, classes in FIELD_CLASSES.items() if cls in classes)


#: Fields the import normaliser may repair (its ``PATCH_FIELDS``).
LOCAL_REPAIRABLE: frozenset[str] = _with_class("local")
#: Fields a confident MusicBrainz match overwrites.
MB_OVERWRITE: frozenset[str] = _with_class("mb")
#: Fields nothing here ever writes.
NEVER_TOUCHED: frozenset[str] = _with_class("never")

# ---------------------------------------------------------------- provenance names

#: Evidence field -> KAMP-840's provenance field (``tag_provenance.TAG_FIELDS``).
#: 840 names the ``tracks`` columns; the evidence uses ``TrackTags`` names.
PROVENANCE_FIELD: Mapping[str, str] = {
    "title": "title",
    "artist": "artist",
    "album_artist": "album_artist",
    "album": "album",
    "genre": "genre",
    "label": "label",
    "date": "release_date",
    "release_mbid": "mb_release_id",
    "recording_mbid": "mb_recording_id",
    "track_number": "track_number",
    "disc_number": "disc_number",
}

#: The inverse: provenance field -> evidence field.
EVIDENCE_FIELD: Mapping[str, str] = {v: k for k, v in PROVENANCE_FIELD.items()}

#: Fields that have no provenance (they are not ``tracks`` columns), so a
#: user edit to one can never be told from any other value: MusicBrainz and
#: the normaliser may always write them.
UNPROTECTABLE: frozenset[str] = (LOCAL_REPAIRABLE | MB_OVERWRITE) - set(
    PROVENANCE_FIELD
)
