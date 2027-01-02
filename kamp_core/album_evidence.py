"""Per-album evidence: fix, fix and flag, or hold (KAMP-839).

Pure: no file, network, DB or clock, and none of musicbrainzngs, mutagen or
sqlite3 (a fresh-interpreter test checks it). The caller reads the files,
asks MusicBrainz and reads provenance; this module only weighs what they
found. The import pipeline decides with it since KAMP-862; Re-check does
not yet (KAMP-842).

:func:`build_album_evidence` gathers four kinds of evidence about one
album:

- **completeness**: how many readable tracks carry a track number, an
  album, an album artist, a year and a real title;
- **consistency**: the normaliser's dominant values, duplicate and missing
  track numbers per disc, how file names relate to the numbers, the years;
- **MusicBrainz agreement**: the ranked candidates (KAMP-76), the margin,
  whether the files and the best release agree on track count and length,
  and the best release's own values (so a user edit can be compared; a
  track's artist only from its own credit, KAMP-866);
- a fingerprint, carried for KAMP-340 and not used yet.

:func:`decide` turns it into an :class:`AlbumDecision`: auto-fix,
fix-and-flag, or hold, with every reason that applies. A hold never carries
a MusicBrainz field.

A track that could not be read (``read_ok=False``) is unknown, never empty
(KAMP-798): it is left out of every share and count and counted on its own,
and its presence holds the album. Provenance is an input (KAMP-840: rel
path -> tag field -> source; a missing entry is ``import``); this module
never reads the DB.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, Mapping, Sequence

from .album_normalizer import (
    PATCH_FIELDS,
    AlbumNormalization,
    FieldStat,
    FilenameNumbering,
    TagPatch,
    apply_patches,
    assess_album,
    copy_key,
    name_has_number,
    patches_for_import,
)
from .album_tags import TrackTags, normalize_text, year_of
from .release_match import credit_phrase
from .release_scoring import CandidateScore, ReleaseRanking
from .tag_provenance import TAG_FIELDS, mb_may_overwrite, parse_source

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
    #: A field the user edited differs from MusicBrainz's value: kept.
    USER_EDIT_KEPT = "user_edit_kept"
    # KAMP-874's codes, decided with since KAMP-862 (from the match's
    # source and how the lookup ended). ``unranked_match`` is retired:
    # since KAMP-861 tier 2 is ranked (see RETIRED_REASONS).
    #: The release came from tier 2's album-name search alone.
    ALBUM_SEARCH_ONLY = "album_search_only"
    #: MusicBrainz could not be reached (retries exhausted).
    LOOKUP_FAILED = "lookup_failed"
    #: MusicBrainz refused the request (HTTP 400/401).
    LOOKUP_REFUSED = "lookup_refused"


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
    Reason.ALBUM_SEARCH_ONLY,
    Reason.LOOKUP_FAILED,
    Reason.LOOKUP_REFUSED,
    Reason.USER_EDIT_KEPT,
)

#: The order a decision lists its reasons in.
REASON_ORDER: tuple[Reason, ...] = REASONS + INTERNAL_REASONS

#: Codes no longer produced, and what a stored one reads as (KAMP-862).
#: The retirement rule: KAMP-841 stores codes in review rows that outlive
#: any release, so a code is never deleted outright. Retiring one moves it
#: here, mapped to the current code that means the same thing, and
#: :meth:`AlbumDecision.from_json` reads it as that. A retired code is
#: never reused for another meaning.
RETIRED_REASONS: Mapping[str, Reason] = {
    # KAMP-861 ranked tier 2, whose single album-search candidate this was.
    "unranked_match": Reason.ALBUM_SEARCH_ONLY,
}

#: Every code a stored decision may carry: today's and the retired ones.
HISTORICAL_REASON_CODES: frozenset[str] = frozenset(
    {r.value for r in Reason} | set(RETIRED_REASONS)
)


def reason_from_code(code: str) -> Reason:
    """The reason a stored *code* means (a retired one reads as its successor)."""
    retired = RETIRED_REASONS.get(code)
    return retired if retired is not None else Reason(code)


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
    Reason.ALBUM_SEARCH_ONLY: "Matched by album name only",
    Reason.LOOKUP_FAILED: "MusicBrainz could not be reached",
    # Working wording, flagged for the user's confirmation (KAMP-874).
    Reason.LOOKUP_REFUSED: "MusicBrainz refused the request",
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
    "track_total": "track_total",
    "disc_total": "disc_total",
    "compilation": "compilation",
    "original_date": "original_date",
    "release_group_mbid": "mb_release_group_id",
}

#: The inverse: provenance field -> evidence field.
EVIDENCE_FIELD: Mapping[str, str] = {v: k for k, v in PROVENANCE_FIELD.items()}

#: Fields that have no provenance, so a user edit to one could never be told
#: from any other value and MusicBrainz would overwrite it. None since KAMP-850
#: gave the totals, the compilation flag, the original date and the
#: release-group MBID a column: a new writable field must get one too.
UNPROTECTABLE: frozenset[str] = (LOCAL_REPAIRABLE | MB_OVERWRITE) - set(
    PROVENANCE_FIELD
)

# ---------------------------------------------------------------- constants

#: Share of the duration component (KAMP-76: 1.0 within ~3 s median, 0 at
#: 30 s) at which file lengths count as agreeing with the release.
#: Provisional: offline runs could not calibrate it (KAMP-839 build report).
DURATION_AGREE_MIN = 0.8

#: Medium formats that hold no audio tracks a folder would carry. A CD+DVD
#: edition's DVD chapters are not missing files (review F11). "Data CD" is
#: left out on purpose: it usually holds MP3s.
NON_AUDIO_FORMATS: frozenset[str] = frozenset(
    {
        "DVD",
        "DVD-Video",
        "Blu-ray",
        "HD-DVD",
        "VHS",
        "VCD",
        "SVCD",
        "LaserDisc",
        "UMD",
        "CD-ROM",
        "DVD-ROM",
    }
)

# ---------------------------------------------------------------- the release


@dataclass(frozen=True)
class ReleaseTrack:
    """One track of the best release, with the values MusicBrainz would write."""

    disc: int
    position: int
    title: str
    #: The track's own credit; "" when the body has none (never the album
    #: artist, KAMP-866), which ``track_values`` then leaves unproposed.
    artist: str
    recording_mbid: str
    #: Seconds, 0.0 when MusicBrainz has no length.
    length: float


@dataclass(frozen=True)
class ReleaseMedium:
    position: int
    format: str
    track_count: int
    tracks: tuple[ReleaseTrack, ...]

    @property
    def audio(self) -> bool:
        return self.format not in NON_AUDIO_FORMATS


@dataclass(frozen=True)
class ReleaseValues:
    """The best release's own values, read once from its musicbrainzngs dict.

    Plain data, so the evidence (and its JSON) never holds a raw dict.
    """

    mbid: str
    title: str
    album_artist: str
    date: str
    original_date: str
    label: str
    release_group_mbid: str
    media: tuple[ReleaseMedium, ...]

    @property
    def audio_media(self) -> tuple[ReleaseMedium, ...]:
        return tuple(m for m in self.media if m.audio)

    @property
    def track_count(self) -> int:
        """Tracks on the audio media (a video medium is not counted)."""
        return sum(m.track_count for m in self.audio_media)

    def track_at(self, disc: int, position: int) -> ReleaseTrack | None:
        for medium in self.media:
            if medium.position == disc:
                for track in medium.tracks:
                    if track.position == position:
                        return track
        return None


def _int(value: Any, default: int) -> int:
    text = str(value or "").strip()
    return int(text) if text.isdigit() else default


def release_values(raw: Mapping[str, Any]) -> ReleaseValues:
    """The values of one musicbrainzngs release dict (``includes`` as the
    product's ``get_release_by_id`` asks for them).

    Track titles are the recording's, as ``tagger._parse_release`` writes
    them. A track's artist is its own credit, or "" (no proposal) when the
    body has none: the album artist is not a track artist (KAMP-866, the
    writer's rule).
    """
    album_artist = str(raw.get("artist-credit-phrase") or "") or credit_phrase(
        raw.get("artist-credit", [])
    )
    group = raw.get("release-group", {}) or {}
    labels = [
        str((info.get("label") or {}).get("name", ""))
        for info in raw.get("label-info-list", []) or []
    ]
    media = []
    for i, medium in enumerate(raw.get("medium-list", []) or [], start=1):
        disc = _int(medium.get("position"), i)
        tracks = []
        for j, t in enumerate(medium.get("track-list", []) or [], start=1):
            rec = t.get("recording", {}) or {}
            credit = t.get("artist-credit") or rec.get("artist-credit") or []
            length = t.get("length") or rec.get("length")
            tracks.append(
                ReleaseTrack(
                    disc=disc,
                    position=_int(t.get("position"), j),
                    title=str(rec.get("title") or t.get("title") or ""),
                    artist=credit_phrase(credit),
                    recording_mbid=str(rec.get("id", "")),
                    length=int(length) / 1000.0 if length else 0.0,
                )
            )
        count = medium.get("track-count")
        media.append(
            ReleaseMedium(
                position=disc,
                format=str(medium.get("format") or ""),
                track_count=int(count) if count is not None else len(tracks),
                tracks=tuple(tracks),
            )
        )
    return ReleaseValues(
        mbid=str(raw.get("id", "")),
        title=str(raw.get("title", "")),
        album_artist=album_artist,
        date=str(raw.get("date", "") or ""),
        original_date=str(group.get("first-release-date", "") or ""),
        label=next((name for name in labels if name), ""),
        release_group_mbid=str(group.get("id", "") or ""),
        media=tuple(media),
    )


def release_values_to_json(values: ReleaseValues) -> dict[str, Any]:
    """*values* as plain JSON (KAMP-845 stores the top candidates' values)."""
    return {
        "mbid": values.mbid,
        "title": values.title,
        "album_artist": values.album_artist,
        "date": values.date,
        "original_date": values.original_date,
        "label": values.label,
        "release_group_mbid": values.release_group_mbid,
        "media": [
            {
                "position": m.position,
                "format": m.format,
                "track_count": m.track_count,
                "tracks": [
                    {
                        "disc": t.disc,
                        "position": t.position,
                        "title": t.title,
                        "artist": t.artist,
                        "recording_mbid": t.recording_mbid,
                        "length": t.length,
                    }
                    for t in m.tracks
                ],
            }
            for m in values.media
        ],
    }


def release_values_from_json(data: Mapping[str, Any]) -> ReleaseValues:
    """The inverse of :func:`release_values_to_json`.

    Also reads the ``to_jsonable`` form the evidence has stored since
    KAMP-862 (``evidence.album.match.release``): the same keys, so a pre-845
    review's best release is usable without a MusicBrainz request. A
    missing key reads as empty, never raises: stored rows outlive builds.
    """
    media = []
    for m in data.get("media") or []:
        tracks = tuple(
            ReleaseTrack(
                disc=int(t.get("disc") or 0),
                position=int(t.get("position") or 0),
                title=str(t.get("title") or ""),
                artist=str(t.get("artist") or ""),
                recording_mbid=str(t.get("recording_mbid") or ""),
                length=float(t.get("length") or 0.0),
            )
            for t in m.get("tracks") or []
        )
        media.append(
            ReleaseMedium(
                position=int(m.get("position") or 0),
                format=str(m.get("format") or ""),
                track_count=int(m.get("track_count") or len(tracks)),
                tracks=tracks,
            )
        )
    return ReleaseValues(
        mbid=str(data.get("mbid") or ""),
        title=str(data.get("title") or ""),
        album_artist=str(data.get("album_artist") or ""),
        date=str(data.get("date") or ""),
        original_date=str(data.get("original_date") or ""),
        label=str(data.get("label") or ""),
        release_group_mbid=str(data.get("release_group_mbid") or ""),
        media=tuple(media),
    )


# ---------------------------------------------------------------- evidence


@dataclass(frozen=True)
class Completeness:
    """Shares of the readable tracks carrying each fact (0..1)."""

    known_tracks: int
    #: Tracks that could not be read: in no share (KAMP-798).
    unknown_tracks: int
    track_number: float
    album: float
    album_artist: float
    year: float
    title: float
    #: Share carrying all five at once.
    all_five: float


@dataclass(frozen=True)
class Consistency:
    """How the readable tracks agree with each other."""

    field_stats: Mapping[str, FieldStat]
    #: Tracks sharing a disc and number with another track (a FLAC and MP3
    #: copy of one track is one track), after local repairs.
    duplicate_numbers: int
    #: Numbers missing below each disc's highest, after local repairs.
    gapped_numbers: int
    filename_numbering: FilenameNumbering
    #: Release years the tracks carry, before repairs.
    distinct_years: tuple[str, ...]


MatchTier = Literal["ranked", "none"]

#: ``ReleaseChoice.source``: which lookup path chose (KAMP-861); ``""``
#: when the caller didn't say.
#: ``album`` (KAMP-894) is one album search settled by every title and
#: length, so it decides like ``recordings``; ``album_search`` is the name
#: alone, when no track was found.
MatchSource = Literal["", "recordings", "album", "album_search", "mbid"]
MATCH_SOURCES: tuple[MatchSource, ...] = (
    "",
    "recordings",
    "album",
    "album_search",
    "mbid",
)

#: How the lookup ended when it found nothing: ``none`` (it ran, or there
#: was none), ``failed`` (MusicBrainz could not be reached), ``refused``
#: (a 400/401). Mapping an exception to it is KAMP-862's.
LookupOutcome = Literal["none", "failed", "refused"]
LOOKUP_OUTCOMES: tuple[LookupOutcome, ...] = ("none", "failed", "refused")


@dataclass(frozen=True)
class MatchEvidence:
    """What MusicBrainz said, and how the files compare with the best release."""

    #: ``ranked``: KAMP-76 ranked the candidates (every lookup path ranks
    #: since KAMP-861). ``none``: no release found.
    tier: MatchTier
    #: Which lookup chose; ``album_search`` is flagged (KAMP-862).
    source: MatchSource = ""
    #: How a lookup that found nothing ended: the hold's reason (KAMP-862).
    lookup: LookupOutcome = "none"
    candidates: int = 0
    best: CandidateScore | None = None
    runner_up: CandidateScore | None = None
    margin: float | None = None
    close_runner_up: bool = False
    release: ReleaseValues | None = None
    #: Tracks on the best release's audio media.
    release_track_count: int = 0
    #: Distinct tracks in the folder, unreadable ones included (a FLAC and
    #: an MP3 copy are one).
    files: int = 0
    #: Compared medium by medium (every file names its disc), else the
    #: folder against the whole release.
    per_medium: bool = False
    #: Tracks a present medium (or the release) has and the folder lacks.
    missing_tracks: int = 0
    #: Files beyond what the release (or their medium) holds.
    extra_files: int = 0
    #: Audio media of the release with no file at all.
    missing_media: tuple[int, ...] = ()
    #: Whether file lengths agree with the release; None when unknown (fewer
    #: than four comparable lengths, KAMP-76).
    durations_agree: bool | None = None

    @property
    def track_count_agrees(self) -> bool:
        return not (self.missing_tracks or self.extra_files or self.missing_media)


@dataclass(frozen=True)
class AlbumEvidence:
    """Everything :func:`decide` weighs for one album."""

    #: Every track, sorted by path; unreadable ones included.
    tracks: tuple[TrackTags, ...]
    completeness: Completeness
    consistency: Consistency
    match: MatchEvidence
    normalization: AlbumNormalization
    #: The normaliser's patches the import would write (KAMP-836's filter).
    local_patches: tuple[TagPatch, ...]
    #: rel path -> KAMP-840 tag field -> source; missing means ``import``.
    provenance: Mapping[str, Mapping[str, str]]
    #: rel path -> (disc, position) of the release track it is.
    pairing: Mapping[str, tuple[int, int]]
    #: rel path -> fingerprint; carried for KAMP-340, not used yet.
    fingerprint: Mapping[str, str]

    @property
    def exempt(self) -> str | None:
        return self.normalization.exempt


def _share(n: int, of: int) -> float:
    return n / of if of else 0.0


def _has_title(t: TrackTags) -> bool:
    """A real title: present, and not copied from a numbered file name."""
    if not t.title.strip():
        return False
    copied = normalize_text(t.title) == normalize_text(t.filename_stem)
    return not (copied and name_has_number(t.filename_stem))


def _completeness(known: Sequence[TrackTags], unknown: int) -> Completeness:
    facts = [
        (
            bool(t.track_number),
            bool(t.album.strip()),
            bool(t.shown_album_artist.strip()),
            bool(year_of(t.date)),
            _has_title(t),
        )
        for t in known
    ]
    n = len(known)

    def share(i: int) -> float:
        return _share(sum(1 for f in facts if f[i]), n)

    return Completeness(
        known_tracks=n,
        unknown_tracks=unknown,
        track_number=share(0),
        album=share(1),
        album_artist=share(2),
        year=share(3),
        title=share(4),
        all_five=_share(sum(1 for f in facts if all(f)), n),
    )


def _numbering(repaired: Sequence[TrackTags]) -> tuple[int, int]:
    """(duplicate, gapped) track numbers per disc."""
    positions: dict[tuple[int, int], set[str]] = defaultdict(set)
    for t in repaired:
        if t.track_number:
            positions[(t.disc_number or 0, t.track_number)].add(copy_key(t.rel_path))
    duplicates = sum(len(keys) for keys in positions.values() if len(keys) > 1)
    by_disc: dict[int, set[int]] = defaultdict(set)
    for disc, number in positions:
        by_disc[disc].add(number)
    gaps = sum(max(nums) - len(nums) for nums in by_disc.values())
    return duplicates, gaps


def _distinct_copies(tracks: Sequence[TrackTags]) -> int:
    return len({copy_key(t.rel_path) for t in tracks})


def _counts(
    tracks: Sequence[TrackTags], repaired: Sequence[TrackTags], rel: ReleaseValues
) -> dict[str, Any]:
    """Compare the folder's tracks with the release's audio media."""
    media = {m.position: m.track_count for m in rel.audio_media}
    files = _distinct_copies(tracks)
    unknown = any(not t.read_ok for t in tracks)
    if repaired and not unknown and all(t.disc_number for t in repaired):
        per_disc: dict[int, set[str]] = defaultdict(set)
        for t in repaired:
            per_disc[t.disc_number or 0].add(copy_key(t.rel_path))
        missing = extra = 0
        absent: list[int] = []
        for disc in sorted(set(media) | set(per_disc)):
            have, want = len(per_disc.get(disc, ())), media.get(disc, 0)
            if not have:
                absent.append(disc)
            else:
                missing += max(0, want - have)
                extra += max(0, have - want)
        return {
            "files": files,
            "per_medium": True,
            "missing_tracks": missing,
            "extra_files": extra,
            "missing_media": tuple(absent),
        }
    total = rel.track_count
    return {
        "files": files,
        "per_medium": False,
        "missing_tracks": max(0, total - files),
        "extra_files": max(0, files - total),
        "missing_media": (),
    }


def _match(
    tracks: Sequence[TrackTags],
    repaired: Sequence[TrackTags],
    ranking: ReleaseRanking | None,
    release: ReleaseValues | None,
    source: MatchSource,
    lookup: LookupOutcome,
) -> MatchEvidence:
    # Checked at run time too: the harness child passes ReleaseChoice.source,
    # a plain str, and a typo would otherwise be carried silently.
    if source not in MATCH_SOURCES:
        raise ValueError(f"{source!r} is not a lookup source")
    if lookup not in LOOKUP_OUTCOMES:
        raise ValueError(f"{lookup!r} is not a lookup outcome")
    if ranking is None:
        if release is not None:
            raise ValueError("release values without a ranking")
        if source:
            raise ValueError("a lookup source without a ranking")
        return MatchEvidence(tier="none", lookup=lookup, files=_distinct_copies(tracks))
    if lookup != "none":
        raise ValueError("a ranked match cannot also be a failed lookup")
    if release is None or release.mbid != ranking.best.mbid:
        raise ValueError("release values must be the best candidate's")
    duration = ranking.best.components.get("duration")
    return MatchEvidence(
        tier="ranked",
        source=source,
        candidates=len(ranking.ranked),
        best=ranking.best,
        runner_up=ranking.runner_up,
        margin=ranking.margin,
        close_runner_up=ranking.close_runner_up,
        release=release,
        release_track_count=release.track_count,
        durations_agree=None if duration is None else duration >= DURATION_AGREE_MIN,
        **_counts(tracks, repaired, release),
    )


def _default_pairing(
    repaired: Sequence[TrackTags], release: ReleaseValues | None
) -> dict[str, tuple[int, int]]:
    """Pair each readable track with the release track at its position.

    A stand-in until KAMP-842 hands over the product matcher's own pairing:
    a file with no disc number pairs with the release's only audio medium,
    and with none when there are several.
    """
    if release is None:
        return {}
    audio = release.audio_media
    only = audio[0].position if len(audio) == 1 else None
    out: dict[str, tuple[int, int]] = {}
    for t in repaired:
        disc = t.disc_number or only
        if disc and t.track_number and release.track_at(disc, t.track_number):
            out[t.rel_path] = (disc, t.track_number)
    return out


def _provenance(
    provenance: Mapping[str, Mapping[str, str]] | None,
) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for rel, fields in (provenance or {}).items():
        for name, source in fields.items():
            if name not in TAG_FIELDS:
                raise ValueError(f"{name!r} is not a KAMP-840 tag field")
            out.setdefault(rel, {})[name] = parse_source(source)
    return out


def build_album_evidence(
    tracks: Sequence[TrackTags],
    ranking: ReleaseRanking | None,
    *,
    release: ReleaseValues | None = None,
    source: MatchSource = "",
    lookup: LookupOutcome = "none",
    normalization: AlbumNormalization | None = None,
    provenance: Mapping[str, Mapping[str, str]] | None = None,
    pairing: Mapping[str, tuple[int, int]] | None = None,
    fingerprint: Mapping[str, str] | None = None,
    exempt: str | None = None,
) -> AlbumEvidence:
    """Gather one album's evidence (pure; the order of *tracks* is irrelevant).

    *ranking* is ``tagger.choose_release``'s (None when nothing was ranked);
    *release* is then the best candidate's :func:`release_values`, required.
    *source* is the choice's ``ReleaseChoice.source`` and *lookup* how a
    lookup that found nothing ended (see :data:`LookupOutcome`); both are
    read by :func:`decide` since KAMP-862. A
    source needs a ranking, and a failed lookup has none. *normalization*
    defaults to ``assess_album(tracks, exempt=exempt)``. *provenance* is
    keyed by KAMP-840's tag fields (``release_date``, not ``date``).
    *pairing* defaults to each track's own disc and number (see
    :func:`_default_pairing`).
    """
    ordered = tuple(sorted(tracks, key=lambda t: t.rel_path))
    known = [t for t in ordered if t.read_ok]
    if normalization is None:
        normalization = assess_album(ordered, exempt=exempt)
    local = patches_for_import(normalization, file_count=len(ordered))
    repaired = list(apply_patches(known, local))
    duplicates, gaps = _numbering(repaired)
    consistency = Consistency(
        field_stats=dict(normalization.field_stats),
        duplicate_numbers=duplicates,
        gapped_numbers=gaps,
        filename_numbering=normalization.filename_numbering,
        distinct_years=tuple(
            sorted({y for y in (year_of(t.date) for t in known) if y})
        ),
    )
    match = _match(ordered, repaired, ranking, release, source, lookup)
    return AlbumEvidence(
        tracks=ordered,
        completeness=_completeness(known, len(ordered) - len(known)),
        consistency=consistency,
        match=match,
        normalization=normalization,
        local_patches=local,
        provenance=_provenance(provenance),
        pairing=(
            dict(pairing)
            if pairing is not None
            else _default_pairing(repaired, match.release)
        ),
        fingerprint=dict(fingerprint or {}),
    )


# ---------------------------------------------------------------- decide

#: Below this KAMP-76 evidence score the best candidate is rejected (hold).
#: Provisional: offline runs could not calibrate it (KAMP-839 build report).
HOLD_BELOW = 0.6
#: At or above this the best candidate is confident; between the two it is
#: weak (fix and flag). Provisional, as above.
CONFIDENT_AT = 0.85

Confidence = Literal["confident", "weak", "reject"]
Outcome = Literal["auto_fix", "fix_and_flag", "hold", "exempt"]


def match_confidence(match: MatchEvidence) -> Confidence:
    """How far the best candidate can be trusted: the one seam KAMP-858
    replaces with a calibrated distance.

    It takes the whole :class:`MatchEvidence` (best, runner-up, margin,
    track-count comparison, durations), so 858 can change the body without
    changing the signature. A missing track is not judged here: it is its
    own reason (incomplete tracklist).
    """
    best = match.best
    if best is None:
        return "reject"
    if (
        best.evidence < HOLD_BELOW
        or match.extra_files
        or match.durations_agree is False
    ):
        return "reject"
    # Unknown durations (three tracks or fewer, or no lengths) were never
    # measured by KAMP-854's calibration: never confident on their own.
    if best.evidence < CONFIDENT_AT or match.durations_agree is None:
        return "weak"
    return "confident"


#: Normaliser rules that are guesses about missing artist or album tags.
_ARTIST_GUESSES = frozenset(
    {"album_artist.from_track_artists", "album_artist.various_artists"}
)
_FILENAME_NUMBERS = "track_number.filename"

FieldKey = tuple[str, str]
MbValue = str | int | bool


@dataclass(frozen=True)
class AlbumDecision:
    """What the import should do with one album (plain values: KAMP-841
    persists it through :meth:`to_json`)."""

    outcome: Outcome
    #: Every reason that applies, in :data:`REASON_ORDER`. Empty only for
    #: auto-fix and exempt.
    reasons: tuple[Reason, ...] = ()
    #: (rel path, evidence field) -> the value MusicBrainz would write.
    #: Always empty on a hold.
    mb_values: Mapping[FieldKey, MbValue] = field(default_factory=dict)
    #: The normaliser's import patches, minus fields the user edited.
    local_patches: tuple[TagPatch, ...] = ()
    #: (rel path, evidence field) a writer would have changed but the user
    #: edited it.
    kept_user_fields: frozenset[FieldKey] = frozenset()
    exempt: str | None = None

    def __post_init__(self) -> None:
        if self.outcome == "hold" and self.mb_values:
            raise ValueError("a hold never carries MusicBrainz data")

    @property
    def mb_fields(self) -> frozenset[FieldKey]:
        return frozenset(self.mb_values)

    @property
    def writes_musicbrainz(self) -> bool:
        return bool(self.mb_values)

    def to_json(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "reasons": [r.value for r in self.reasons],
            "mb_values": [
                [rel, name, v] for (rel, name), v in sorted(self.mb_values.items())
            ],
            "local_patches": [
                {
                    "rel_path": p.rel_path,
                    "field": p.field,
                    "old": p.old,
                    "new": p.new,
                    "rule": p.rule,
                    "basis": p.basis,
                }
                for p in self.local_patches
            ],
            "kept_user_fields": sorted(
                [rel, name] for rel, name in self.kept_user_fields
            ),
            "exempt": self.exempt,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> AlbumDecision:
        # A retired code reads as its successor (RETIRED_REASONS), in the
        # stored order; a successor stored beside it is not repeated.
        return cls(
            outcome=data["outcome"],
            reasons=tuple(dict.fromkeys(reason_from_code(r) for r in data["reasons"])),
            mb_values={(rel, name): v for rel, name, v in data["mb_values"]},
            local_patches=tuple(TagPatch(**p) for p in data["local_patches"]),
            kept_user_fields=frozenset(
                (rel, name) for rel, name in data["kept_user_fields"]
            ),
            exempt=data["exempt"],
        )


def _source(evidence: AlbumEvidence, rel: str, name: str) -> str | None:
    prov = PROVENANCE_FIELD.get(name)
    if prov is None:
        return None
    return evidence.provenance.get(rel, {}).get(prov)


def _user_owned(evidence: AlbumEvidence, rel: str, name: str) -> bool:
    source = _source(evidence, rel, name)
    return source is not None and not mb_may_overwrite(parse_source(source))


def track_values(release: ReleaseValues, track: ReleaseTrack) -> dict[str, MbValue]:
    """What MusicBrainz writes on one track (empty values are never written).

    Public since KAMP-845: the Review API proposes exactly what the import
    would have written, so both read this one rule.
    """
    medium = next(m for m in release.media if m.position == track.disc)
    values: dict[str, MbValue] = {
        "title": track.title,
        "artist": track.artist,
        "album": release.title,
        "album_artist": release.album_artist,
        "date": release.date,
        "original_date": release.original_date,
        "label": release.label,
        "release_mbid": release.mbid,
        "release_group_mbid": release.release_group_mbid,
        "recording_mbid": track.recording_mbid,
        "track_number": track.position,
        "disc_number": track.disc,
        "track_total": medium.track_count,
        "disc_total": len(release.audio_media),
        "compilation": normalize_text(release.album_artist) == "various artists",
    }
    return {k: v for k, v in values.items() if v != "" and k in MB_OVERWRITE}


def release_level_values(release: ReleaseValues) -> dict[str, MbValue]:
    """What MusicBrainz writes on a track it can't place on the release.

    The album-level values only, as the live writer always gave an
    unmatched track (``_apply_release``): never a title, credit, recording
    id, number or total, which would be another track's.
    """
    values: dict[str, MbValue] = {
        "album": release.title,
        "album_artist": release.album_artist,
        "date": release.date,
        "original_date": release.original_date,
        "label": release.label,
        "release_mbid": release.mbid,
        "release_group_mbid": release.release_group_mbid,
    }
    return {k: v for k, v in values.items() if v != "" and k in MB_OVERWRITE}


def _same(name: str, current: Any, mb: MbValue) -> bool:
    if isinstance(mb, str):
        return normalize_text(str(current or "")) == normalize_text(mb)
    return bool(current == mb)


def _mb_values(
    evidence: AlbumEvidence,
) -> tuple[dict[FieldKey, MbValue], set[FieldKey]]:
    """(what MusicBrainz would write, user fields it would have changed)."""
    release = evidence.match.release
    if release is None:
        return {}, set()
    by_path = {t.rel_path: t for t in evidence.tracks if t.read_ok}
    out: dict[FieldKey, MbValue] = {}
    kept: set[FieldKey] = set()
    for rel, current in sorted(by_path.items()):
        place = evidence.pairing.get(rel)
        track = release.track_at(*place) if place is not None else None
        # KAMP-862: an unpaired track still gets the release-level values.
        proposed = (
            track_values(release, track)
            if track is not None
            else release_level_values(release)
        )
        for name, value in proposed.items():
            # TrackTags has no label, so a user label is never known equal.
            now = getattr(current, name, None)
            if _user_owned(evidence, rel, name):
                if now is None or not _same(name, now, value):
                    kept.add((rel, name))
                continue
            out[(rel, name)] = value
    return out, kept


#: How a lookup that found nothing ended -> the hold's reason (KAMP-862).
_LOOKUP_REASON: Mapping[LookupOutcome, Reason] = {
    "none": Reason.NO_MATCH_FOUND,
    "failed": Reason.LOOKUP_FAILED,
    "refused": Reason.LOOKUP_REFUSED,
}


def writable_local_patches(evidence: AlbumEvidence) -> tuple[TagPatch, ...]:
    """The normaliser's import patches minus every field the user edited.

    What the import's local repair may write (KAMP-862), and exactly the
    ``local_patches`` :func:`decide` returns.
    """
    return tuple(
        p
        for p in evidence.local_patches
        if not _user_owned(evidence, p.rel_path, p.field)
    )


def decide(evidence: AlbumEvidence) -> AlbumDecision:
    """Auto-fix, fix and flag, or hold one album.

    One precedence: every hold reason and every flag reason is collected;
    any hold reason makes it a hold (listing the flags too), else any flag
    makes it fix-and-flag, else it is auto-fix. A hold carries no
    MusicBrainz value. A field the user edited (KAMP-840) is written by
    neither MusicBrainz nor the normaliser.

    KAMP-862: a lookup that found nothing holds with how it ended
    (``no_match_found``, ``lookup_failed`` or ``lookup_refused``). A match
    from the album-name search alone is flagged ``album_search_only``; a
    match on the files' own release MBID claim is not flagged for its
    source (a tagged EP of three tracks or fewer is still weak, because no
    lengths were compared).
    """
    if evidence.exempt:
        return AlbumDecision(outcome="exempt", exempt=evidence.exempt)
    holds: set[Reason] = set()
    flags: set[Reason] = set()
    match = evidence.match
    if evidence.completeness.unknown_tracks:
        holds.add(Reason.UNREADABLE_TRACKS)
    if match.tier == "none":
        holds.add(_LOOKUP_REASON[match.lookup])
    else:
        if match.source == "album_search":
            flags.add(Reason.ALBUM_SEARCH_ONLY)
        confidence = match_confidence(match)
        if confidence == "reject":
            holds.add(Reason.LOW_CONFIDENCE_MATCH)
        elif confidence == "weak":
            flags.add(Reason.LOW_CONFIDENCE_MATCH)
        if match.missing_tracks:
            holds.add(Reason.INCOMPLETE_TRACKLIST)
        if match.missing_media:
            # One whole disc on its own: its tracks are all here.
            flags.add(Reason.INCOMPLETE_TRACKLIST)
        if match.close_runner_up:
            flags.add(Reason.SEVERAL_CLOSE_MATCHES)

    local = list(writable_local_patches(evidence))
    kept: set[FieldKey] = {
        (p.rel_path, p.field) for p in evidence.local_patches if p not in local
    }
    rules = {p.rule for p in local}
    known = [t for t in evidence.tracks if t.read_ok]
    repaired = apply_patches(known, local)
    if any(not t.track_number for t in repaired):
        holds.add(Reason.NO_TRACK_NUMBERS)
    elif _FILENAME_NUMBERS in rules:
        flags.add(Reason.NO_TRACK_NUMBERS)
    if len(evidence.consistency.distinct_years) > 1:
        flags.add(Reason.YEAR_CONFLICT)
    if (
        any(not t.album.strip() or not t.shown_album_artist.strip() for t in known)
        or rules & _ARTIST_GUESSES
    ):
        flags.add(Reason.MISSING_ARTIST_OR_ALBUM)

    mb, mb_kept = _mb_values(evidence)
    kept |= mb_kept
    if kept:
        flags.add(Reason.USER_EDIT_KEPT)
    outcome: Outcome = "hold" if holds else "fix_and_flag" if flags else "auto_fix"
    return AlbumDecision(
        outcome=outcome,
        reasons=tuple(r for r in REASON_ORDER if r in holds | flags),
        mb_values={} if outcome == "hold" else mb,
        local_patches=tuple(local),
        kept_user_fields=frozenset(kept),
    )
