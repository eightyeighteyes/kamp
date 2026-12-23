"""Diff and classify tag disagreements between Kamp and a reference (KAMP-834).

The tag-compare harness reads each album in several states (the original
files, what Kamp wrote, and a Picard-rule reference) and asks, field by
field, whether Kamp agrees with the reference. A disagreement is not
automatically Kamp's fault: two taggers can make different, defensible
choices (release date vs original date, "feat." vs "ft."), and the reference
itself may be unmatched or a different edition. :func:`classify_track` gives
every disagreement exactly one of five classes, tried in this order:

1. ``agree``: equal after :func:`~kamp_core.album_tags.normalize_text`.
2. ``both_defensible``: a :data:`DIVERGENCE_RULES` entry explains it; the
   rule id is recorded.
3. ``reference_differs``: the reference can't be trusted for this value
   (unmatched, empty, or its release has a different track count).
4. ``needs_a_look``: both sides carry release MBIDs and they differ, so each
   may be right for its own edition; or Kamp lost the file.
5. ``kamp_differs``: the reference is confident and Kamp disagrees.

Pure functions only; the harness does the I/O.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from typing import Callable, Iterable, Mapping, Sequence

from .album_tags import COMPARED_FIELDS, TrackTags, normalize_text, year_of

#: Classes in the order :func:`classify_track` tries them.
CLASSES: tuple[str, ...] = (
    "agree",
    "both_defensible",
    "reference_differs",
    "needs_a_look",
    "kamp_differs",
)

#: How an album-level class is picked from its tracks: the most severe wins.
_SEVERITY = {
    "agree": 0,
    "both_defensible": 1,
    "reference_differs": 2,
    "needs_a_look": 3,
    "kamp_differs": 4,
}

_TEXT_FIELDS = frozenset({"album", "album_artist", "artist", "title"})
_ID_FIELDS = frozenset({"release_mbid", "release_group_mbid", "recording_mbid"})
_DATE_FIELDS = frozenset({"date", "original_date"})

#: How many distinct values an album row lists before it says "(+n more)".
_SUMMARY_LIMIT = 5


class ControlMismatchError(AssertionError):
    """A positive control reported other fields than the damage it carries."""


@dataclass(frozen=True)
class ReferenceInfo:
    """How far the reference for one album can be trusted.

    *matched* is False when no release cleared the match threshold (or the
    album had nothing to search on); *reason* says why. *track_count_matches*
    is False when the chosen release has a different number of tracks than
    the folder, so per-track values may belong to other tracks.
    """

    matched: bool
    score: float | None
    reason: str
    track_count_matches: bool = True


@dataclass(frozen=True)
class TrackRow:
    album_key: str
    file: str
    field: str
    values: Mapping[str, str]
    cls: str
    rule: str
    reason: str


@dataclass(frozen=True)
class AlbumRow:
    album_key: str
    field: str
    values: Mapping[str, str]
    cls: str
    rule: str
    reason: str
    ref_score: float | None
    tracks: tuple[TrackRow, ...] = ()


# ---------------------------------------------------------------- values


def field_value(track: TrackTags, name: str) -> str:
    """A field as report text: "" for absent, ints as digits."""
    value = getattr(track, name)
    if value is None:
        return ""
    return str(value)


def _compare_form(name: str, value: str) -> str:
    if name in _ID_FIELDS:
        return value.strip().lower()
    if name in _TEXT_FIELDS:
        return normalize_text(value)
    return value.strip()


def values_summary(values: Iterable[str]) -> str:
    """Distinct values, sorted, joined with " | "; bounded for the CSV."""
    distinct = sorted({v if v else "(none)" for v in values})
    shown = distinct[:_SUMMARY_LIMIT]
    text = " | ".join(shown)
    if len(distinct) > _SUMMARY_LIMIT:
        text += f" (+{len(distinct) - _SUMMARY_LIMIT} more)"
    return text


# ---------------------------------------------------------------- rules

Rule = Callable[[str, TrackTags, TrackTags], bool]

_CREDIT_SPLIT = re.compile(
    r"\s*(?:&|\+|,|;|/|\band\b|\bfeat\b\.?|\bft\b\.?|\bfeaturing\b|\bwith\b|\bx\b)\s*",
    re.IGNORECASE,
)
_VARIOUS = frozenset(
    {"various artists", "various", "va", "v.a.", "v/a", "various artist"}
)
_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)


def _both(name: str, kamp: TrackTags, ref: TrackTags) -> tuple[str, str] | None:
    k, r = field_value(kamp, name), field_value(ref, name)
    return (k, r) if k and r else None


def _artist_credit_style(name: str, kamp: TrackTags, ref: TrackTags) -> bool:
    """Same artists, different join phrase: "A & B" / "A and B", feat./ft."""
    pair = _both(name, kamp, ref) if name in ("artist", "album_artist") else None
    if pair is None:
        return False

    def names(credit: str) -> list[str]:
        return sorted(
            normalize_text(p) for p in _CREDIT_SPLIT.split(credit) if p.strip()
        )

    k, r = names(pair[0]), names(pair[1])
    return len(k) > 1 and k == r


def _various_artists(name: str, kamp: TrackTags, ref: TrackTags) -> bool:
    """Two spellings of "Various Artists"."""
    pair = _both(name, kamp, ref) if name in ("artist", "album_artist") else None
    return pair is not None and all(normalize_text(v) in _VARIOUS for v in pair)


def _release_vs_original_date(name: str, kamp: TrackTags, ref: TrackTags) -> bool:
    """Kamp wrote the original (first-release) year where the reference has
    this edition's date. Picard writes the release date to ``date``."""
    if name != "date" or not kamp.date:
        return False
    year = year_of(kamp.date)
    # When the edition came out in its original year the difference is only
    # precision; leave that to the date_precision rule.
    return (
        bool(year) and year == year_of(ref.original_date) and year != year_of(ref.date)
    )


