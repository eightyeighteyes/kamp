"""``--transform``: measure a tag transform on the original files (KAMP-835).

``python -m scripts.harness.tagcompare run --states original,transform
--transform module:function`` copies the fixture once (the untouched
``original/`` copy only), reads every album, applies the transform in
memory and reports the KAMP-834 metrics before and after. It never starts
the Kamp child and never opens the MusicBrainz cache, so it needs no
network and an offline run cannot abort on a cache miss. Nothing is written
to any audio file: the "transform" state exists only in memory.

The transform is any callable ``(tracks) -> (tracks, undecidable codes,
patch labels, exemption)`` (``kamp_core.album_normalizer.harness_transform``
is the one KAMP-835 measures). Its effect is measured by diffing tracks, so
the harness does not trust the transform's own account of what it changed.

Before the fixture is measured, five control albums travel the same copy
and read path and must come out exactly as specified; a transform that
returns its input unchanged, or one that patches everything, fails them
(:class:`~scripts.harness.controls.HarnessCannotFail`, exit 1).
"""

from __future__ import annotations

import csv
import importlib
import io
import json
import os
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple, Sequence

from kamp_core.album_tags import TrackTags
from kamp_core.tag_compare import ReferenceInfo

from ..controls import PRODUCTION_FILES, HarnessCannotFail, StateSnapshot
from .fixture import (
    copy_album,
    find_albums,
    fixture_counts,
    hash_tree,
    manifest_changes,
)
from .guard import EXIT_REFUSED, check_run_paths
from .reader import audio_files, read_tags, write_fake_mp3, write_mp3_tags
from .report import AlbumResult, _state_metrics
from .run import _IDENTITY_FILES, RunOptions, _Checks, _production, _tree_sha

#: The ``--states`` value that selects this mode.
TRANSFORM_STATES = ("original", "transform")

#: Fields whose change counts as a patch. Every name is a TrackTags field.
PATCHED_FIELDS: tuple[str, ...] = (
    "album",
    "album_artist",
    "date",
    "track_number",
    "track_total",
    "disc_number",  # KAMP-837: discs from "Disc N" folders
    "disc_total",
    "compilation",
)

#: How many albums the report lists by patch count.
TOP_ALBUMS = 20


class TransformResult(NamedTuple):
    tracks: tuple[TrackTags, ...]
    undecidable: tuple[str, ...]
    patches: tuple[str, ...]
    exempt: str


Transform = Callable[[Sequence[TrackTags]], TransformResult]


def load_transform(spec: str) -> Transform:
    """Resolve ``module:function`` to a callable returning a TransformResult."""
    module, sep, name = spec.partition(":")
    if not sep or not module or not name:
        raise ValueError(f"--transform wants module:function, got {spec!r}")
    fn = getattr(importlib.import_module(module), name)

    def call(tracks: Sequence[TrackTags]) -> TransformResult:
        out, codes, labels, exempt = fn(tracks)
        return TransformResult(tuple(out), tuple(codes), tuple(labels), exempt)

    return call


def identity_transform(tracks: Sequence[TrackTags]) -> TransformResult:
    """A transform that changes nothing: the controls must fail it."""
    return TransformResult(tuple(tracks), (), (), "")


Change = tuple[str, str, Any]


def changes(before: Sequence[TrackTags], after: Sequence[TrackTags]) -> set[Change]:
    """``(rel_path, field, new value)`` for every patched field that differs."""
    old = {t.rel_path: t for t in before}
    out: set[Change] = set()
    for t in after:
        prior = old.get(t.rel_path)
        if prior is None:
            continue
        for name in PATCHED_FIELDS:
            if getattr(t, name) != getattr(prior, name):
                out.add((t.rel_path, name, getattr(t, name)))
    return out


# ---------------------------------------------------------------- controls

_CONTROL_TITLES = ("Control One", "Control Two", "Control Three", "Control Four")
_BAND = "Harness Control Band"
_DATE = "2011-02-03"


@dataclass(frozen=True)
class TransformControl:
    """One control album and exactly what the normaliser must do to it."""

    variant: str
    number: int
    changes: frozenset[Change]
    codes: frozenset[str] = frozenset()
    exempt: str = ""

    @property
    def album(self) -> str:
        return f"Harness Transform {self.variant.replace('-', ' ').title()}"

    @property
    def key(self) -> str:
        # "T" sorts after the numbered real albums and 834's "C" controls.
        return f"T{self.number} - {self.album}"


