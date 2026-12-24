"""Choose a MusicBrainz release by evidence (KAMP-76).

Tier 1 of Kamp's lookup used to take whichever release the per-track
recording searches voted for most, and on a tie (every edition of an album
carries the same recordings, so editions tie by construction) whichever
came first. This module scores each hydrated candidate against what the
files say instead, and keeps every part of the score so a choice can be
explained (KAMP-839 shows the breakdown).

Pure: inputs are the files' observations and musicbrainzngs-parsed release
dicts (what ``get_release_by_id`` returns); nothing here fetches. Album and
album-artist similarity come from :func:`kamp_core.release_match.score_release`,
the harness's Picard-rule reference, so the two agree on what "similar"
means.

The score of a candidate is the weighted mean of the components it can be
judged on. A component that can't be judged (no lengths on either side,
three tracks or fewer, no album tag) is left out of both the numerator and
the denominator: unknown is neutral, never a penalty. When at least one
candidate is a physical release, a small :data:`FORMAT_WEIGHT` favours the
physical ones; it is sized below any real difference in evidence, so it
only decides between editions the files can't tell apart. Ties then go to a
preferred country, then the earliest date, then the MBID (deterministic).

Every constant below is provisional: they were set on the synthetic
harness fixture (n is tiny), not on real MusicBrainz data, until the user's
online cache fill gives the real score distribution (KAMP-76 PR).
"""

from __future__ import annotations

import re
import statistics
from collections import Counter
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .release_match import ClusterMetadata, score_release, similarity2

#: Weights of the evidence components. The album, album artist and title
#: weights follow the reference's Picard-recalled values (17, 6; title 13
#: from its track comparison), length 10 likewise; track count is raised
#: from the reference's 5 because it is compared per medium here and is what
#: tells a deluxe edition from the plain one.
WEIGHTS: Mapping[str, float] = {
    "album": 17,
    "album_artist": 6,
    "track_count": 8,
    "titles": 13,
    "duration": 10,
}

#: The component names, in report order.
COMPONENTS: tuple[str, ...] = tuple(WEIGHTS)

#: Medium formats counted as physical (MusicBrainz's format names).
#: "Digital Media" and anything unlisted are not; a missing format is
#: unknown and gets no bonus and no penalty.
PHYSICAL_FORMATS: frozenset[str] = frozenset(
    {"Vinyl", '12" Vinyl', '7" Vinyl', "CD", "HDCD", "SACD", "Cassette"}
)

#: Share of the score given to a physical format when any candidate has
#: one. Below one track's title mismatch on a 12-track album (13/54/12),
#: so evidence always decides first.
FORMAT_WEIGHT = 0.01

#: A median per-track length difference up to this many seconds agrees
#: fully (ripping offsets, pregaps, encoder padding).
DURATION_AGREE_S = 3.0

#: ...and at this many seconds or more scores 0 (the reference's 30 s).
DURATION_ZERO_S = 30.0

#: Fewer paired lengths than this and duration is unknown: three tracks or
#: fewer say nothing reliable about an edition.
MIN_DURATION_PAIRS = 4

#: A file pairs with a release track (for its length) only when the titles
#: are at least this similar.
TITLE_PAIR_MIN = 0.6

#: A runner-up within this much of the best is "close" (KAMP-839 decides
#: what to do with it; the beets data showed the gap alone does not separate
#: right from wrong, so it is a signal, not a verdict).
RUNNER_UP_MARGIN = 0.05

#: Countries that win a tie, best first. Empty: no preference, so the date
#: decides. A parameter of :func:`rank_releases` for callers that have one.
PREFERRED_COUNTRIES: tuple[str, ...] = ()

_DATE = re.compile(r"^(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?")


@dataclass(frozen=True)
class ObservedTrack:
    """What one file says about itself. 0 / "" means unknown."""

    title: str
    artist: str = ""
    album: str = ""
    album_artist: str = ""
    track_number: int = 0
    disc_number: int = 0
    duration: float = 0.0  # seconds


@dataclass(frozen=True)
class CandidateScore:
    """One candidate release's score, with every part kept."""

    mbid: str
    #: Evidence plus the format weight, 0..1; what the ranking sorts on.
    score: float
    #: The weighted mean of the known components, 0..1.
    evidence: float
    #: Each of :data:`COMPONENTS`, 0..1, or None when it can't be judged.
    components: Mapping[str, float | None]
    #: True physical, False digital or other, None no format given.
    physical: bool | None
    country: str
    date: str
    #: Tracks on every medium of the release (KAMP-839 compares the files
    #: with it; a medium without a track count counts its track list).
    release_track_count: int = 0


@dataclass(frozen=True)
class ReleaseRanking:
    """Every candidate, best first, and how close the runner-up is."""

    ranked: tuple[CandidateScore, ...]

    @property
    def best(self) -> CandidateScore:
        return self.ranked[0]

    @property
    def runner_up(self) -> CandidateScore | None:
        return self.ranked[1] if len(self.ranked) > 1 else None

    @property
    def margin(self) -> float | None:
        """Best minus runner-up score; None with a single candidate."""
        second = self.runner_up
        return None if second is None else self.best.score - second.score

    @property
    def close_runner_up(self) -> bool:
        margin = self.margin
        return margin is not None and margin < RUNNER_UP_MARGIN


def date_sort_key(date: str) -> int:
    """An int that sorts dates earliest first; partial dates last in their
    year or month (their precision is unknown), no date after all."""
    m = _DATE.match(date or "")
    if not m:
        return 99_999_999
    year, month, day = m.group(1), m.group(2), m.group(3)
    return int(year) * 10_000 + int(month or 13) * 100 + int(day or 32)


