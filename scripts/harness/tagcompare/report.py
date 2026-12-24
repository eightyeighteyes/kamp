"""Write a tag-compare run's report (KAMP-834).

``<scratch>/report/`` holds ``albums.csv``, ``tracks.csv``, ``summary.json``
and ``summary.md`` (schema version 1: sorted rows, no timestamps, no scratch
paths, album keys without uploader names), so two runs over the same inputs
and cache produce byte-identical files. ``run.json`` holds what legitimately
differs between runs (paths, durations, cache counters) and is left out of
that comparison.
"""

from __future__ import annotations

import csv
import io
import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from kamp_core.album_tags import (
    TrackTags,
    distinct_years,
    folder_merges,
    missing_track_numbers,
    normalize_text,
    player_split_groups,
)
from kamp_core.tag_compare import (
    CLASSES,
    AlbumRow,
    ReferenceInfo,
    rows_to_csv,
    summarize,
    track_rows_to_csv,
)

SCHEMA_VERSION = 1

#: Columns of albums.csv / tracks.csv, in order.
STATES: tuple[str, ...] = ("original", "kamp_scan", "kamp", "reference")

#: The files two runs must agree on byte for byte.
DETERMINISTIC_FILES = ("albums.csv", "tracks.csv", "summary.json", "summary.md")


@dataclass
class AlbumResult:
    """Everything measured for one album folder."""

    key: str
    states: dict[str, list[TrackTags]]
    reference: ReferenceInfo
    outcome: str
    rows: list[AlbumRow] = field(default_factory=list)
    lost: list[str] = field(default_factory=list)
    control: str = ""
    #: KAMP-854, only when beets ran: its diff rows against the reference,
    #: files it lost, its outcome and the probe's per-album detail.
    beets_rows: list[AlbumRow] = field(default_factory=list)
    beets_lost: list[str] = field(default_factory=list)
    beets_outcome: str = ""
    beets_detail: dict[str, Any] = field(default_factory=dict)
    #: KAMP-76: Kamp's scored choice (child.``_release_score``), or None
    #: when nothing was scored (tier 2, a skip, or an older Kamp tree).
    release_score: dict[str, Any] | None = None


#: Lower bounds of the margin histogram's buckets (KAMP-76). The first
#: holds exact ties broken by format, country or date alone.
_MARGIN_BUCKETS = (0.0, 0.02, 0.05, 0.1, 0.2)


def _score_bucket(score: float) -> str:
    low = min(int(score * 10), 9) / 10
    return f"{low:.1f}-{low + 0.1:.1f}"


def _margin_bucket(margin: float) -> str:
    lows = [b for b in _MARGIN_BUCKETS if margin >= b] or [0.0]
    low = lows[-1]
    i = _MARGIN_BUCKETS.index(low)
    high = _MARGIN_BUCKETS[i + 1] if i + 1 < len(_MARGIN_BUCKETS) else 1.0
    return f"{low:.2f}-{high:.2f}"


def release_score_section(albums: Sequence[AlbumResult]) -> dict[str, Any] | None:
    """KAMP-76's score distribution over the real albums Kamp scored.

    None when no album has a score, so the summary of a run on a tree from
    before KAMP-76 stays byte-identical to what it was.
    """
    scored = [a for a in albums if not a.control and a.release_score is not None]
    if not scored:
        return None
    scores = [a.release_score for a in scored if a.release_score is not None]
    margins = [s["margin"] for s in scores if s["margin"] is not None]
    return {
        "albums_scored": len(scores),
        "close_runner_up": sum(1 for s in scores if s["close_runner_up"]),
        "single_candidate": sum(1 for s in scores if s["margin"] is None),
        "score_histogram": dict(
            sorted(Counter(_score_bucket(s["score"]) for s in scores).items())
        ),
        "margin_histogram": dict(
            sorted(Counter(_margin_bucket(m) for m in margins).items())
        ),
        "albums": [
            {"album": a.key, **(a.release_score or {})}
            for a in sorted(scored, key=lambda a: a.key)
        ],
    }


#: Columns of the beets CSVs: the Kamp columns plus beets.
BEETS_STATES: tuple[str, ...] = (*STATES, "beets")

#: beets outcomes kept out of the comparison (listed under ``excluded``).
BEETS_UPSTREAM_FAILED = "upstream failed"
BEETS_EXCLUDED = ("not imported", BEETS_UPSTREAM_FAILED)