def _numbered(i: int) -> str:
    return f"{i:02d} - {_CONTROL_TITLES[i - 1]}.mp3"


TRANSFORM_CONTROLS: tuple[TransformControl, ...] = (
    TransformControl("untouched", 1, frozenset()),
    # (a) Numbers stripped, file names numbered: restored exactly. TRCK
    # holds "n/N", so the total goes with the number and comes back as the
    # file count.
    TransformControl(
        "no-numbers",
        2,
        frozenset(
            {(_numbered(i), "track_number", i) for i in range(1, 5)}
            | {(_numbered(i), "track_total", 4) for i in range(1, 5)}
        ),
    ),
    # (b) One track's year changed: one date patch back.
    TransformControl("year", 3, frozenset({(_numbered(2), "date", _DATE)})),
    # (c) One track's album artist changed: one patch back.
    TransformControl("artist", 4, frozenset({(_numbered(1), "album_artist", _BAND)})),
    # (d) Numbers stripped and names unnumbered: no number is guessed (the
    # total is still the file count; nothing else carries one).
    TransformControl(
        "unnumbered",
        5,
        frozenset({(f"{t}.mp3", "track_total", 4) for t in _CONTROL_TITLES}),
        codes=frozenset({"no_track_numbers:track_number"}),
    ),
    # (e) Damaged like (b) and (c), plus one Bandcamp-stamped track: exempt,
    # nothing changes.
    TransformControl("bandcamp", 6, frozenset(), exempt="bandcamp_provenance"),
)


def build_transform_controls(dest: Path) -> list[TransformControl]:
    """Write every transform control album under ``dest/<key>/``."""
    for spec in TRANSFORM_CONTROLS:
        for i, title in enumerate(_CONTROL_TITLES, start=1):
            tags = TrackTags(
                rel_path="",
                album=spec.album,
                album_artist=_BAND,
                artist=_BAND,
                title=title,
                track_number=i,
                track_total=4,
                disc_number=1,
                disc_total=1,
                date=_DATE,
            )
            drop: tuple[str, ...] = ()
            name = _numbered(i)
            if spec.variant in ("no-numbers", "unnumbered"):
                drop = ("track_number",)
            if spec.variant == "unnumbered":
                name = f"{title}.mp3"
            if spec.variant in ("year", "bandcamp") and i == 2:
                tags = replace(tags, date="1987")
            if spec.variant in ("artist", "bandcamp") and i == 1:
                tags = replace(tags, album_artist=f"{_BAND} & Guest")
            if spec.variant == "bandcamp" and i == 3:
                tags = replace(tags, sale_item_id="1000001")
            path = dest / spec.key / name
            write_fake_mp3(path)
            write_mp3_tags(path, tags, drop=drop)
    return list(TRANSFORM_CONTROLS)


def check_transform_controls(
    outcomes: Mapping[str, tuple[Sequence[TrackTags], TransformResult]],
) -> list[str]:
    """Every control's outcome; raises HarnessCannotFail on any mismatch.

    *outcomes* maps a control variant to (original tracks, transform result).
    Exact equality on changes, codes and exemption: a missing change means
    the transform can't repair that damage, an extra one that it invents.
    """
    lines, problems = [], []
    for spec in TRANSFORM_CONTROLS:
        if spec.variant not in outcomes:
            problems.append(f"{spec.variant}: never ran")
            continue
        original, result = outcomes[spec.variant]
        got = changes(original, result.tracks)
        codes = frozenset(result.undecidable)
        ok = got == spec.changes and codes == spec.codes
        ok = ok and result.exempt == spec.exempt
        line = (
            f"control {spec.variant}: {len(got)} change(s), codes {sorted(codes)},"
            f" exempt {result.exempt!r}"
        )
        lines.append(line)
        if not ok:
            problems.append(
                f"{line}; expected {sorted(spec.changes, key=str)},"
                f" codes {sorted(spec.codes)}, exempt {spec.exempt!r};"
                f" got {sorted(got, key=str)}"
            )
    if problems:
        raise HarnessCannotFail("transform controls failed: " + " | ".join(problems))
    return lines


# ---------------------------------------------------------------- the run


@dataclass
class TransformedAlbum:
    key: str
    original: list[TrackTags]
    result: TransformResult
    second_pass: set[Change]

    @property
    def changed(self) -> set[Change]:
        return changes(self.original, self.result.tracks)


def transform_album(
    transform: Transform, key: str, tracks: list[TrackTags]
) -> TransformedAlbum:
    """Transform once, then again on the output (idempotence)."""
    result = transform(tracks)
    again = transform(list(result.tracks))
    return TransformedAlbum(key, tracks, result, changes(result.tracks, again.tracks))