def _date_precision(name: str, kamp: TrackTags, ref: TrackTags) -> bool:
    """The same date at a different precision ("1997" / "1997-03-11").

    Defensible both ways; KAMP-759 decided Kamp never flattens a full date
    to a year, so this is never "fixed" by truncating.
    """
    pair = _both(name, kamp, ref) if name in _DATE_FIELDS else None
    if pair is None:
        return False
    k, r = pair
    return k.startswith(r) or r.startswith(k)


def _punctuation_style(name: str, kamp: TrackTags, ref: TrackTags) -> bool:
    """Equal once punctuation is dropped (curly vs straight quotes, "…")."""
    pair = _both(name, kamp, ref) if name in _TEXT_FIELDS else None
    if pair is None:
        return False

    def bare(v: str) -> str:
        return normalize_text(_PUNCT.sub("", v))

    return bare(pair[0]) == bare(pair[1])


#: Disagreements both taggers can defend, tried in this order. ReplayGain is
#: never compared at all (it is not in COMPARED_FIELDS), and ID3 TXXX naming
#: differences are absorbed by the harness's reader, not here.
DIVERGENCE_RULES: dict[str, Rule] = {
    "artist_credit_style": _artist_credit_style,
    "various_artists": _various_artists,
    "release_vs_original_date": _release_vs_original_date,
    "date_precision": _date_precision,
    "punctuation_style": _punctuation_style,
}


# ---------------------------------------------------------------- classify


def classify_track(
    name: str, kamp: TrackTags, ref: TrackTags, info: ReferenceInfo
) -> tuple[str, str, str]:
    """``(class, rule, reason)`` for one field of one track; see the module doc."""
    k, r = field_value(kamp, name), field_value(ref, name)
    if _compare_form(name, k) == _compare_form(name, r):
        return "agree", "", ""
    for rule_id, rule in DIVERGENCE_RULES.items():
        if rule(name, kamp, ref):
            return "both_defensible", rule_id, ""
    if not info.matched:
        return "reference_differs", "", f"reference unmatched: {info.reason}"
    if k and not r:
        return "reference_differs", "", "reference has no value"
    if not info.track_count_matches:
        return (
            "reference_differs",
            "",
            "reference release has a different track count",
        )
    if (
        kamp.release_mbid
        and ref.release_mbid
        and kamp.release_mbid.lower() != ref.release_mbid.lower()
    ):
        return "needs_a_look", "", "Kamp and reference chose different releases"
    return "kamp_differs", "", ""


def _key(track: TrackTags) -> str:
    return track.harness_id or track.rel_path


