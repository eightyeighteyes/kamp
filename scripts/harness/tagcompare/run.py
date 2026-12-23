"""One tag-compare run, start to finish (KAMP-834).

Order: guard; copy and hash the source; build the control albums; read the
original state; stamp the working copies; reference stage through the
cache; the Kamp child; read Kamp's state; diff and classify; check the
controls; re-hash the source; check production identity files; report.

Exit status: 0 the run is complete and every check passed; 1 a check
failed (controls, source changed, offline miss, lost control files, a
refused child...); 2 a usage error; 3 the guard refused.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from kamp_core.album_tags import TrackTags
from kamp_core.tag_compare import ReferenceInfo, diff_album, differing_fields

from ..controls import PRODUCTION_FILES, StateSnapshot
from ..isolation import (
    DEFAULT_PORT,
    PRODUCTION_STATE_DIR,
    REPO_ROOT,
    ScratchLayout,
    port_in_use,
)
from . import control_albums, recheck_stage
from .fixture import (
    DEFAULT_SOURCE,
    FIXTURE_IDENTITY,
    AlbumItem,
    Manifest,
    copy_album,
    find_albums,
    fixture_counts,
    hash_tree,
    manifest_changes,
)
from .guard import EXIT_REFUSED, ProductionPaths, check_run_paths, read_production_paths
from .kamp_side import run_child
from .mbcache import MIN_INTERVAL, MUSICBRAINZ_URL, CacheServer, MusicBrainzCache
from .reader import audio_files, read_tags
from .reference import (
    AlbumReference,
    CatalogueSource,
    MusicBrainzSource,
    musicbrainzngs_at,
    reference_for,
)
from .report import AlbumResult, compare_reports, write_report
from .stamp import write_stamp

DEFAULT_CACHE = Path.home() / ".cache" / "kamp-tagcompare" / "musicbrainz"

#: Production files only the daemon itself writes: any change fails the run,
#: even with the user's Kamp running. library.db and its sidecars change
#: under a running Kamp, so they are reported, not failed (scripts/CLAUDE.md).
_IDENTITY_FILES = {".token", ".main-token", "daemon.pid"}


@dataclass
class RunOptions:
    source: Path = DEFAULT_SOURCE
    scratch: Path | None = None
    cache: Path = DEFAULT_CACHE
    offline: bool = False
    user_agent: str = ""
    upstream: str = MUSICBRAINZ_URL
    min_interval: float = MIN_INTERVAL
    albums: str = ""
    limit: int = 0
    #: Tests inject stand-ins here; the CLI leaves it None (the real paths).
    production: ProductionPaths | None = None
    #: Override what the production settings say (either may be None).
    production_library: Path | None = None
    production_watch: Path | None = None
    code_dir: Path = REPO_ROOT
    compare_with: Path | None = None
    child_timeout: float = 6 * 3600
    #: ``module:function`` for the ``--states original,transform`` mode
    #: (KAMP-835); see transform.py.
    transform: str = ""
    #: KAMP-838: after the import, run Re-check (``code_dir``) over the
    #: imported library and an in-place copy of the drops; see recheck_stage.
    recheck: bool = False
    #: Plan only: Re-check must leave every file byte-identical.
    recheck_preview: bool = False
    #: The tree the import child runs (a pre-836 worktree for --recheck, so
    #: the library is still damaged); None means ``code_dir``.
    import_code_dir: Path | None = None


@dataclass
class _Checks:
    failures: list[str] = field(default_factory=list)

    def check(self, ok: bool, what: str) -> None:
        print(f"  {'PASS' if ok else 'FAIL'}  {what}", flush=True)
        if not ok:
            self.failures.append(what)


def _tree_sha(code_dir: Path) -> str:
    found = subprocess.run(
        ["git", "-C", str(code_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
    )
    return found.stdout.strip() or "unknown"


def _production(opts: RunOptions) -> ProductionPaths:
    if opts.production is not None:
        return opts.production
    if opts.production_library and opts.production_watch:
        # Both given: the production database is not read at all.
        return ProductionPaths(
            PRODUCTION_STATE_DIR, opts.production_library, opts.production_watch
        )
    work = Path(tempfile.gettempdir()) / f"kamp-tagcompare-settings-{os.getpid()}"
    library, watch = read_production_paths(PRODUCTION_STATE_DIR, work)
    return ProductionPaths(
        PRODUCTION_STATE_DIR,
        opts.production_library or library,
        opts.production_watch or watch,
    )


def _index_to_tags(
    rows: list[dict[str, Any]], ids: dict[str, str]
) -> dict[str, TrackTags]:
    """Kamp's index rows as TrackTags, keyed by harness id via file path."""
    out: dict[str, TrackTags] = {}
    for row in rows:
        hid = ids.get(row["file_path"])
        if hid is None:
            continue
        out[hid] = TrackTags(
            rel_path=Path(row["file_path"]).name,
            harness_id=hid,
            album=row["album"],
            album_artist=row["album_artist"],
            artist=row["artist"],
            title=row["title"],
            track_number=row["track_number"] or None,
            disc_number=row["disc_number"] or None,
            date=row["release_date"],
            release_mbid=row["mb_release_id"],
            recording_mbid=row["mb_recording_id"],
        )
    return out


