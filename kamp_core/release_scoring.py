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

from .album_tags import normalize_text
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

#: KAMP-894: what one album search must show before the per-track searches
#: are skipped. Stricter than any score above on purpose. The album search
#: looks up five editions of often many more, and the one it left out may be
#: the exact one, so "good enough to write" (the scorer calls lengths 8 s
#: off agreement) is not "no need to look further".
#: No single track may be further off than this. The scorer's own "agrees
#: fully" tolerance, applied to every track: a median hides half the album.
CONCLUSIVE_LENGTH_S = DURATION_AGREE_S
#: Within this of a perfect score, so an edition the album search can't see
#: (another title, say) could not have been more than a close runner-up.
CONCLUSIVE_EVIDENCE = 1.0 - RUNNER_UP_MARGIN
#: Mean title agreement. Below it the titles may be another album's, which
#: is for the per-track searches, and ``album_search_only``, to say.
CONCLUSIVE_TITLES = 0.95
#: The fewest files it can judge: fewer have no comparable lengths.
CONCLUSIVE_MIN_TRACKS = MIN_DURATION_PAIRS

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


# ------------------------------------------------ is one search enough? (894)


def shortlist_hits(
    observed: Sequence[ObservedTrack], hits: Sequence[Mapping[str, Any]], limit: int
) -> tuple[CandidateScore, ...]:
    """The *limit* search hits that fit the files best, best first.

    A hit has names, a format and track counts, but no titles or lengths, so
    this is the scorer's order on what is known: the count first, then a
    physical format, then the earliest date.
    """
    return rank_releases(observed, hits).ranked[:limit] if hits else ()


def _names_the_album(hit: CandidateScore) -> bool:
    """Whether *hit*'s names alone leave the evidence bar in reach."""
    best_case = {**hit.components, "track_count": 1.0, "titles": 1.0, "duration": 1.0}
    return _evidence(best_case) >= CONCLUSIVE_EVIDENCE


def could_be_conclusive(hit: CandidateScore) -> bool:
    """Whether looking *hit* up could still make it conclusive: the right
    track count, and names near enough. When no hit could, no lookup is
    worth making."""
    return hit.components["track_count"] == 1.0 and _names_the_album(hit)


def worth_looking_up(hit: CandidateScore) -> bool:
    """Whether *hit* could win, or be a close runner-up to a conclusive
    winner, if its titles and lengths turned out perfect. MusicBrainz pads
    every search with other albums that share a word; those can't."""
    best_case = {**hit.components, "titles": 1.0, "duration": 1.0}
    reach = CONCLUSIVE_EVIDENCE - RUNNER_UP_MARGIN - FORMAT_WEIGHT
    return _evidence(best_case) >= reach


def page_may_be_cut(
    observed: Sequence[ObservedTrack], hits: Sequence[Mapping[str, Any]], limit: int
) -> bool:
    """Whether a search for *limit* hits may have left out an edition.

    MusicBrainz ORs the words, so nearly every search has over a hundred
    results and a full page says nothing by itself. It was cut inside this
    album only if the hits it ends on still name it: those sharing the
    lowest search score, since the order among equals means nothing.
    """
    if len(hits) < limit:
        return False
    scores = [int(h.get("ext:score", 0)) for h in hits]
    last = [h for h, score in zip(hits, scores) if score == min(scores)]
    return any(_names_the_album(c) for c in shortlist_hits(observed, last, len(last)))


def fully_described(observed: Sequence[ObservedTrack]) -> bool:
    """Whether the files say enough for one album search to settle them.

    Every file has a title, a length and a track number of its own, and all
    of them name one album by one artist. The scorer leaves what a file
    doesn't say out of its means, so a few well-tagged tracks would
    otherwise speak for the rest. "Various Artists" names no one: a search
    by it finds everybody's compilation of that title.
    """
    places = {(t.disc_number, t.track_number) for t in observed}
    albums = {t.album.strip() for t in observed}
    artists = {(t.album_artist or t.artist).strip() for t in observed}
    return (
        len(observed) >= CONCLUSIVE_MIN_TRACKS
        and all(t.title.strip() and t.duration > 0 and t.track_number for t in observed)
        and len(places) == len(observed)
        and len(albums) == len(artists) == 1
        and "" not in albums | artists
        and normalize_text(next(iter(artists))) != "various artists"
    )


def _placed_tracks(raw: Mapping[str, Any]) -> dict[tuple[int, int], tuple[str, float]]:
    """(disc, number) -> (title, length) of every track on the release.

    Numbered as the tagger's ``_parse_release`` does, which decides what each
    file is given: the printed number, or the position for a vinyl's "A1".
    """
    lengths = iter(_release_tracks(raw))
    placed: dict[tuple[int, int], tuple[str, float]] = {}
    for i, medium in enumerate(raw.get("medium-list", []), start=1):
        disc = str(medium.get("position", i))
        for t in medium.get("track-list", []):
            number, position = str(t.get("number", "")), str(t.get("position", ""))
            n = number if number.isdigit() else position
            track = next(lengths)
            if disc.isdigit() and n.isdigit():
                placed[(int(disc), int(n))] = track
    return placed


def _agrees_track_by_track(
    observed: Sequence[ObservedTrack], raw: Mapping[str, Any]
) -> bool:
    """Every file is the release's track at its own number.

    The scorer pairs a title with its best match anywhere, so a resequenced
    edition scores 1.0, and the files would then be given each other's
    titles by number. Here another track may not match better than the one
    at the file's number, and that one's length has to agree.
    """
    placed = _placed_tracks(raw)
    discs = {disc for disc, _ in placed}
    for t in observed:
        # As the tagger's matcher: on a one-disc release the disc is moot.
        disc = next(iter(discs)) if len(discs) == 1 else t.disc_number
        track = placed.get((disc, t.track_number))
        if track is None:
            return False
        title, length = track
        here = similarity2(t.title, title)
        if here < TITLE_PAIR_MIN or any(
            similarity2(t.title, other) > here for other, _ in placed.values()
        ):
            return False
        if length <= 0 or abs(t.duration - length) > CONCLUSIVE_LENGTH_S:
            return False
    return True


def is_conclusive(
    observed: Sequence[ObservedTrack], raw: Mapping[str, Any], score: CandidateScore
) -> bool:
    """Whether *raw*, scored *score*, settles the album on its own (KAMP-894).

    True means the per-track searches are skipped, so nothing they would
    have found is ever seen: every part must agree and none may be unknown.
    A close runner-up doesn't matter here; the caller's ranking still says
    so, and the evidence decision flags it.
    """
    parts = score.components
    return (
        fully_described(observed)
        and parts["track_count"] == 1.0
        and parts["duration"] == 1.0
        and (parts["titles"] or 0.0) >= CONCLUSIVE_TITLES
        and score.evidence >= CONCLUSIVE_EVIDENCE
        and _agrees_track_by_track(observed, raw)
    )