#: The beets report files (written only when beets ran).
BEETS_FILES = ("beets_albums.csv", "beets_tracks.csv", "kamp_vs_beets.csv")


def _state_metrics(albums: Sequence[AlbumResult], state: str) -> dict[str, Any]:
    per = {a.key: a.states.get(state, []) for a in albums}
    split = {k: player_split_groups(t) for k, t in per.items()}
    missing = {k: missing_track_numbers(t) for k, t in per.items()}
    years = {k: len(distinct_years(t)) for k, t in per.items()}
    merges = folder_merges(per)
    return {
        "albums": len(per),
        "albums_split_by_a_player": sum(1 for v in split.values() if v),
        "extra_player_groups": sum(split.values()),
        "albums_missing_track_numbers": sum(1 for v in missing.values() if v),
        "tracks_missing_track_numbers": sum(missing.values()),
        "albums_with_more_than_one_year": sum(1 for v in years.values() if v > 1),
        "kamp_key_merges": [
            {"key": f"{k[0]} / {k[1]}", "folders": v} for k, v in merges.items()
        ],
        "unreadable_tracks": sum(1 for t in per.values() for x in t if not x.read_ok),
    }


def build_summary(
    albums: Sequence[AlbumResult], kamp_index_albums: int
) -> dict[str, Any]:
    """The run's metrics; controls are listed but excluded from the counts."""
    real = [a for a in albums if not a.control]
    derivable = sum(
        1
        for a in real
        if missing_track_numbers(a.states.get("original", []))
        and a.reference.matched
        and not missing_track_numbers(a.states.get("reference", []))
    )
    unmatched = sorted(
        (a.key, a.reference.reason) for a in real if not a.reference.matched
    )
    scores = release_score_section(albums)
    return {
        **({"release_scores": scores} if scores is not None else {}),
        "schema_version": SCHEMA_VERSION,
        "albums": len(real),
        "states": {
            s: _state_metrics(real, s) for s in ("original", "kamp", "reference")
        },
        "kamp_index": {
            "albums_after_import": kamp_index_albums,
            "album_folders": len(real),
        },
        "missing_numbers_reference_can_derive": derivable,
        "field_classes": summarize(r for a in real for r in a.rows),
        "kamp_outcomes": dict(sorted(Counter(a.outcome for a in real).items())),
        "reference": {
            "matched": sum(1 for a in real if a.reference.matched),
            "unmatched": len(unmatched),
            "unmatched_albums": [{"album": k, "reason": r} for k, r in unmatched],
        },
        "files_lost_after_kamp": sorted(f"{a.key}: {x}" for a in real for x in a.lost),
        "controls": sorted(a.key for a in albums if a.control),
    }


def kamp_vs_beets_csv(albums: Sequence[AlbumResult]) -> str:
    """One row per real album and field: Kamp's and beets' values and class.

    ``same`` compares the album-level value summaries after Kamp's own
    normalisation, so "agree" means the two taggers wrote the same thing,
    whatever the reference says.
    """
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(
        ["album_key", "field", "kamp", "beets", "reference", "kamp_class"]
        + ["beets_class", "same", "beets_outcome"]
    )
    for a in sorted((a for a in albums if not a.control), key=lambda a: a.key):
        beets = {r.field: r for r in a.beets_rows}
        for row in a.rows:
            b = beets.get(row.field)
            kamp_v = row.values.get("kamp", "")
            beets_v = b.values.get("beets", "") if b else ""
            writer.writerow(
                [
                    a.key,
                    row.field,
                    kamp_v,
                    beets_v,
                    row.values.get("reference", ""),
                    row.cls,
                    b.cls if b else "",
                    (
                        "yes"
                        if normalize_text(kamp_v) == normalize_text(beets_v)
                        else "no"
                    ),
                    a.beets_outcome,
                ]
            )
    return out.getvalue()