def _repair_counts(repairs: dict[str, str]) -> dict[str, int]:
    """KAMP-836's local repair over the real albums, from the child's records.

    ``not_logged`` counts items with no "Local repair" line: a Kamp tree
    from before KAMP-836, a repair that failed, or an item that never got
    that far (extraction failed, no audio files).
    """
    counts = {"albums_changed": 0, "fields_changed": 0, "exempt": 0, "not_logged": 0}
    for value in repairs.values():
        if value == "exempt":
            counts["exempt"] += 1
        elif not value:
            counts["not_logged"] += 1
        elif int(value):
            counts["albums_changed"] += 1
            counts["fields_changed"] += int(value)
    return counts


def _recheck(
    opts: RunOptions,
    scratch: Path,
    layout: ScratchLayout,
    checks: _Checks,
    results: list[AlbumResult],
    originals: dict[str, list[TrackTags]],
    id_owner: dict[str, str],
    control_by_key: dict[str, control_albums.ControlSpec],
) -> dict[str, Any]:
    """KAMP-838: Re-check both scratch libraries; check and summarise."""
    inplace = scratch / "inplace"
    libraries = [
        {
            "name": "imported",
            "library": str(layout.library),
            "db": str(layout.state / "library.db"),
        },
        {
            "name": "inplace",
            "library": str(inplace),
            "db": str(layout.state / "inplace.db"),
        },
    ]
    hashes = {
        lib["name"]: recheck_stage.tree_hashes(Path(lib["library"]))
        for lib in libraries
    }
    child = recheck_stage.run_recheck_child(
        layout, opts.code_dir, libraries, preview=opts.recheck_preview
    )
    checks.check(child.marker_ok, "Re-check child ran under the harness guard")
    checks.check(
        child.probe_connections == 0, "Re-check: no connection reached the probe"
    )
    checks.check(
        child.exit_code == 0,
        f"Re-check child exited 0 (got {child.exit_code})"
        + (f"\n{child.log[-1500:]}" if child.exit_code else ""),
    )
    befores = {
        "imported": {r.key: r.states["kamp"] for r in results},
        "inplace": originals,
    }
    real_keys = [r.key for r in results if not r.control]
    summary: dict[str, Any] = {"libraries": {}, "controls": []}
    for lib in libraries:
        name = lib["name"]
        data = child.libraries.get(name, {})
        roots = [Path(lib["library"])]
        if name == "imported":
            roots.append(layout.watch)  # quarantined albums stay there
        after = recheck_stage.read_state(roots, id_owner, originals)
        lost = sorted(
            f"{k}: {t.rel_path}"
            for k in befores[name]
            for t in befores[name][k]
            if t.harness_id not in {a.harness_id for a in after.get(k, [])}
        )
        checks.check(
            not data.get("musicbrainzngs_loaded", True),
            f"{name}: Re-check never loaded musicbrainzngs",
        )
        checks.check(not lost, f"{name}: no file lost to Re-check {lost[:5]}")
        if not opts.recheck_preview:  # a preview leaves every change pending
            checks.check(
                data.get("second_pass_changes") == 0,
                f"{name}: a second Re-check proposes nothing"
                f" ({data.get('second_pass_changes')})",
            )
        checks.check(
            bool(data.get("db_stable_after_mtime_bump")),
            f"{name}: tracks and albums unchanged by an mtime bump + rescan",
        )
        checks.check(
            data.get("empty_albums_after") == 0,
            f"{name}: no zero-track album after Re-check"
            f" ({data.get('empty_albums_after')})",
        )
        if opts.recheck_preview:
            checks.check(
                recheck_stage.tree_hashes(Path(lib["library"])) == hashes[name],
                f"{name}: preview left every file byte-identical",
            )
        summary["libraries"][name] = {
            "metrics": recheck_stage.metrics_table(real_keys, befores[name], after),
            "unit_outcomes": recheck_stage.unit_outcomes(data),
            "refusals": recheck_stage.refusals(data),
            "files_written": recheck_stage.files_written(data),
            "second_pass_changes": data.get("second_pass_changes"),
            "db_stable_after_mtime_bump": data.get("db_stable_after_mtime_bump"),
            "albums_before": data.get("albums_before"),
            "albums_after": data.get("albums_after"),
            "empty_albums_after": data.get("empty_albums_after"),
            "files_lost": lost,
        }
        if name != "imported":
            continue
        for result in results:
            if not result.control:
                continue
            spec = control_by_key[result.key]
            expected = (
                recheck_stage.IMPORT_FIELDS
                if opts.recheck_preview
                else recheck_stage.RECHECK_FIELDS
            )[spec.variant]
            states = {**result.states, "kamp": after.get(result.key, [])}
            got = differing_fields(diff_album(result.key, states, result.reference))
            ok = got == set(expected) and len(states["kamp"]) == len(
                originals[result.key]
            )
            summary["controls"].append(f"{spec.variant} {'ok' if ok else 'FAIL'}")
            checks.check(
                ok,
                f"recheck control {spec.variant}: after Re-check {sorted(got)}"
                f" (expected {sorted(expected)})",
            )
    return summary