def _read_album(root: Path, key: str) -> list[TrackTags]:
    return [
        read_tags(path, path.relative_to(root / key).as_posix())
        for path in audio_files(root / key)
    ]


def transform_summary(albums: Sequence[TransformedAlbum]) -> dict[str, Any]:
    """Before/after metrics, undecidable codes and patch counts."""
    results = [
        AlbumResult(
            key=a.key,
            states={"original": a.original, "transform": list(a.result.tracks)},
            reference=ReferenceInfo(False, None, "transform mode has no reference"),
            outcome="",
        )
        for a in albums
    ]
    codes: Counter[str] = Counter()
    for a in albums:
        codes.update(set(a.result.undecidable))
    by_field: Counter[str] = Counter(name for a in albums for _, name, _ in a.changed)
    top = sorted(albums, key=lambda a: (-len(a.changed), a.key))[:TOP_ALBUMS]
    return {
        "schema_version": 1,
        "albums": len(albums),
        "states": {s: _state_metrics(results, s) for s in TRANSFORM_STATES},
        "albums_changed": sum(1 for a in albums if a.changed),
        "albums_exempt": dict(
            sorted(Counter(a.result.exempt for a in albums if a.result.exempt).items())
        ),
        "albums_with_undecidable": sum(1 for a in albums if a.result.undecidable),
        "undecidable_albums_by_code": dict(sorted(codes.items())),
        "changes_by_field": dict(sorted(by_field.items())),
        "patches_by_label": dict(
            sorted(Counter(lb for a in albums for lb in a.result.patches).items())
        ),
        "second_pass_changes": sum(len(a.second_pass) for a in albums),
        "most_changed_albums": [
            {"album": a.key, "changes": len(a.changed)} for a in top if a.changed
        ],
    }


_METRICS = (
    "albums_split_by_a_player",
    "extra_player_groups",
    "albums_missing_track_numbers",
    "tracks_missing_track_numbers",
    "albums_with_more_than_one_year",
    "unreadable_tracks",
)


def transform_markdown(summary: Mapping[str, Any]) -> str:
    states = summary["states"]
    lines = [
        "# Tag transform summary",
        "",
        f"Albums: {summary['albums']} (controls excluded);"
        f" changed {summary['albums_changed']};"
        f" with an undecidable {summary['albums_with_undecidable']};"
        f" exempt {sum(summary['albums_exempt'].values())}.",
        f"Second pass changes: {summary['second_pass_changes']}.",
        "",
        "| metric | original | transform |",
        "|---|---|---|",
    ]
    for metric in _METRICS:
        lines.append(
            f"| {metric} | {states['original'][metric]} |"
            f" {states['transform'][metric]} |"
        )
    lines += [
        f"| kamp_key_merges | {len(states['original']['kamp_key_merges'])} |"
        f" {len(states['transform']['kamp_key_merges'])} |",
        "",
        "| undecidable code | albums |",
        "|---|---|",
    ]
    lines += [
        f"| {k} | {v} |" for k, v in summary["undecidable_albums_by_code"].items()
    ]
    lines += ["", "| patch (field/basis) | count |", "|---|---|"]
    lines += [f"| {k} | {v} |" for k, v in summary["patches_by_label"].items()]
    lines += ["", "| most changed album folder | changes |", "|---|---|"]
    lines += [
        f"| {a['album']} | {a['changes']} |" for a in summary["most_changed_albums"]
    ]
    return "\n".join(lines) + "\n"


def albums_csv(albums: Sequence[TransformedAlbum]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["album_key", "changes", "exempt", "undecidable"])
    for a in sorted(albums, key=lambda a: a.key):
        writer.writerow(
            [a.key, len(a.changed), a.result.exempt, " ".join(a.result.undecidable)]
        )
    return out.getvalue()


def changes_csv(albums: Sequence[TransformedAlbum]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["album_key", "file", "field", "original", "transform"])
    for a in sorted(albums, key=lambda a: a.key):
        old = {t.rel_path: t for t in a.original}
        for rel, name, new in sorted(a.changed, key=lambda c: (c[0], c[1])):
            prior = getattr(old[rel], name)
            writer.writerow([a.key, rel, name, _text(prior), _text(new)])
    return out.getvalue()


def _text(value: object) -> str:
    return "" if value is None else str(value)


