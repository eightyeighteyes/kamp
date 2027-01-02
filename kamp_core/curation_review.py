"""What a stored review means: statuses, codes, the tag-state hash (KAMP-841).

Pure: no DB, no files, none of sqlite3, mutagen or musicbrainzngs (a
fresh-interpreter test checks it). ``LibraryIndex`` keeps one row per album
Kamp flagged in ``curation_reviews``; this module is the vocabulary that row
is read and written with, so the store, the undo writer (``curation_undo``)
and the future review UI (KAMP-845) cannot disagree about a code.

A review is identified by the SET of its member ``tracks.id``, never by
album names or ``albums.id``: a fix that renames an album gives it a new
``albums`` row (``_upsert_many`` inserts by name), while track ids survive
tag edits, rescans and moves.

Statuses:

- ``open``: a proposal or a flag waiting for the user.
- ``dismissed``: the user set it aside. It stays dismissed until the tags
  change, then it reads ``stale``.
- ``stale``: the tags changed since the review was written (outside Kamp,
  by the user, or by another Kamp writer). A stale proposal is refused;
  an undo is still allowed, field by field (a field that no longer holds
  Kamp's value is a conflict and is never overwritten).
- ``resolved``: done, with a ``resolution``: ``accepted``, ``undone`` or
  ``superseded`` (a newer review of the same tracks replaced it).

An unknown status (a newer build's) reads as ``stale``: refusing what this
build cannot reason about is the safe direction.
"""

from __future__ import annotations

import dataclasses
import enum
import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from .tag_provenance import CORE_TAG_FIELDS

# ---------------------------------------------------------------- statuses

OPEN = "open"
DISMISSED = "dismissed"
STALE = "stale"
RESOLVED = "resolved"

#: Every status this build writes.
STATUSES: tuple[str, ...] = (OPEN, DISMISSED, STALE, RESOLVED)

#: The statuses that hold their tracks: a track is in at most one of these.
ACTIVE_STATUSES: tuple[str, ...] = (OPEN, DISMISSED, STALE)

ACCEPTED = "accepted"
UNDONE = "undone"
SUPERSEDED = "superseded"

#: Why a ``resolved`` row is resolved.
RESOLUTIONS: tuple[str, ...] = (ACCEPTED, UNDONE, SUPERSEDED)

#: Bumped when the shape of ``evidence_json`` changes, so a reader can tell.
#: 2 (KAMP-845): ``evidence["candidates"]``, the import's top three ranked
#: releases (a summary and each one's ``ReleaseValues`` JSON). A version 1
#: row has no such key, and readers fall back to the best release in
#: ``evidence["album"]["match"]``; nothing needs migrating.
EVIDENCE_VERSION = 2


def parse_status(raw: str | None) -> str:
    """The status a stored value means; an unknown one reads ``stale``."""
    for status in STATUSES:
        if raw == status:
            return status
    return STALE


# ---------------------------------------------------------------- fields

#: The ``tracks`` columns whose values make up a track's tag state: 840's
#: core fields minus ``genre``, which no fix touches (KAMP-839
#: NEVER_TOUCHED) and the genre vocabulary rewrites without provenance.
#: KAMP-850's detail fields stay out: hashes already stored in a library cover
#: exactly these, and one more field would mark every open review stale.
REVIEW_HASH_FIELDS: tuple[str, ...] = tuple(f for f in CORE_TAG_FIELDS if f != "genre")

#: The fields a recorded change may name, so undo can restore them. Undo
#: compares through the hash fields, so the detail fields (totals, the
#: compilation flag, the original date, the release-group MBID and the rest)
#: can't be undone, though they are ``tracks`` columns since KAMP-850.
UNDOABLE_FIELDS: tuple[str, ...] = REVIEW_HASH_FIELDS


def track_state_hash(values: Mapping[str, Any]) -> str:
    """sha256 over one track's REVIEW_HASH_FIELDS, in a fixed order.

    DB to DB: the caller passes ``tracks`` column values, so two formats'
    readers can't disagree. JSON keeps the type, so ``1`` and ``"1"`` differ.
    """
    payload = json.dumps([[f, values.get(f)] for f in REVIEW_HASH_FIELDS])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def album_state_hash(per_track: Mapping[int, str]) -> str:
    """sha256 over sorted (track id, track hash): the whole review's state."""
    payload = json.dumps(sorted([tid, h] for tid, h in per_track.items()))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- codec