def beets_section(albums: Sequence[AlbumResult]) -> dict[str, Any]:
    """summary.json's ``beets`` key: metrics, classes, outcomes, per album.

    The counts cover only the albums beets decided on its own. An album it
    never reached (``not imported``) still has its original files, and one
    whose lookups failed upstream was decided on part of its candidates:
    both are listed under ``excluded``, never silently dropped, and are left
    out of Kamp's side of each comparison too.
    """
    real = [a for a in albums if not a.control]
    excluded: dict[str, list[str]] = {}
    for a in real:
        if a.beets_outcome in BEETS_EXCLUDED:
            excluded.setdefault(a.beets_outcome, []).append(a.key)
    compared = [a for a in real if a.beets_outcome not in BEETS_EXCLUDED]
    same: dict[str, dict[str, int]] = {}
    for a in compared:
        beets = {r.field: r for r in a.beets_rows}
        for row in a.rows:
            b = beets.get(row.field)
            agree = b is not None and normalize_text(
                row.values.get("kamp", "")
            ) == normalize_text(b.values.get("beets", ""))
            counts = same.setdefault(row.field, {"same": 0, "differ": 0})
            counts["same" if agree else "differ"] += 1
    return {
        "compared": len(compared),
        "excluded": {k: sorted(v) for k, v in sorted(excluded.items())},
        "state": _state_metrics(compared, "beets"),
        "kamp_state": _state_metrics(compared, "kamp"),
        "field_classes": summarize(r for a in compared for r in a.beets_rows),
        "outcomes": dict(sorted(Counter(a.beets_outcome for a in real).items())),
        "kamp_vs_beets": dict(sorted(same.items())),
        "files_lost_after_beets": sorted(
            f"{a.key}: {x}" for a in real for x in a.beets_lost
        ),
        "albums": [
            {"album": a.key, "outcome": a.beets_outcome, **_rounded(a.beets_detail)}
            for a in sorted(real, key=lambda a: a.key)
        ],
        "controls": sorted(f"{a.key}: {a.beets_outcome}" for a in albums if a.control),
    }


def _rounded(detail: Mapping[str, Any]) -> dict[str, Any]:
    """Distances to 4 places, so float noise can't break byte identity."""

    def r(v: Any) -> Any:
        return round(v, 4) if isinstance(v, float) else v

    out = {k: r(v) for k, v in detail.items() if k != "candidates"}
    out["candidates"] = [
        {k: r(v) for k, v in c.items()} for c in detail.get("candidates", [])
    ]
    return out


def _beets_markdown(section: Mapping[str, Any]) -> list[str]:
    kamp = section["kamp_state"]
    lines = [
        "",
        "## beets (KAMP-854)",
        "",
        f"Compared on {section['compared']} album(s) beets decided on its own;"
        " the same albums on both sides.",
    ]
    for outcome, keys in section["excluded"].items():
        lines.append(f"Excluded, {outcome} {len(keys)}: {', '.join(keys)}")
    lines += [
        "",
        "| metric | kamp | beets |",
        "|---|---|---|",
    ]
    for metric in (
        "albums_split_by_a_player",
        "extra_player_groups",
        "albums_missing_track_numbers",
        "tracks_missing_track_numbers",
        "albums_with_more_than_one_year",
        "unreadable_tracks",
    ):
        lines.append(f"| {metric} | {kamp[metric]} | {section['state'][metric]} |")
    lines += [
        "",
        "beets outcomes: "
        + ", ".join(f"{k} {v}" for k, v in section["outcomes"].items()),
        f"Files lost after beets: {len(section['files_lost_after_beets'])}.",
        "",
        "| field | kamp = beets | differ | "
        + " | ".join(f"beets {c}" for c in CLASSES)
        + " |",
        "|---|---|---|" + "---|" * len(CLASSES),
    ]
    for name, counts in section["field_classes"].items():
        kv = section["kamp_vs_beets"].get(name, {"same": 0, "differ": 0})
        lines.append(
            f"| {name} | {kv['same']} | {kv['differ']} | "
            + " | ".join(str(counts[c]) for c in CLASSES)
            + " |"
        )
    return lines


