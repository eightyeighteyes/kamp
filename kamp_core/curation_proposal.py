"""What the Review API proposes for a flagged album (KAMP-845).

Pure: no DB, no files, none of sqlite3, mutagen or musicbrainzngs (a
fresh-interpreter test checks it). The store reads the member tracks and
their provenance; this module pairs them with a release and says which
fields would change.

The rules are the import's own, so a proposal is exactly what the pipeline
would have written for that release (``album_evidence.track_values`` and
``release_level_values``), narrowed to what undo can restore:

- only ``curation_review.UNDOABLE_FIELDS`` (title, artists, album, label,
  date, MBIDs, numbers): artwork has no ``tracks`` column, and the review
  hashes leave out KAMP-850's fields (totals, the original date, the
  release-group MBID), so staleness and undo could not be exact for them;
- never a field whose provenance is ``user`` (``mb_may_overwrite``), which
  is listed as kept instead;
- only fields whose value differs from the DB's, so an accept of a
  fix-and-flag album whose fix already landed writes nothing.

A track is placed on the release by its own disc and track number (the
disc defaults to the release's only audio medium); one that can't be
placed gets the release-level values only, as the import did.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from . import album_evidence as ae
from . import curation_review as cr
from .album_tags import year_of
from .tag_provenance import mb_may_overwrite, parse_source

#: How many ranked releases the import keeps (and the item shows).
MAX_CANDIDATES = 3


# ---------------------------------------------------------------- candidates


@dataclass(frozen=True)
class Candidate:
    """One release a review can propose, with what tells editions apart."""

    mbid: str
    title: str = ""
    artist: str = ""
    track_count: int = 0
    year: str = ""
    label: str = ""
    country: str = ""
    #: KAMP-76's ranking score and evidence (0..1); None for a release the
    #: user picked that was never ranked against the files.
    score: float | None = None
    evidence: float | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "mbid": self.mbid,
            "title": self.title,
            "artist": self.artist,
            "track_count": self.track_count,
            "year": self.year,
            "label": self.label,
            "country": self.country,
            "score": self.score,
            "evidence": self.evidence,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Candidate:
        def number(key: str) -> float | None:
            value = data.get(key)
            return None if value is None else float(value)

        return cls(
            mbid=str(data.get("mbid") or ""),
            title=str(data.get("title") or ""),
            artist=str(data.get("artist") or ""),
            track_count=int(data.get("track_count") or 0),
            year=str(data.get("year") or ""),
            label=str(data.get("label") or ""),
            country=str(data.get("country") or ""),
            score=number("score"),
            evidence=number("evidence"),
        )


def candidate_summary(
    values: ae.ReleaseValues,
    *,
    country: str = "",
    score: float | None = None,
    evidence: float | None = None,
) -> Candidate:
    """The summary the item shows for *values*."""
    return Candidate(
        mbid=values.mbid,
        title=values.title,
        artist=values.album_artist,
        track_count=values.track_count,
        year=year_of(values.date) or "",
        label=values.label,
        country=country,
        score=score,
        evidence=evidence,
    )


def candidates_json(
    ranked: Iterable[tuple[ae.ReleaseValues, str, float | None, float | None]],
) -> list[dict[str, Any]]:
    """The ``evidence["candidates"]`` the import stores (evidence version 2).

    *ranked* is (values, country, score, evidence), best first; at most
    MAX_CANDIDATES are kept.
    """
    return [
        candidate_entry(
            candidate_summary(values, country=country, score=score, evidence=evidence),
            values,
        )
        for values, country, score, evidence in list(ranked)[:MAX_CANDIDATES]
    ]


def candidate_entry(summary: Candidate, values: ae.ReleaseValues) -> dict[str, Any]:
    """One release as it is stored: what the item shows, and its values."""
    return {
        "summary": summary.to_json(),
        "release": ae.release_values_to_json(values),
    }


def read_candidate_entry(
    entry: Any,
) -> tuple[Candidate, ae.ReleaseValues | None] | None:
    """A :func:`candidate_entry` read back; None when it names no release."""
    if not isinstance(entry, Mapping):
        return None
    summary = Candidate.from_json(entry.get("summary") or {})
    release = entry.get("release")
    values = (
        ae.release_values_from_json(release) if isinstance(release, Mapping) else None
    )
    return (summary, values) if summary.mbid else None


def _album(evidence: Mapping[str, Any]) -> Mapping[str, Any]:
    inner = evidence.get("evidence") or {}
    album = inner.get("album") if isinstance(inner, Mapping) else None
    return album if isinstance(album, Mapping) else {}


def stored_candidates(
    evidence: Mapping[str, Any],
) -> list[tuple[Candidate, ae.ReleaseValues | None]]:
    """The releases a review holds, best first, with their values when stored.

    *evidence* is the whole ``evidence_json`` (``Review.evidence``). Version
    2 rows carry ``evidence["candidates"]``. A version 1 row (before
    KAMP-845) has only the best release's values (``match.release``) and
    the runner-up's score, so the runner-up comes back without values; a
    pick of it costs one MusicBrainz request.
    """
    inner = evidence.get("evidence") or {}
    stored = inner.get("candidates") if isinstance(inner, Mapping) else None
    out: list[tuple[Candidate, ae.ReleaseValues | None]] = []
    if isinstance(stored, list) and stored:
        for entry in stored[:MAX_CANDIDATES]:
            read = read_candidate_entry(entry)
            if read is not None:
                out.append(read)
        return out
    match = _album(evidence).get("match") or {}
    release = match.get("release")
    best = match.get("best") or {}
    if isinstance(release, Mapping) and release.get("mbid"):
        values = ae.release_values_from_json(release)
        out.append(
            (
                candidate_summary(
                    values,
                    country=str(best.get("country") or ""),
                    score=_float(best.get("score")),
                    evidence=_float(best.get("evidence")),
                ),
                values,
            )
        )
    runner = match.get("runner_up") or {}
    if isinstance(runner, Mapping) and runner.get("mbid"):
        out.append(
            (
                Candidate(
                    mbid=str(runner["mbid"]),
                    track_count=int(runner.get("release_track_count") or 0),
                    year=year_of(str(runner.get("date") or "")) or "",
                    country=str(runner.get("country") or ""),
                    score=_float(runner.get("score")),
                    evidence=_float(runner.get("evidence")),
                ),
                None,
            )
        )
    return out


def _float(value: Any) -> float | None:
    return None if value is None else float(value)


def confidence(evidence: Mapping[str, Any]) -> float | None:
    """The best candidate's KAMP-76 evidence (0..1), or None with no match."""
    best = (_album(evidence).get("match") or {}).get("best") or {}
    return _float(best.get("evidence")) if isinstance(best, Mapping) else None