def to_jsonable(value: Any) -> Any:
    """A dataclass, mapping or sequence as plain JSON values.

    frozenset/set become sorted lists (stable on disk), tuples lists, any
    ``Enum`` its value. Anything else that is not a JSON scalar raises
    TypeError, so a caller can't store something it can't read back.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, enum.Enum):
        return to_jsonable(value.value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: to_jsonable(getattr(value, f.name))
            for f in dataclasses.fields(value)
        }
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError(f"cannot store a non-text key: {k!r}")
            out[k] = to_jsonable(v)
        return out
    if isinstance(value, (set, frozenset)):
        return sorted((to_jsonable(v) for v in value), key=json.dumps)
    if isinstance(value, (list, tuple)):
        return [to_jsonable(v) for v in value]
    raise TypeError(f"cannot store {type(value).__name__}: {value!r}")


# ---------------------------------------------------------------- refusals

REVIEW_NOT_OPEN = "review_not_open"
REVIEW_STALE = "review_stale"
TRACKS_MISSING = "tracks_missing"
FILES_CHANGED = "files_changed"
TAGS_CHANGED = "tags_changed"
NOTHING_TO_UNDO = "nothing_to_undo"
UNDO_IN_PROGRESS = "undo_in_progress"
REVIEW_SUPERSEDED = "review_superseded"
# KAMP-845's, for the Review API.
#: The proposal the client was shown is not the one the album now gets.
PROPOSAL_CHANGED = "proposal_changed"
#: A hold with no release to propose: nothing to accept.
NO_PROPOSAL = "no_proposal"
#: The chosen release is not stored, and MusicBrainz is cooling down or
#: could not be reached; nothing was sent during a cooldown (KAMP-808).
MUSICBRAINZ_UNAVAILABLE = "musicbrainz_unavailable"
#: MusicBrainz has no release with that MBID.
RELEASE_NOT_FOUND = "release_not_found"
#: The album left the review: a track is gone or the album grew.
REVIEW_DROPPED = "review_dropped"
#: An accept of this album holds the write claim (undo's own words would
#: say "undo", which is not what is running).
ACCEPT_IN_PROGRESS = "accept_in_progress"
#: A Re-check apply of this album holds the write claim (KAMP-863).
RECHECK_IN_PROGRESS = "recheck_in_progress"
#: Reopen is for an accept that wrote nothing; this one wrote (KAMP-847).
TAGS_WRITTEN = "tags_written"

#: Every refusal code, stable on the wire (KAMP-845 shows the words).
REFUSALS: tuple[str, ...] = (
    REVIEW_NOT_OPEN,
    REVIEW_STALE,
    TRACKS_MISSING,
    FILES_CHANGED,
    TAGS_CHANGED,
    NOTHING_TO_UNDO,
    UNDO_IN_PROGRESS,
    REVIEW_SUPERSEDED,
    PROPOSAL_CHANGED,
    NO_PROPOSAL,
    MUSICBRAINZ_UNAVAILABLE,
    RELEASE_NOT_FOUND,
    REVIEW_DROPPED,
    ACCEPT_IN_PROGRESS,
    RECHECK_IN_PROGRESS,
    TAGS_WRITTEN,
)

REFUSAL_TEXT: Mapping[str, str] = {
    REVIEW_NOT_OPEN: "This review is no longer waiting for you.",
    REVIEW_STALE: "The album changed since Kamp looked at it. Check it again.",
    TRACKS_MISSING: "Some of this album's tracks are no longer in the library.",
    FILES_CHANGED: "Some files changed on disk since the last scan. Scan, then try again.",
    TAGS_CHANGED: "The album's tags changed since Kamp looked at it. Check it again.",
    NOTHING_TO_UNDO: "There is nothing left to undo.",
    UNDO_IN_PROGRESS: "An undo of this album is already running.",
    REVIEW_SUPERSEDED: "A newer review of this album replaced this one.",
    PROPOSAL_CHANGED: "The proposed changes are different now. Check them again.",
    NO_PROPOSAL: "Kamp has no release to propose for this album.",
    MUSICBRAINZ_UNAVAILABLE: "MusicBrainz is not available right now. Try again later.",
    RELEASE_NOT_FOUND: "MusicBrainz has no release with that ID.",
    REVIEW_DROPPED: "This album is no longer under review.",
    ACCEPT_IN_PROGRESS: "Kamp is already writing this album's changes.",
    # Working wording, flagged for the user's confirmation (KAMP-863).
    RECHECK_IN_PROGRESS: "Re-check is writing this album's tags. Try again shortly.",
    TAGS_WRITTEN: "Kamp wrote tags for this album. Undo them instead.",
}

# ---------------------------------------------------------------- the list

#: The order the Review list groups reasons in, most severe first: the
#: hold reasons, then the flags. A review's primary reason is its first
#: reason in this order. ``low_confidence_match`` holds or flags; it sits
#: with the holds because a reader should look at it before a year flag.
REASON_SEVERITY: tuple[str, ...] = (
    "unknown_tracks_present",
    "no_match_found",
    "lookup_failed",
    "lookup_refused",
    "incomplete_tracklist",
    "low_confidence_match",
    "no_track_numbers",
    "several_close_matches",
    "album_search_only",
    "year_conflict",
    "missing_artist_or_album",
    "user_edit_kept",
)

#: Reasons found from the files alone. When MusicBrainz is unavailable the
#: API shows only these: a MusicBrainz-sourced reason can't be re-checked.
LOCAL_REASONS: frozenset[str] = frozenset(
    {
        "unknown_tracks_present",
        "no_track_numbers",
        "year_conflict",
        "missing_artist_or_album",
        "user_edit_kept",
    }
)


def severity(code: str) -> int:
    """A reason's place in REASON_SEVERITY; an unknown code sorts last."""
    try:
        return REASON_SEVERITY.index(code)
    except ValueError:
        return len(REASON_SEVERITY)