def diff_album(
    album_key: str,
    states: Mapping[str, Sequence[TrackTags]],
    info: ReferenceInfo,
    *,
    subject: str = "kamp",
    reference: str = "reference",
    base: str = "original",
) -> list[AlbumRow]:
    """One row per compared field for one album, classifying *subject*.

    Tracks are aligned by harness id. *base* lists the files that exist; a
    file missing from *subject* (lost to an overwrite in the library) is
    ``needs_a_look``. Unreadable tracks (``read_ok=False``) in either side
    are skipped: unknown is not a disagreement.
    """
    by_state = {s: {_key(t): t for t in tracks} for s, tracks in states.items()}
    ids = [_key(t) for t in states.get(base, ())]
    subj, refs = by_state.get(subject, {}), by_state.get(reference, {})
    rows: list[AlbumRow] = []
    for name in COMPARED_FIELDS:
        track_rows: list[TrackRow] = []
        for tid in ids:
            ref = refs.get(tid) or TrackTags(rel_path=tid, harness_id=tid)
            k = subj.get(tid)
            values = {
                s: (field_value(m[tid], name) if tid in m else "?")
                for s, m in by_state.items()
            }
            file = states_file(by_state, tid, base)
            if k is None:
                track_rows.append(
                    TrackRow(
                        album_key,
                        file,
                        name,
                        values,
                        "needs_a_look",
                        "",
                        f"file missing after {subject}",
                    )
                )
                continue
            if not k.read_ok or not ref.read_ok:
                continue
            cls, rule, reason = classify_track(name, k, ref, info)
            if cls != "agree":
                track_rows.append(
                    TrackRow(album_key, file, name, values, cls, rule, reason)
                )
        worst = max(track_rows, key=lambda t: _SEVERITY[t.cls], default=None)
        rows.append(
            AlbumRow(
                album_key=album_key,
                field=name,
                values={
                    s: values_summary(field_value(t, name) for t in tracks if t.read_ok)
                    for s, tracks in states.items()
                },
                cls=worst.cls if worst else "agree",
                rule=worst.rule if worst else "",
                reason=worst.reason if worst else "",
                ref_score=info.score,
                tracks=tuple(track_rows),
            )
        )
    return rows


def states_file(
    by_state: Mapping[str, Mapping[str, TrackTags]], tid: str, base: str
) -> str:
    """The file a track id refers to, as named in the *base* state."""
    track = by_state.get(base, {}).get(tid)
    return track.rel_path if track else tid


def differing_fields(rows: Iterable[AlbumRow]) -> set[str]:
    """Fields whose album row is anything but ``agree``."""
    return {r.field for r in rows if r.cls != "agree"}


def summarize(rows: Iterable[AlbumRow]) -> dict[str, dict[str, int]]:
    """Album rows per field per class; every field and class is present."""
    counts = {f: {c: 0 for c in CLASSES} for f in COMPARED_FIELDS}
    for r in rows:
        counts[r.field][r.cls] += 1
    return counts


def check_control(name: str, observed: set[str], expected: set[str]) -> None:
    """Raise unless a control album reported exactly its *expected* fields.

    Exact set equality: a missing field means the diff can't see that damage,
    an extra one means the harness invents differences.
    """
    if observed != expected:
        raise ControlMismatchError(
            f"control {name!r}: expected differing fields {sorted(expected)},"
            f" got {sorted(observed)}"
        )


# ---------------------------------------------------------------- CSV

_FIELD_ORDER = {f: i for i, f in enumerate(COMPARED_FIELDS)}


def rows_to_csv(rows: Iterable[AlbumRow], states: Sequence[str]) -> str:
    """``albums.csv``: sorted by album then field order, no timestamps."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(
        ["album_key", "field", *states, "class", "rule", "ref_score", "reason"]
    )
    for r in sorted(rows, key=lambda r: (r.album_key, _FIELD_ORDER[r.field])):
        writer.writerow(
            [
                r.album_key,
                r.field,
                *(r.values.get(s, "") for s in states),
                r.cls,
                r.rule,
                "" if r.ref_score is None else f"{r.ref_score:.3f}",
                r.reason,
            ]
        )
    return out.getvalue()


def track_rows_to_csv(rows: Iterable[AlbumRow], states: Sequence[str]) -> str:
    """``tracks.csv``: every non-agreeing track field, sorted."""
    tracks = [t for r in rows for t in r.tracks]
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["album_key", "file", "field", *states, "class", "rule", "reason"])
    for t in sorted(tracks, key=lambda t: (t.album_key, t.file, _FIELD_ORDER[t.field])):
        writer.writerow(
            [
                t.album_key,
                t.file,
                t.field,
                *(t.values.get(s, "") for s in states),
                t.cls,
                t.rule,
                t.reason,
            ]
        )
    return out.getvalue()
