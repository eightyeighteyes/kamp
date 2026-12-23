"""A Picard-rule reference tagger: pick a release, map files to its tracks (KAMP-834).

The tag-compare harness needs a second opinion on every album Kamp tags.
This module reimplements the *approach* MusicBrainz Picard takes when it
clusters a folder and looks it up: score each candidate release against the
folder's album, album artist and track count; take the best above a
threshold; then pair each file with the release track it is most similar to
(title, artist, track number, length), never reusing a track. Picard is
GPLv2+, Kamp is GPLv3; no Picard code is copied here.

FIDELITY: UNVERIFIED. Picard 3.0.5's source could not be read for this
change (the installed app ships compiled 3.14 bytecode only, and the build
made no network fetches), so every weight and threshold below is from memory
of Picard's ``metadata.py``/``cluster.py``/``util/__init__.py`` and is marked
``UNVERIFIED``. Treat the reference as "a reasonable independent tagger",
not as Picard's exact output; the Picard spike in the harness README is the
check. KAMP-76 builds release scoring on :func:`score_release`.

Inputs are musicbrainzngs-parsed release dicts (what ``search_releases`` and
``get_release_by_id`` return), so the harness and the product parse
MusicBrainz responses with the same library.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .album_tags import TrackTags

#: Minimum release score to accept a cluster lookup. UNVERIFIED: Picard's
#: ``cluster_lookup_threshold`` option, default recalled as 0.7.
CLUSTER_LOOKUP_THRESHOLD = 0.7

#: Minimum file-to-track similarity to pair a file with a track. UNVERIFIED:
#: Picard's ``track_matching_threshold`` option, default recalled as 0.4.
TRACK_MATCH_THRESHOLD = 0.4

#: Release-comparison weights. UNVERIFIED: recalled from Picard's cluster
#: lookup (album 17, albumartist 6, totaltracks 5, releasetype 10; Picard
#: also weighs preferred countries/formats, which are unset by default and
#: so left out here).
RELEASE_WEIGHTS: Mapping[str, float] = {
    "album": 17,
    "albumartist": 6,
    "totaltracks": 5,
    "releasetype": 10,
}

#: Score of any release type when no type preference is configured.
#: UNVERIFIED: Picard's default ``release_type_scores`` value, recalled as 0.5.
DEFAULT_RELEASE_TYPE_SCORE = 0.5

#: Track-comparison weights. UNVERIFIED: recalled from Picard's
#: ``compare_to_track`` (title 13, artist 4, length 10); track number added
#: here so unnumbered and renumbered files are told apart deterministically.
TRACK_WEIGHTS: Mapping[str, float] = {
    "title": 13,
    "artist": 4,
    "tracknumber": 6,
    "length": 10,
}

#: Length difference at which the length part scores 0, in milliseconds.
#: UNVERIFIED: recalled from Picard's ``compare_to_track``.
LENGTH_SCORE_MAX_MS = 30000

#: The total-tracks part when the folder has fewer files than the release.
#: UNVERIFIED: recalled from Picard (more files than tracks scores 0).
FEWER_FILES_SCORE = 0.3

_SPLIT_WORDS = re.compile(r"\W+", re.UNICODE)


def _unaccent(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def astrcmp(a: str, b: str) -> float:
    """1 minus the Levenshtein distance over the longer length; 0..1."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        cur = [i]
        for j, cb in enumerate(b, start=1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return 1.0 - prev[-1] / max(len(a), len(b))


def similarity2(a: str, b: str) -> float:
    """Word-based similarity of two strings; 0..1, order-insensitive.

    Repeatedly pairs the most similar remaining words (by :func:`astrcmp`)
    and returns twice the summed pair scores over the total word count.
    """
    if a == b and a:
        return 1.0
    wa = [w for w in _SPLIT_WORDS.split(_unaccent(a).lower()) if w]
    wb = [w for w in _SPLIT_WORDS.split(_unaccent(b).lower()) if w]
    total = len(wa) + len(wb)
    if not wa or not wb:
        return 0.0
    score = 0.0
    while wa and wb:
        best, ia, ib = max(
            ((astrcmp(x, y), i, j) for i, x in enumerate(wa) for j, y in enumerate(wb)),
            key=lambda t: (t[0], -t[1], -t[2]),
        )
        if best == 0.0:
            break
        score += best
        del wa[ia]
        del wb[ib]
    return 2.0 * score / total


# ---------------------------------------------------------------- releases


@dataclass(frozen=True)
class ClusterMetadata:
    """What a folder is searched by: Picard's cluster of its files."""

    album: str
    albumartist: str
    totaltracks: int
    unmatched_reason: str = ""


@dataclass(frozen=True)
class ReleaseScore:
    score: float
    parts: Mapping[str, float]


def _most_common(values: Sequence[str]) -> str:
    counts = Counter(v for v in values if v)
    if not counts:
        return ""
    top = max(counts.values())
    return sorted(v for v, n in counts.items() if n == top)[0]


def cluster_metadata(tracks: Sequence[TrackTags]) -> ClusterMetadata:
    """The folder's album, album artist and file count (readable files only).

    A folder with no album tag on any file can't be searched the way Picard
    clusters: it is unmatched, with that reason.
    """
    readable = [t for t in tracks if t.read_ok]
    album = _most_common([t.album for t in readable])
    artist = _most_common([t.shown_album_artist for t in readable])
    reason = "" if album else "no album tag"
    return ClusterMetadata(album, artist, len(readable), reason)


def credit_phrase(credit: Sequence[Any]) -> str:
    """A musicbrainzngs artist-credit list as its display string."""
    return "".join(
        (
            c
            if isinstance(c, str)
            else (c.get("name") or c.get("artist", {}).get("name", ""))
        )
        for c in credit
    )


def _release_track_count(release: Mapping[str, Any]) -> int:
    if "medium-track-count" in release:
        return int(release["medium-track-count"])
    total = 0
    for medium in release.get("medium-list", []):
        if "track-count" in medium:
            total += int(medium["track-count"])
        else:
            total += len(medium.get("track-list", []))
    return total


def score_release(cluster: ClusterMetadata, release: Mapping[str, Any]) -> ReleaseScore:
    """Weighted similarity of *release* to *cluster*, with each part kept.

    The parts are what KAMP-76 needs to explain a choice, not just make one.
    """
    parts: dict[str, float] = {}
    if cluster.album:
        parts["album"] = similarity2(cluster.album, release.get("title", ""))
    if cluster.albumartist:
        parts["albumartist"] = similarity2(
            cluster.albumartist, credit_phrase(release.get("artist-credit", []))
        )
    if cluster.totaltracks:
        have, want = cluster.totaltracks, _release_track_count(release)
        parts["totaltracks"] = (
            1.0 if have == want else (FEWER_FILES_SCORE if have < want else 0.0)
        )
    parts["releasetype"] = DEFAULT_RELEASE_TYPE_SCORE
    weight = sum(RELEASE_WEIGHTS[k] for k in parts)
    score = sum(v * RELEASE_WEIGHTS[k] for k, v in parts.items()) / weight
    return ReleaseScore(score, parts)


def pick_release(
    cluster: ClusterMetadata, candidates: Sequence[Mapping[str, Any]]
) -> tuple[Mapping[str, Any] | None, float, str]:
    """``(release, score, reason)``: the best candidate above the threshold.

    Ties go to the earlier candidate (the search's own order). *reason* is
    empty on a match and says why otherwise.
    """
    if cluster.unmatched_reason:
        return None, 0.0, cluster.unmatched_reason
    if not candidates:
        return None, 0.0, "no candidates"
    best, best_score = candidates[0], -1.0
    for c in candidates:
        s = score_release(cluster, c).score
        if s > best_score:
            best, best_score = c, s
    if best_score < CLUSTER_LOOKUP_THRESHOLD:
        return (
            None,
            best_score,
            f"best score {best_score:.2f} below {CLUSTER_LOOKUP_THRESHOLD:.2f}",
        )
    return best, best_score, ""


# ---------------------------------------------------------------- tracks


@dataclass(frozen=True)
class _ReleaseTrack:
    disc: int
    position: int
    number: int
    total: int
    raw: Mapping[str, Any]


def _release_tracks(release: Mapping[str, Any]) -> list[_ReleaseTrack]:
    out: list[_ReleaseTrack] = []
    for medium in release.get("medium-list", []):
        tracks = medium.get("track-list", [])
        disc = int(medium.get("position", 1) or 1)
        for i, t in enumerate(tracks, start=1):
            pos = int(t.get("position", i) or i)
            out.append(_ReleaseTrack(disc, pos, pos, len(tracks), t))
    return out


def _track_title(t: Mapping[str, Any]) -> str:
    return str(t.get("title") or t.get("recording", {}).get("title", ""))


def _track_similarity(
    f: TrackTags, rt: _ReleaseTrack, release: Mapping[str, Any]
) -> float:
    parts: list[tuple[float, float]] = []
    if f.title:
        parts.append(
            (similarity2(f.title, _track_title(rt.raw)), TRACK_WEIGHTS["title"])
        )
    if f.artist:
        credit = rt.raw.get("artist-credit") or release.get("artist-credit", [])
        parts.append(
            (similarity2(f.artist, credit_phrase(credit)), TRACK_WEIGHTS["artist"])
        )
    if f.track_number:
        same_disc = f.disc_number in (None, rt.disc)
        hit = f.track_number == rt.position and same_disc
        parts.append((1.0 if hit else 0.0, TRACK_WEIGHTS["tracknumber"]))
    length = rt.raw.get("track_or_recording_length") or rt.raw.get("length")
    if f.duration and length:
        diff = abs(f.duration * 1000 - int(length))
        parts.append(
            (
                1.0 - min(diff, LENGTH_SCORE_MAX_MS) / LENGTH_SCORE_MAX_MS,
                TRACK_WEIGHTS["length"],
            )
        )
    if not parts:
        return 0.0
    return sum(s * w for s, w in parts) / sum(w for _, w in parts)


def match_files_to_tracks(
    files: Sequence[TrackTags], release: Mapping[str, Any]
) -> dict[str, tuple[int, int, float]]:
    """``{harness_id: (disc, position, similarity)}`` for files that matched.

    Greedy on similarity, each release track used once, ties broken by file
    then track order so the result is deterministic. Pairs below
    :data:`TRACK_MATCH_THRESHOLD` are left unmatched.
    """
    tracks = _release_tracks(release)
    readable = [f for f in files if f.read_ok]
    pairs = sorted(
        (
            (-_track_similarity(f, rt, release), fi, ti)
            for fi, f in enumerate(readable)
            for ti, rt in enumerate(tracks)
        ),
    )
    used_files: set[int] = set()
    used_tracks: set[int] = set()
    result: dict[str, tuple[int, int, float]] = {}
    for neg, fi, ti in pairs:
        if -neg < TRACK_MATCH_THRESHOLD:
            break
        if fi in used_files or ti in used_tracks:
            continue
        used_files.add(fi)
        used_tracks.add(ti)
        f, rt = readable[fi], tracks[ti]
        result[f.harness_id or f.rel_path] = (rt.disc, rt.position, -neg)
    return result


def reference_tags(
    files: Sequence[TrackTags], release: Mapping[str, Any]
) -> list[TrackTags]:
    """The tags Picard's rules would write to each file for *release*.

    One entry per input file, in input order. A file that matched no track
    gets only its identity (``rel_path``/``harness_id``): its reference
    values are unknown-empty, which the classifier reports as
    ``reference_differs``. Track numbers are the position on the medium and
    totals are per medium, as Picard writes them.
    """
    mapping = match_files_to_tracks(files, release)
    by_key = {(t.disc, t.position): t for t in _release_tracks(release)}
    media = release.get("medium-list", [])
    rg = release.get("release-group", {})
    album_artist = credit_phrase(release.get("artist-credit", []))
    out: list[TrackTags] = []
    for f in files:
        key = f.harness_id or f.rel_path
        hit = mapping.get(key)
        if hit is None:
            out.append(TrackTags(rel_path=f.rel_path, harness_id=f.harness_id))
            continue
        rt = by_key[(hit[0], hit[1])]
        credit = rt.raw.get("artist-credit") or release.get("artist-credit", [])
        out.append(
            TrackTags(
                rel_path=f.rel_path,
                harness_id=f.harness_id,
                album=str(release.get("title", "")),
                album_artist=album_artist,
                artist=credit_phrase(credit),
                title=_track_title(rt.raw),
                track_number=rt.position,
                track_total=rt.total,
                disc_number=rt.disc,
                disc_total=len(media),
                date=str(release.get("date", "")),
                original_date=str(rg.get("first-release-date", "")),
                release_mbid=str(release.get("id", "")),
                release_group_mbid=str(rg.get("id", "")),
                recording_mbid=str(rt.raw.get("recording", {}).get("id", "")),
            )
        )
    return out