def primary_reason(reasons: Iterable[str]) -> str:
    """The most severe of *reasons*, or "" when there are none."""
    ordered = sorted(reasons, key=severity)
    return ordered[0] if ordered else ""


# ---------------------------------------------------------------- the write claim

#: Who holds a review's write claim (``undo_claimed_at``, KAMP-841). Undo
#: and accept share one claim, so they can't write the same album at once;
#: the kind says which one a refusal should name.
CLAIM_UNDO = "undo"
CLAIM_ACCEPT = "accept"
#: Re-check's apply (KAMP-863) writes the same files, so it takes the claim too.
CLAIM_RECHECK = "recheck"


class ReleaseUnavailable(Exception):
    """MusicBrainz could not answer a release fetch (KAMP-845).

    Raised by the daemon's fetch for the Review API, so ``kamp_core``
    never imports the tagger. *retry_after* is the server's Retry-After in
    seconds when one was visible (an in-process 429/503), else None.
    """

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class ReleaseNotFound(Exception):
    """MusicBrainz has no release with that MBID (a 404, or a 400/401)."""


def claim_refusal(kind: str | None) -> ProposalCheck:
    """The refusal for a claim another writer holds (undo unless said)."""
    if kind == CLAIM_RECHECK:
        return refuse(RECHECK_IN_PROGRESS)
    return refuse(ACCEPT_IN_PROGRESS if kind == CLAIM_ACCEPT else UNDO_IN_PROGRESS)


@dataclass(frozen=True)
class ProposalCheck:
    """Whether a stored proposal may still be used, and if not, why."""

    ok: bool
    code: str | None = None
    message: str = ""


PROPOSAL_OK = ProposalCheck(ok=True)


def refuse(code: str) -> ProposalCheck:
    """A refusal with its stable code and its words."""
    return ProposalCheck(ok=False, code=code, message=REFUSAL_TEXT[code])


# ---------------------------------------------------------------- undo

UndoClass = Literal["planned", "already", "conflict"]


def classify_undo(*, previous: Any, new: Any, current: Any) -> UndoClass:
    """What undo does with one recorded change, given the field's value now.

    Kamp's value still there: write the previous one back. The previous
    value already there: nothing to do. Anything else was changed after
    the fix, by the user or another tool: a conflict, never overwritten.
    """
    if current == new:
        return "planned"
    if current == previous:
        return "already"
    return "conflict"


