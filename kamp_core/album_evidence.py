"""Per-album evidence: fix, fix and flag, or hold (KAMP-839).

Pure: no file, network, DB or clock, and none of musicbrainzngs, mutagen or
sqlite3 (a fresh-interpreter test checks it). The caller reads the files,
asks MusicBrainz and reads provenance; this module only weighs what they
found. Nothing here is wired into the import pipeline or Re-check yet
(KAMP-842).

:func:`build_album_evidence` gathers four kinds of evidence about one
album:

- **completeness**: how many readable tracks carry a track number, an
  album, an album artist, a year and a real title;
- **consistency**: the normaliser's dominant values, duplicate and missing
  track numbers per disc, how file names relate to the numbers, the years;
- **MusicBrainz agreement**: the ranked candidates (KAMP-76), the margin,
  whether the files and the best release agree on track count and length,
  and the best release's own values (so a user edit can be compared);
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
from dataclasses import dataclass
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
    them; a track's artist falls back to the release's.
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
                    artist=credit_phrase(credit) or album_artist,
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


MatchTier = Literal["ranked", "unranked", "none"]


@dataclass(frozen=True)
class MatchEvidence:
    """What MusicBrainz said, and how the files compare with the best release."""

    #: ``ranked``: KAMP-76 ranked the candidates. ``unranked``: tier 2 (the
    #: album search) found a release with nothing to rank. ``none``: no
    #: release found.
    tier: MatchTier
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
    unranked: bool,
) -> MatchEvidence:
    if ranking is None:
        if release is not None:
            raise ValueError("release values without a ranking")
        return MatchEvidence(
            tier="unranked" if unranked else "none",
            files=_distinct_copies(tracks),
        )
    if unranked:
        raise ValueError("a ranked match cannot also be unranked")
    if release is None or release.mbid != ranking.best.mbid:
        raise ValueError("release values must be the best candidate's")
    duration = ranking.best.components.get("duration")
    return MatchEvidence(
        tier="ranked",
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
    unranked: bool = False,
    normalization: AlbumNormalization | None = None,
    provenance: Mapping[str, Mapping[str, str]] | None = None,
    pairing: Mapping[str, tuple[int, int]] | None = None,
    fingerprint: Mapping[str, str] | None = None,
    exempt: str | None = None,
) -> AlbumEvidence:
    """Gather one album's evidence (pure; the order of *tracks* is irrelevant).

    *ranking* is ``tagger.choose_release``'s (None when nothing was ranked);
    *release* is then the best candidate's :func:`release_values`, required.
    *unranked* marks a tier-2 match with no ranking. *normalization*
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
    match = _match(ordered, repaired, ranking, release, unranked)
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