def _most_common(values: Sequence[str]) -> str:
    counts = Counter(v for v in values if v)
    if not counts:
        return ""
    top = max(counts.values())
    return sorted(v for v, n in counts.items() if n == top)[0]


def _ratio(a: int, b: int) -> float:
    return min(a, b) / max(a, b) if a and b else 0.0


def _media_counts(raw: Mapping[str, Any]) -> dict[int, int]:
    counts: dict[int, int] = {}
    for i, medium in enumerate(raw.get("medium-list", []), start=1):
        pos = str(medium.get("position", i))
        disc = int(pos) if pos.isdigit() else i
        count = medium.get("track-count")
        counts[disc] = (
            int(count) if count is not None else len(medium.get("track-list", []))
        )
    return counts


def _track_count(observed: Sequence[ObservedTrack], raw: Mapping[str, Any]) -> float:
    """Per medium when every file names its disc, else the folder against
    the whole release; each pair scores min/max, a missing side 0."""
    media = _media_counts(raw)
    if observed and all(t.disc_number for t in observed):
        files = Counter(t.disc_number for t in observed)
        discs = sorted(set(files) | set(media))
        return sum(_ratio(files[d], media.get(d, 0)) for d in discs) / len(discs)
    return _ratio(len(observed), sum(media.values()))


def _release_tracks(raw: Mapping[str, Any]) -> list[tuple[str, float]]:
    """(title, length in seconds or 0) of every track on the release."""
    out = []
    for medium in raw.get("medium-list", []):
        for t in medium.get("track-list", []):
            rec = t.get("recording", {})
            title = str(t.get("title") or rec.get("title", ""))
            length = t.get("length") or rec.get("length")
            out.append((title, int(length) / 1000.0 if length else 0.0))
    return out


def _titles_and_duration(
    observed: Sequence[ObservedTrack], raw: Mapping[str, Any]
) -> tuple[float | None, float | None]:
    tracks = _release_tracks(raw)
    titled = [t for t in observed if t.title]
    if not titled or not tracks:
        return None, None
    sims: list[float] = []
    diffs: list[float] = []
    for t in titled:
        # Best title match; ties to the earlier track, so it is deterministic.
        sim, length = max(
            ((similarity2(t.title, title), length) for title, length in tracks),
            key=lambda p: p[0],
        )
        sims.append(sim)
        if sim >= TITLE_PAIR_MIN and t.duration > 0 and length > 0:
            diffs.append(abs(t.duration - length))
    titles = sum(sims) / len(sims)
    if len(diffs) < MIN_DURATION_PAIRS:
        return titles, None
    median = statistics.median(diffs)
    span = DURATION_ZERO_S - DURATION_AGREE_S
    duration = max(0.0, min(1.0, 1.0 - (median - DURATION_AGREE_S) / span))
    return titles, duration


def evidence_components(
    observed: Sequence[ObservedTrack], raw: Mapping[str, Any]
) -> dict[str, float | None]:
    """Each of :data:`COMPONENTS` for *raw*, 0..1, or None when unknown."""
    cluster = ClusterMetadata(
        album=_most_common([t.album for t in observed]),
        albumartist=_most_common([t.album_artist or t.artist for t in observed]),
        totaltracks=0,  # compared per medium below, not as one total
    )
    parts = score_release(cluster, raw).parts
    titles, duration = _titles_and_duration(observed, raw)
    return {
        "album": parts.get("album"),
        "album_artist": parts.get("albumartist"),
        "track_count": _track_count(observed, raw) if observed else None,
        "titles": titles,
        "duration": duration,
    }


def _physical(raw: Mapping[str, Any]) -> bool | None:
    formats = [m.get("format") for m in raw.get("medium-list", [])]
    known = [f for f in formats if f]
    if not known:
        return None
    return any(f in PHYSICAL_FORMATS for f in known)


def _evidence(components: Mapping[str, float | None]) -> float:
    known = {k: v for k, v in components.items() if v is not None}
    weight = sum(WEIGHTS[k] for k in known)
    return sum(v * WEIGHTS[k] for k, v in known.items()) / weight if weight else 0.0


def rank_releases(
    observed: Sequence[ObservedTrack],
    candidates: Sequence[Mapping[str, Any]],
    *,
    preferred_countries: Sequence[str] = PREFERRED_COUNTRIES,
) -> ReleaseRanking:
    """Score every candidate against *observed* and rank them, best first.

    Order: score (rounded, so float noise never decides), then a preferred
    country, then the earliest date, then the MBID. Raises ValueError with
    no candidates.
    """
    if not candidates:
        raise ValueError("no candidate releases to rank")
    format_applies = any(_physical(raw) for raw in candidates)
    scored = []
    for raw in candidates:
        components = evidence_components(observed, raw)
        evidence = _evidence(components)
        physical = _physical(raw)
        score = (
            (1.0 - FORMAT_WEIGHT) * evidence + FORMAT_WEIGHT * bool(physical)
            if format_applies
            else evidence
        )
        scored.append(
            CandidateScore(
                mbid=str(raw.get("id", "")),
                score=score,
                evidence=evidence,
                components=components,
                physical=physical,
                country=str(raw.get("country", "") or ""),
                date=str(raw.get("date", "") or ""),
                release_track_count=sum(_media_counts(raw).values()),
            )
        )
    countries = list(preferred_countries)

    def country_rank(c: CandidateScore) -> int:
        return countries.index(c.country) if c.country in countries else len(countries)

    scored.sort(
        key=lambda c: (
            -round(c.score, 9),
            country_rank(c),
            date_sort_key(c.date),
            c.mbid,
        )
    )
    return ReleaseRanking(tuple(scored))