UNDO_RESTORED = "restored"
UNDO_ALREADY = "already"
UNDO_CONFLICT = "conflict"
UNDO_FAILED = "failed"

FILE_MISSING = "file_missing"
FILE_CHANGED = "file_changed"
NO_FILE = "no_file"
TRACK_MISSING = "track_missing"
WRITE_REFUSED = "write_refused"
WRITE_FAILED = "write_failed"
CANNOT_CLEAR_NUMBER = "cannot_clear_number"

#: Why one track's undo failed.
UNDO_FAILURES: tuple[str, ...] = (
    FILE_MISSING,
    FILE_CHANGED,
    NO_FILE,
    TRACK_MISSING,
    WRITE_REFUSED,
    WRITE_FAILED,
    CANNOT_CLEAR_NUMBER,
)

UNDO_FAILURE_TEXT: Mapping[str, str] = {
    FILE_MISSING: "The file is gone.",
    FILE_CHANGED: "The file changed on disk before Kamp could write it.",
    NO_FILE: "The track has no file to write.",
    TRACK_MISSING: "The track is no longer in the library.",
    WRITE_REFUSED: "The file could not be read, so Kamp did not write it.",
    WRITE_FAILED: "Writing the file failed.",
    CANNOT_CLEAR_NUMBER: "Kamp cannot remove a track or disc number from a file.",
}


@dataclass(frozen=True)
class ReviewChange:
    """One field Kamp changed on one track, and what it was before."""

    track_id: int
    field: str
    previous: Any
    new: Any
    previous_source: str = "import"
    undone_at: float | None = None


@dataclass(frozen=True)
class UndoTrackPlan:
    """What undo will write to one file (picklable, for a spawn child)."""

    track_id: int
    path: str
    #: The file's mtime as the scanner last saw it; the writer refuses a
    #: file whose mtime moved since (the write-phase guard).
    mtime: float | None
    #: field -> previous value to write back.
    writes: Mapping[str, Any] = field(default_factory=dict)
    already: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    #: field -> failure code decided before any write (cannot_clear_number).
    refused: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class UndoPlan:
    """Phase one's result: everything phase two needs, and nothing more."""

    review_id: int
    tracks: tuple[UndoTrackPlan, ...]
    #: Tracks whose changes can't be planned at all, with the code.
    missing: Mapping[int, str] = field(default_factory=dict)
    #: True: only what the user's accept wrote is taken back, and the album
    #: returns to the list (KAMP-847). False: every recorded change, the
    #: import's own fix included, and the review ends resolved.
    accept_only: bool = False

    @property
    def paths(self) -> list[str]:
        return [t.path for t in self.tracks if t.writes]


@dataclass(frozen=True)
class UndoTrackResult:
    """What undo did to one track."""

    track_id: int
    path: str
    status: str
    code: str | None = None
    message: str = ""
    restored: tuple[str, ...] = ()
    already: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    #: The file re-read after the write (a ``library.Track``), so the
    #: caller's DB step needs no file I/O. None when nothing was written.
    reread: Any = None


def undo_complete(results: Iterable[UndoTrackResult]) -> bool:
    """True only when every track was restored or already right."""
    seen = list(results)
    return bool(seen) and all(r.status in (UNDO_RESTORED, UNDO_ALREADY) for r in seen)


# ---------------------------------------------------------------- accept (KAMP-845)

ACCEPT_WRITTEN = "written"
ACCEPT_FAILED = "failed"

#: Why one track's accept failed: the file-level subset of undo's codes.
#: ``cannot_clear_number`` is undo's alone, because a proposal never clears
#: a value (``track_values`` drops empty ones), so accept can't produce it.
ACCEPT_FAILURES: tuple[str, ...] = (
    FILE_MISSING,
    FILE_CHANGED,
    NO_FILE,
    TRACK_MISSING,
    WRITE_REFUSED,
    WRITE_FAILED,
)

#: The same words as undo's for the same file problem.
ACCEPT_FAILURE_TEXT: Mapping[str, str] = {
    code: UNDO_FAILURE_TEXT[code] for code in ACCEPT_FAILURES
}