# ---------------------------------------------------------------- reasons


def reason_text(code: str) -> str:
    """The words for a stored reason code (a retired code reads as its successor)."""
    try:
        return ae.REASON_TEXT[ae.reason_from_code(code)]
    except (KeyError, ValueError):
        return code


def local_reasons(reasons: Iterable[str]) -> list[str]:
    """The reasons that need no MusicBrainz answer (KAMP-808: shown alone
    while MusicBrainz is unavailable)."""
    return [r for r in reasons if r in cr.LOCAL_REASONS]


def group_items(items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """List items grouped by primary reason, most severe group first.

    Within a group: holds first, then the least confident (no match at all
    reads as least), then the oldest id. Each item needs ``reasons`` (codes),
    ``outcome``, ``confidence`` and ``id``.
    """
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for item in items:
        groups.setdefault(cr.primary_reason(item["reasons"]), []).append(item)

    def order(item: Mapping[str, Any]) -> tuple[int, float, int]:
        conf = item.get("confidence")
        return (
            0 if item.get("outcome") == "hold" else 1,
            -1.0 if conf is None else float(conf),
            int(item["id"]),
        )

    return [
        {
            "reason": code,
            "text": reason_text(code) if code else "",
            "items": [dict(i) for i in sorted(groups[code], key=order)],
        }
        for code in sorted(groups, key=cr.severity)
    ]


# ---------------------------------------------------------------- the proposal


@dataclass(frozen=True)
class MemberTrack:
    """One member track as the store reads it."""

    track_id: int
    #: The ``tracks`` columns (``tag_provenance.TAG_FIELDS``).
    values: Mapping[str, Any]
    #: field -> KAMP-840 source; a missing field is ``import``.
    sources: Mapping[str, str] = field(default_factory=dict)
    #: ``curation_review.track_state_hash`` of *values*.
    state_hash: str = ""


@dataclass(frozen=True)
class TrackProposal:
    """What a proposal changes on one track."""

    track_id: int
    #: True when the track sits on the release by its disc and number.
    placed: bool
    #: field -> (current value, proposed value): differing fields only.
    changes: Mapping[str, tuple[Any, Any]] = field(default_factory=dict)
    #: Fields the release would change but the user edited (``user``).
    kept: tuple[str, ...] = ()
    #: Fields the release has a value for that the track already holds
    #: (KAMP-846's "N fields match"). A field the release says nothing about
    #: is in none of the three: it neither differs nor matches. Not part of
    #: the token, which covers state and writes only.
    matches: tuple[str, ...] = ()


@dataclass(frozen=True)
class Proposal:
    """One release's proposal for a review's members."""

    review_id: int
    release_mbid: str
    tracks: tuple[TrackProposal, ...]
    #: track id -> the state hash the proposal was computed on.
    hashes: Mapping[int, str]
    token: str

    @property
    def writes(self) -> dict[int, dict[str, Any]]:
        return {
            t.track_id: {f: new for f, (_old, new) in t.changes.items()}
            for t in self.tracks
            if t.changes
        }

    @property
    def empty(self) -> bool:
        return not any(t.changes for t in self.tracks)


def column_changes(
    release: ae.ReleaseValues, column: str, current: Any, proposed: Any
) -> bool:
    """Whether writing *proposed* to a track's *column* is a real change.

    The one rule for a MusicBrainz write over a library track, shared by
    the Review API's proposals and Re-check (KAMP-863), so an accepted
    review and a re-checked album agree on what "already right" means.
    """
    if column == "disc_number" and not current and len(release.audio_media) == 1:
        # "Disc 1 of 1" on a file with no disc says nothing new, and
        # undo can never clear a number again (cannot_clear_number), so
        # an accepted album would never read fully undone.
        return False
    return not same_value(column, current, proposed)


def same_value(name: str, current: Any, proposed: Any) -> bool:
    """Exact equality, with a missing value read as its column's empty one.

    Not ``album_evidence._same``'s normalised text: a case-only difference
    is a real change to the file, and after the write the DB must hold the
    proposed value exactly, or undo would classify it as a conflict.
    """
    if isinstance(proposed, bool) or not isinstance(proposed, int):
        return str(current or "") == str(proposed or "")
    try:
        return int(current or 0) == proposed
    except (TypeError, ValueError):
        return False


def _placement(release: ae.ReleaseValues, values: Mapping[str, Any]) -> Any:
    audio = release.audio_media
    only = audio[0].position if len(audio) == 1 else None
    disc = int(values.get("disc_number") or 0) or only
    number = int(values.get("track_number") or 0)
    if disc and number:
        return release.track_at(disc, number)
    return None


def track_proposal(release: ae.ReleaseValues, member: MemberTrack) -> TrackProposal:
    """*release*'s changes to one member track."""
    track = _placement(release, member.values)
    proposed = (
        ae.track_values(release, track)
        if track is not None
        else ae.release_level_values(release)
    )
    changes: dict[str, tuple[Any, Any]] = {}
    kept: list[str] = []
    matches: list[str] = []
    for name, value in proposed.items():
        column = ae.PROVENANCE_FIELD.get(name)
        if column is None or column not in cr.UNDOABLE_FIELDS:
            continue
        current = member.values.get(column)
        if not column_changes(release, column, current, value):
            # same_value again: column_changes also skips "disc 1 of 1" on
            # a file with no disc, which is not an agreement.
            if value and same_value(column, current, value):
                matches.append(column)
            continue
        if not mb_may_overwrite(parse_source(member.sources.get(column))):
            kept.append(column)
            continue
        changes[column] = (current, value)
    return TrackProposal(
        track_id=member.track_id,
        placed=track is not None,
        changes=changes,
        kept=tuple(sorted(kept)),
        matches=tuple(sorted(matches)),
    )


def proposal_token(
    review_id: int,
    release_mbid: str,
    hashes: Mapping[int, str],
    writes: Mapping[int, Mapping[str, Any]],
) -> str:
    """sha256 over what the user was shown: the review, the members' tag
    state, the release and the exact writes. Any change to one is a
    different token, so an accept of an old diff is refused."""
    payload = json.dumps(
        [
            review_id,
            release_mbid,
            sorted([tid, h] for tid, h in hashes.items()),
            sorted(
                [tid, name, cr.to_jsonable(value)]
                for tid, fields in writes.items()
                for name, value in fields.items()
            ),
        ],
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def propose(
    review_id: int,
    release: ae.ReleaseValues | None,
    members: Sequence[MemberTrack],
) -> Proposal:
    """*release*'s proposal for *members*; an empty one when *release* is None."""
    hashes = {m.track_id: m.state_hash for m in members}
    if release is None:
        tracks: tuple[TrackProposal, ...] = tuple(
            TrackProposal(track_id=m.track_id, placed=False) for m in members
        )
        mbid = ""
    else:
        tracks = tuple(track_proposal(release, m) for m in members)
        mbid = release.mbid
    writes = {
        t.track_id: {f: new for f, (_old, new) in t.changes.items()}
        for t in tracks
        if t.changes
    }
    return Proposal(
        review_id=review_id,
        release_mbid=mbid,
        tracks=tracks,
        hashes=hashes,
        token=proposal_token(review_id, mbid, hashes, writes),
    )


#: Shown as one row, so counted as one field.
_MBID_FIELDS = frozenset({"mb_release_id", "mb_recording_id"})


def differing_fields(proposal: Proposal) -> int:
    """How many fields *proposal* changes, on any track (KAMP-846).

    Fields, not track values, and the MusicBrainz IDs count as one: the
    review view shows them as one row, and the list's number has to be the
    number of rows the user then sees.
    """
    names = {name for t in proposal.tracks for name in t.changes}
    return len(names - _MBID_FIELDS) + bool(names & _MBID_FIELDS)


def proposal_json(proposal: Proposal) -> dict[str, Any]:
    """The item's ``proposal``: differing fields per track, and the counts."""
    return {
        "release_mbid": proposal.release_mbid,
        "token": proposal.token,
        "empty": proposal.empty,
        "tracks": [
            {
                "track_id": t.track_id,
                "placed": t.placed,
                "changes": [
                    {
                        "field": name,
                        "current": cr.to_jsonable(old),
                        "proposed": cr.to_jsonable(new),
                    }
                    for name, (old, new) in sorted(t.changes.items())
                ],
                "kept": list(t.kept),
                "matches": list(t.matches),
            }
            for t in proposal.tracks
        ],
    }