def run_transform_cli(opts: RunOptions) -> int:
    """Name the scratch dir (never created before the guard) and run."""
    default = Path(tempfile.gettempdir()) / time.strftime(
        f"kamp-tagtransform-%Y%m%d-%H%M%S-{os.getpid()}"
    )
    scratch = (opts.scratch or default).resolve()
    print(f"tag transform: source {opts.source}, scratch {scratch}", flush=True)
    try:
        return run_transform(opts, scratch)
    finally:
        # Never deleted: a scratch dir is evidence (scripts/CLAUDE.md).
        print(f"scratch kept at {scratch}", flush=True)


def run_transform(opts: RunOptions, scratch: Path) -> int:
    """The ``--states original,transform`` run; *scratch* is resolved."""
    started = time.monotonic()
    production = _production(opts)
    problems = check_run_paths({"scratch": scratch}, production, opts.source)
    if problems:
        for p in problems:
            print(f"REFUSED: {p}", flush=True)
        return EXIT_REFUSED
    if scratch.exists() and any(scratch.iterdir()):
        print(f"REFUSED: scratch {scratch} is not empty; give a new one", flush=True)
        return EXIT_REFUSED
    try:
        transform = load_transform(opts.transform)
    except (ValueError, ImportError, AttributeError) as exc:
        print(f"usage: {exc}", flush=True)
        return 2
    scratch.mkdir(parents=True, exist_ok=True)
    checks = _Checks()
    prod_files = [production.state_dir / p.name for p in PRODUCTION_FILES]
    snapshot = StateSnapshot.take(prod_files)

    # ---- controls first, through the same copy and read path
    original_root = scratch / "original"
    controls = build_transform_controls(scratch / "control-src")
    outcomes: dict[str, tuple[Sequence[TrackTags], TransformResult]] = {}
    for spec in controls:
        for path in audio_files(scratch / "control-src" / spec.key):
            inner = path.relative_to(scratch / "control-src")
            (original_root / inner).parent.mkdir(parents=True, exist_ok=True)
            (original_root / inner).write_bytes(path.read_bytes())
        tracks = _read_album(original_root, spec.key)
        outcomes[spec.variant] = (tracks, transform(tracks))
    try:
        for line in check_transform_controls(outcomes):
            print(f"  PASS  {line}", flush=True)
    except HarnessCannotFail as exc:
        checks.check(False, str(exc))

    # ---- the fixture: one untouched copy, hashed while copied
    items = find_albums(opts.source, opts.albums, opts.limit)
    manifest_before = {}
    for item in items:
        manifest_before.update(copy_album(item, original_root, None))
    print(f"  copied {len(items)} album folder(s), {len(manifest_before)} files")
    albums = [
        transform_album(transform, it.key, _read_album(original_root, it.key))
        for it in items
    ]
    second = sum(len(a.second_pass) for a in albums)
    checks.check(second == 0, f"idempotent: second pass made {second} change(s)")

    # ---- source unchanged, production unchanged
    changes_found = manifest_changes(manifest_before, hash_tree(opts.source, items))
    checks.check(not changes_found, f"read-only source unchanged {changes_found[:5]}")
    changed = StateSnapshot.take(prod_files).changed(snapshot)
    identity_changed = [p for p in changed if p.name in _IDENTITY_FILES]
    checks.check(
        not identity_changed, f"production identity files unchanged {identity_changed}"
    )

    out = scratch / "report"
    out.mkdir(parents=True, exist_ok=True)
    summary = transform_summary(albums)
    (out / "transform.json").write_text(
        json.dumps(summary, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out / "transform.md").write_text(transform_markdown(summary), encoding="utf-8")
    (out / "transform_albums.csv").write_text(albums_csv(albums), encoding="utf-8")
    (out / "transform_changes.csv").write_text(changes_csv(albums), encoding="utf-8")
    run_info = {
        "tree_sha": _tree_sha(opts.code_dir),
        "transform": opts.transform,
        "network": "none: no Kamp child, no MusicBrainz cache",
        "fixture_counts": fixture_counts(items),
        "source_files_hashed": len(manifest_before),
        "source_changes": changes_found,
        "production_db_files_changed": [str(p) for p in changed],
        "seconds": round(time.monotonic() - started, 1),
        "checks_failed": checks.failures,
    }
    (out / "run.json").write_text(
        json.dumps(run_info, indent=1, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    print(f"  report: {out} ({summary['albums']} albums)", flush=True)
    print(
        f"tag transform: {'FAILED ' + str(len(checks.failures)) if checks.failures else 'ok'}"
    )
    return 1 if checks.failures else 0