def summary_markdown(summary: Mapping[str, Any]) -> str:
    lines = [
        "# Tag compare summary",
        "",
        f"Albums: {summary['albums']} (controls excluded).",
        "",
        "| metric | original | kamp | reference |",
        "|---|---|---|---|",
    ]
    states = summary["states"]
    for metric in (
        "albums_split_by_a_player",
        "extra_player_groups",
        "albums_missing_track_numbers",
        "tracks_missing_track_numbers",
        "albums_with_more_than_one_year",
        "unreadable_tracks",
    ):
        lines.append(
            f"| {metric} | "
            + " | ".join(
                str(states[s][metric]) for s in ("original", "kamp", "reference")
            )
            + " |"
        )
    merges = len(states["kamp"]["kamp_key_merges"])
    lines += [
        "",
        f"Kamp index: {summary['kamp_index']['albums_after_import']} albums from"
        f" {summary['kamp_index']['album_folders']} folders; {merges} Kamp keys"
        " shared by more than one folder.",
        f"Missing track numbers the reference can derive: "
        f"{summary['missing_numbers_reference_can_derive']}.",
        f"Reference: {summary['reference']['matched']} matched,"
        f" {summary['reference']['unmatched']} unmatched.",
        f"Files lost after Kamp: {len(summary['files_lost_after_kamp'])}.",
        "",
        "Kamp outcomes: "
        + ", ".join(f"{k} {v}" for k, v in summary["kamp_outcomes"].items()),
        "",
        "| field | " + " | ".join(CLASSES) + " |",
        "|---|" + "---|" * len(CLASSES),
    ]
    for name, counts in summary["field_classes"].items():
        lines.append(
            f"| {name} | " + " | ".join(str(counts[c]) for c in CLASSES) + " |"
        )
    if "release_scores" in summary:
        lines += _release_scores_markdown(summary["release_scores"])
    if "beets" in summary:
        lines += _beets_markdown(summary["beets"])
    return "\n".join(lines) + "\n"


def _release_scores_markdown(section: Mapping[str, Any]) -> list[str]:
    lines = [
        "",
        f"Release scores (KAMP-76): {section['albums_scored']} albums scored,"
        f" {section['close_runner_up']} with a close runner-up,"
        f" {section['single_candidate']} with a single candidate.",
        "",
        "| score | albums |",
        "|---|---|",
    ]
    lines += [f"| {k} | {v} |" for k, v in section["score_histogram"].items()]
    lines += ["", "| margin to runner-up | albums |", "|---|---|"]
    lines += [f"| {k} | {v} |" for k, v in section["margin_histogram"].items()]
    return lines


def write_report(
    out: Path,
    albums: Sequence[AlbumResult],
    kamp_index_albums: int,
    run_info: Mapping[str, Any],
    *,
    beets: bool = False,
) -> dict[str, Any]:
    """Write every report file into *out*; return the summary.

    *beets* (KAMP-854) adds ``beets_albums.csv``, ``beets_tracks.csv``,
    ``kamp_vs_beets.csv`` and a ``beets`` section in the summary. Without
    it every file is exactly what it was before beets existed.
    """
    out.mkdir(parents=True, exist_ok=True)
    real_rows = [r for a in albums if not a.control for r in a.rows]
    (out / "albums.csv").write_text(rows_to_csv(real_rows, STATES), encoding="utf-8")
    (out / "tracks.csv").write_text(
        track_rows_to_csv(real_rows, STATES), encoding="utf-8"
    )
    control_rows = [r for a in albums if a.control for r in a.rows]
    (out / "controls.csv").write_text(
        rows_to_csv(control_rows, STATES), encoding="utf-8"
    )
    summary = build_summary(albums, kamp_index_albums)
    if beets:
        beets_rows = [r for a in albums if not a.control for r in a.beets_rows]
        (out / "beets_albums.csv").write_text(
            rows_to_csv(beets_rows, BEETS_STATES), encoding="utf-8"
        )
        (out / "beets_tracks.csv").write_text(
            track_rows_to_csv(beets_rows, BEETS_STATES), encoding="utf-8"
        )
        (out / "kamp_vs_beets.csv").write_text(
            kamp_vs_beets_csv(albums), encoding="utf-8"
        )
        summary["beets"] = beets_section(albums)
    (out / "summary.json").write_text(
        json.dumps(summary, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out / "summary.md").write_text(summary_markdown(summary), encoding="utf-8")
    (out / "run.json").write_text(
        json.dumps(run_info, indent=1, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    return summary


def compare_reports(a: Path, b: Path) -> list[str]:
    """Deterministic files that differ between two report dirs."""
    diffs = []
    for name in DETERMINISTIC_FILES:
        pa, pb = a / name, b / name
        if not pa.exists() or not pb.exists() or pa.read_bytes() != pb.read_bytes():
            diffs.append(name)
    return diffs