def run(opts: RunOptions) -> int:
    started = time.monotonic()
    # Named, not created: the guard runs before anything exists.
    default = Path(tempfile.gettempdir()) / time.strftime(
        f"kamp-tagcompare-%Y%m%d-%H%M%S-{os.getpid()}"
    )
    scratch = (opts.scratch or default).resolve()
    print(f"tag compare: source {opts.source}, scratch {scratch}", flush=True)
    try:
        return _run(opts, scratch, started)
    finally:
        # Never deleted: a scratch dir is evidence (scripts/CLAUDE.md).
        print(f"scratch kept at {scratch}", flush=True)


def _run(opts: RunOptions, scratch: Path, started: float) -> int:
    # ---- guard, before anything is created. The production settings copy
    # goes to its own temp dir (guarded against the state dir by
    # copy_state_files), not into the scratch dir: creating the scratch dir
    # first would put it inside a watch folder before the check could say no.
    production = _production(opts)
    run_paths = {"scratch": scratch, "cache": opts.cache}
    problems = check_run_paths(run_paths, production, opts.source)
    if problems:
        for p in problems:
            print(f"REFUSED: {p}", flush=True)
        return EXIT_REFUSED
    if scratch.exists() and any(scratch.iterdir()):
        print(f"REFUSED: scratch {scratch} is not empty; give a new one", flush=True)
        return EXIT_REFUSED
    scratch.mkdir(parents=True, exist_ok=True)
    if not opts.offline and not opts.user_agent.strip():
        print(
            "usage: an online run needs --user-agent '<app>/<version> ( <contact> )';"
            " it is the identity MusicBrainz sees. Or pass --offline.",
            flush=True,
        )
        return 2

    checks = _Checks()
    real_kamp = port_in_use(DEFAULT_PORT)
    prod_files = [production.state_dir / p.name for p in PRODUCTION_FILES]
    snapshot = StateSnapshot.take(prod_files)

    # ---- source: copy twice while hashing
    layout = ScratchLayout(scratch / "run").create()
    original_root = scratch / "original"
    items = find_albums(opts.source, opts.albums, opts.limit)
    counts = fixture_counts(items)
    full_fixture = not opts.albums and not opts.limit
    manifest_before: Manifest = {}
    for item in items:
        manifest_before.update(copy_album(item, original_root, layout.watch))
    print(f"  copied {len(items)} album folder(s), {len(manifest_before)} files")

    # ---- controls, through the same path
    controls = control_albums.build_controls(scratch / "control-src")
    for spec in controls:
        for path in audio_files(scratch / "control-src" / spec.key):
            inner = path.relative_to(scratch / "control-src")
            for root in (original_root, layout.watch):
                (root / inner).parent.mkdir(parents=True, exist_ok=True)
                (root / inner).write_bytes(path.read_bytes())

    keys = [it.key for it in items] + [c.key for c in controls]
    control_by_key = {c.key: c for c in controls}

    # ---- original state (unstamped copy) and stamping (working copy)
    originals: dict[str, list[TrackTags]] = {}
    watch_ids: dict[str, str] = {}
    id_owner: dict[str, str] = {}
    unstampable: list[str] = []
    for key in keys:
        prefix = key.split(" - ", 1)[0]
        tracks = []
        for n, path in enumerate(audio_files(original_root / key), start=1):
            rel = path.relative_to(original_root / key).as_posix()
            hid = f"{prefix}-{n:03d}"
            tracks.append(read_tags(path, rel, hid))
            work = layout.watch / key / rel
            try:
                write_stamp(work, hid)
            except Exception as exc:  # noqa: BLE001 - recorded, run goes on
                unstampable.append(f"{key}/{rel}: {type(exc).__name__}")
            watch_ids[str(work)] = hid
            id_owner[hid] = key
        originals[key] = tracks

    if opts.recheck:
        # Before the import consumes the drops: a library Kamp never moved.
        recheck_stage.copy_inplace(layout.watch, scratch / "inplace")

    # ---- reference + Kamp, behind one cache
    references: dict[str, AlbumReference] = {}
    with (
        MusicBrainzCache(
            opts.cache,
            offline=opts.offline,
            upstream=opts.upstream,
            user_agent=opts.user_agent,
            min_interval=opts.min_interval,
        ) as cache,
        CacheServer(cache) as server,
    ):
        mb_source = MusicBrainzSource()
        control_source = CatalogueSource(control_albums.control_catalogue())
        with musicbrainzngs_at(server.port):
            for key in keys:
                source = control_source if key in control_by_key else mb_source
                references[key] = reference_for(originals[key], source)
                if cache.aborted.is_set():
                    break
        ref_done = time.monotonic()
        child = None
        if not cache.aborted.is_set():
            child = run_child(
                layout,
                opts.import_code_dir or opts.code_dir,
                cache_port=server.port,
                items=sorted(keys),
                abort=cache.aborted,
                timeout=opts.child_timeout,
            )
        stats = cache.stats
        identity = cache.identity()

    if stats.offline_misses:
        checks.check(
            False,
            f"offline cache complete ({len(stats.offline_misses)} miss(es), first"
            f" {stats.offline_misses[0]})",
        )
    if stats.upstream_failures:
        checks.check(False, f"no upstream failures ({stats.upstream_failures})")
    if child is not None:
        checks.check(child.marker_ok, "Kamp child ran under the harness guard")
        checks.check(not child.refused, "Kamp child passed its network self-test")
        checks.check(child.probe_connections == 0, "no connection reached the probe")
        checks.check(
            child.exit_code == 0,
            f"Kamp child exited 0 (got {child.exit_code})"
            + (f"\n{child.log[-1500:]}" if child.exit_code else ""),
        )
        checks.check(
            len(child.outcomes) == len(keys),
            f"Kamp outcomes for every album ({len(child.outcomes)}/{len(keys)})",
        )

    # ---- Kamp's state: library plus quarantine, mapped back by stamp
    kamp: dict[str, dict[str, TrackTags]] = {k: {} for k in keys}
    for root in (layout.library, layout.watch):
        for path in audio_files(root):
            t = read_tags(path, path.relative_to(root).as_posix())
            owner = id_owner.get(t.harness_id)
            if owner is not None:
                kamp[owner][t.harness_id] = t
    scan = _index_to_tags(
        (child.index_watch.get("tracks", []) if child else []), watch_ids
    )
    outcomes = {o["item"]: o["outcome"] for o in (child.outcomes if child else [])}
    repairs = {
        o["item"]: o.get("local_repair", "") for o in (child.outcomes if child else [])
    }

    results: list[AlbumResult] = []
    for key in keys:
        ref = references.get(key) or AlbumReference(
            ReferenceInfo(False, None, "not looked up (run aborted)"), []
        )
        by_id = kamp[key]
        # Kamp's tags, aligned to the original's file names for the report.
        kamp_tracks = [
            replace(by_id[t.harness_id], rel_path=t.rel_path)
            for t in originals[key]
            if t.harness_id in by_id
        ]
        states = {
            "original": originals[key],
            "kamp_scan": [
                scan[t.harness_id] for t in originals[key] if t.harness_id in scan
            ],
            "kamp": kamp_tracks,
            "reference": ref.tracks,
        }
        result = AlbumResult(
            key=key,
            states=states,
            reference=ref.info,
            outcome=outcomes.get(key, "not run"),
            lost=sorted(
                t.rel_path for t in originals[key] if t.harness_id not in by_id
            ),
            control=control_by_key[key].variant if key in control_by_key else "",
        )
        result.rows = diff_album(key, states, ref.info)
        results.append(result)

    # ---- controls
    for result in results:
        if not result.control:
            continue
        spec = control_by_key[result.key]
        if opts.recheck:
            # A pre-836 import repairs nothing (recheck_stage.IMPORT_FIELDS).
            spec = replace(spec, kamp_fields=recheck_stage.IMPORT_FIELDS[spec.variant])
        # The damage must be visible in the original files (the diff can see
        # it), and exactly the expected part of it must survive Kamp (KAMP-836:
        # Kamp repairs some damage locally, and must leave the rest alone).
        original = differing_fields(
            diff_album(result.key, result.states, result.reference, subject="original")
        )
        got = differing_fields(result.rows)
        bad_class = [
            f"{r.field}={r.cls}"
            for r in result.rows
            if r.field in spec.kamp_fields and r.cls != "kamp_differs"
        ]
        # The metric rules assume a split is an album-artist split; a pre-836
        # import also leaves disc-title splits, so --recheck checks fields only.
        problems = (
            []
            if opts.recheck
            else control_albums.metric_problems(spec, result.states["kamp"])
        )
        checks.check(
            original == set(spec.original_fields)
            and got == set(spec.kamp_fields)
            and not bad_class
            and not problems
            and not result.lost
            and result.reference.matched,
            f"control {spec.variant}: original fields {sorted(original)} (expected"
            f" {sorted(spec.original_fields)}), after Kamp {sorted(got)} (expected"
            f" {sorted(spec.kamp_fields)}) {bad_class or ''}"
            f" {problems or ''} lost={len(result.lost)}",
        )

    recheck_summary: dict[str, Any] | None = None
    if opts.recheck:
        recheck_summary = _recheck(
            opts, scratch, layout, checks, results, originals, id_owner, control_by_key
        )

    # ---- source unchanged, production unchanged
    manifest_after = hash_tree(opts.source, items)
    changes = manifest_changes(manifest_before, manifest_after)
    checks.check(not changes, f"read-only source unchanged {changes[:5]}")
    changed = StateSnapshot.take(prod_files).changed(snapshot)
    identity_changed = [p for p in changed if p.name in _IDENTITY_FILES]
    checks.check(
        not identity_changed, f"production identity files unchanged {identity_changed}"
    )
    if changed and real_kamp:
        print(f"  info  production DB files changed while Kamp ran: {changed}")
    elif changed:
        checks.check(not changed, f"production state unchanged {changed}")
    if full_fixture and opts.source == DEFAULT_SOURCE:
        checks.check(
            counts == FIXTURE_IDENTITY,
            f"fixture identity {counts} (expected {FIXTURE_IDENTITY})",
        )
    if unstampable:
        print(f"  info  {len(unstampable)} file(s) could not be stamped")

    run_info = {
        "tree_sha": _tree_sha(opts.code_dir),
        "offline": opts.offline,
        "upstream_host": opts.upstream.split("//", 1)[-1].split("/", 1)[0],
        "cache": {
            "hits": stats.hits,
            "misses": stats.misses,
            "upstream_calls": stats.upstream_calls,
            "upstream_failures": stats.upstream_failures,
            "offline_misses": stats.offline_misses[:50],
            "identity": identity,
        },
        "fixture_counts": counts,
        "kamp_local_repair": _repair_counts(
            {k: v for k, v in repairs.items() if k not in control_by_key}
        ),
        "source_files_hashed": len(manifest_before),
        "source_changes": changes,
        "unstampable": unstampable,
        "seconds": {
            "reference": round(ref_done - started, 1),
            "total": round(time.monotonic() - started, 1),
        },
        "checks_failed": checks.failures,
        "child_log": str(layout.logs / "kamp-child.log"),
    }
    out = scratch / "report"
    control_names = {c.album.lower() for c in controls}
    kamp_index_albums = sum(
        1
        for a in (child.index_library.get("albums", []) if child else [])
        if str(a.get("album", "")).lower() not in control_names
    )
    summary = write_report(out, results, kamp_index_albums, run_info)
    if recheck_summary is not None:
        (out / "recheck.json").write_text(
            json.dumps(recheck_summary, indent=1, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        (out / "recheck.md").write_text(
            recheck_stage.markdown(recheck_summary), encoding="utf-8"
        )
    if opts.recheck:
        checks.check(
            stats.upstream_calls == 0, f"no upstream calls ({stats.upstream_calls})"
        )
    print(
        f"  report: {out} ({summary['albums']} albums,"
        f" reference matched {summary['reference']['matched']},"
        f" unmatched {summary['reference']['unmatched']};"
        f" upstream calls {stats.upstream_calls})",
        flush=True,
    )
    if opts.compare_with is not None:
        diffs = compare_reports(out, opts.compare_with / "report")
        checks.check(not diffs, f"report identical to {opts.compare_with} {diffs}")
    print(
        f"tag compare: {'FAILED ' + str(len(checks.failures)) if checks.failures else 'ok'}"
    )
    return 1 if checks.failures else 0