@dataclass(frozen=True)
class ApplyTrackPlan:
    """What accept will write to one file (picklable, for a spawn child)."""

    track_id: int
    path: str
    #: The file's mtime as the scanner last saw it (the write-phase guard).
    mtime: float | None
    #: field -> the proposed value.
    writes: Mapping[str, Any] = field(default_factory=dict)
    #: field -> the value before the write, and its source, for undo.
    previous: Mapping[str, Any] = field(default_factory=dict)
    previous_source: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ApplyPlan:
    """``plan_apply``'s result: everything the write phase needs."""

    review_id: int
    release_mbid: str
    tracks: tuple[ApplyTrackPlan, ...]
    #: Tracks that can't be written at all, with the code.
    missing: Mapping[int, str] = field(default_factory=dict)

    @property
    def paths(self) -> list[str]:
        return [t.path for t in self.tracks if t.writes]


@dataclass(frozen=True)
class AcceptTrackResult:
    """What accept did to one track."""

    track_id: int
    path: str
    status: str
    code: str | None = None
    message: str = ""
    written: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    #: The file re-read after the write (a ``library.Track``), or None.
    reread: Any = None


def accept_complete(results: Iterable[AcceptTrackResult]) -> bool:
    """True only when no track failed. Never resolved on partial success."""
    return all(r.status == ACCEPT_WRITTEN for r in results)


@dataclass(frozen=True)
class AcceptedWrite:
    """One field an accept wrote, and what to put back to undo only that.

    A change row can't say it: after an accept over the import's own fix the
    row reads (pre-import value -> accepted value), so the value the user
    saw before accepting is in neither column.
    """

    track_id: int
    field: str
    before: Any
    after: Any
    source: str = "import"
    #: The change row this write replaced, restored with the value; None when
    #: there was none.
    row: ReviewChange | None = None


@dataclass(frozen=True)
class StoredAccept:
    """``last_apply_json`` (KAMP-847): the last accept, and how to undo it.

    ``writes`` covers every accept since the album was listed, so a retry
    after a partial failure is undone together with the first attempt.
    ``release`` is a stored-candidate entry (summary and values): a retry
    after a restart must write the release the user picked, which may be one
    the review never held. ``candidate_mbid`` is the review's proposal from
    before the first accept, restored by an undo.
    """

    results: tuple[Mapping[str, Any], ...] = ()
    release: Mapping[str, Any] | None = None
    candidate_mbid: str = ""
    writes: tuple[AcceptedWrite, ...] = ()

    def to_json(self) -> dict[str, Any]:
        out = to_jsonable(self)
        assert isinstance(out, dict)
        return out

    @classmethod
    def from_json(cls, data: Any) -> StoredAccept | None:
        """The stored value; a bare list is KAMP-845's, results only."""
        if isinstance(data, list):
            return cls(results=tuple(data))
        if not isinstance(data, Mapping):
            return None
        return cls(
            results=tuple(data.get("results") or ()),
            release=data.get("release"),
            candidate_mbid=str(data.get("candidate_mbid") or ""),
            writes=tuple(
                AcceptedWrite(
                    **{**w, "row": ReviewChange(**w["row"]) if w.get("row") else None}
                )
                for w in data.get("writes") or ()
            ),
        )


# ---------------------------------------------------------------- the row


@dataclass(frozen=True)
class Review:
    """One stored review, as the store reads it back."""

    id: int
    #: The effective status: a row missing members reads ``stale``.
    status: str
    outcome: str
    reasons: tuple[str, ...]
    #: The whole ``evidence_json``: ``{"decision": ..., "evidence": ...}``.
    evidence: Mapping[str, Any]
    evidence_version: int
    candidate_mbid: str
    track_ids: tuple[int, ...]
    track_count: int
    changes: tuple[ReviewChange, ...]
    album_artist_label: str
    album_label: str
    resolution: str | None
    last_undo: Any
    created_at: float
    updated_at: float
    #: The last accept (KAMP-845), or None. Cleared when it is undone.
    accept: StoredAccept | None = None

    @property
    def last_apply(self) -> list[Mapping[str, Any]] | None:
        """The last accept's per-track results, or None."""
        return None if self.accept is None else list(self.accept.results)

    @property
    def decision(self) -> Mapping[str, Any]:
        return dict(self.evidence.get("decision") or {})
