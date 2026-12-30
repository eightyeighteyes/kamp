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
from . import beets_side, control_albums, recheck_stage, requests_report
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
from .kamp_side import ChildResult, run_child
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
    #: KAMP-854: the beets venv's interpreter; None runs no beets at all.
    beets_python: Path | None = None
    #: Tests inject a fake here (beets_side.Runner); None is the real child.
    beets_runner: Any = None
    #: A positive-control config mutant (beets_side.MUTANTS).
    beets_mutant: str = ""
    #: Only the control pass (an offline run whose cache has no beets
    #: entries for the real albums yet).
    beets_controls_only: bool = False
    #: The reference and Kamp run offline against the cache; only the beets
    #: real pass may go upstream (a beets-only refill of a filled cache).
    beets_online_only: bool = False
    beets_any_version: bool = False
    beets_timeout: float = 2 * 3600
    #: KAMP-839 ``--states original,evidence``: the controls' own cache
    #: (None: ``<scratch>/control-cache``), whether it is read offline, and
    #: its upstream ("" starts the loopback stand-in; a test passes its own).
    control_cache: Path | None = None
    controls_offline: bool = False
    control_upstream: str = ""
    #: KAMP-856 ``--requests``: an offline miss no longer stops the run;
    #: it truncates that album, which report/requests/ says. The child
    #: counts _mb_call's back-off instead of sleeping it.
    requests: bool = False
    #: ``--requests-baseline <scratch>``: an earlier run whose per-album
    #: requests this one must not exceed (requests_report's tier rule).
    requests_baseline: Path | None = None
    #: KAMP-866 ``--ignore-lookup-query inc``: release-lookup query
    #: parameters the baseline rule leaves out; ignoring ``inc`` also checks
    #: that every lookup carries ``artist-credits`` (includes_problems).
    requests_ignore_query: tuple[str, ...] = ()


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


def _beets_checks(
    checks: _Checks,
    results: list[AlbumResult],
    control_by_key: dict[str, control_albums.ControlSpec],
    real_keys: list[str],
    id_owner: dict[str, str],
    control_beets: beets_side.PassOutcome | None,
    real_beets: beets_side.PassOutcome | None,
    *,
    expect_real: bool,
    inputs_before: dict[str, dict[str, str]],
    dirs_before: dict[str, bool],
) -> dict[str, Any]:
    """KAMP-854: check both beets passes, attach beets' state, check the
    controls against ``BEETS_FIELDS``; return run.json's ``beets`` entry."""
    passes: list[tuple[beets_side.PassOutcome, list[str]]] = []
    if control_beets is not None:
        passes.append((control_beets, sorted(control_by_key)))
    if real_beets is not None:
        passes.append((real_beets, real_keys))
    elif expect_real:
        checks.check(False, "beets real: not run (the run aborted before it)")
    state: dict[str, dict[str, TrackTags]] = {}
    by_key: dict[str, list[dict[str, Any]]] = {}
    failed: list[str] = []
    for outcome, keys in passes:
        for ok, what in beets_side.pass_checks(outcome, keys):
            checks.check(ok, what)
        p = outcome.beets_pass
        lost = beets_side.upstream_failed_keys(
            outcome.result.records, outcome.requests, p.in_dir
        )
        # Listed, never silently dropped; the pass itself stops (and fails
        # its checks) past MAX_PASS_FAILURES.
        checks.check(
            True,
            f"beets {p.name}: {len(lost)} album(s) {beets_side.UPSTREAM_FAILED},"
            f" excluded from the comparison {lost}",
        )
        failed += lost
        # The module-level reader, so a test's stampless mutant reaches it.
        state.update(beets_side.read_state(p, id_owner, reader=read_tags))
        by_key.update(beets_side.records_by_key(outcome.result.records, p.in_dir))
        checks.check(
            recheck_stage.tree_hashes(p.in_dir) == inputs_before.get(p.name),
            f"beets {p.name}: its input copies are byte-identical afterwards",
        )
    covered = [
        r
        for r in results
        if (r.control and control_beets is not None)
        or (not r.control and real_beets is not None)
    ]
    beets_side.attach_beets(covered, state, by_key, failed=failed)
    for r in covered:
        if r.control:
            ok, what = beets_side.control_check(control_by_key[r.key], r)
            checks.check(ok, what)
    checks.check(
        beets_side.real_beets_dirs() == dirs_before,
        f"the real beets config dirs are untouched {beets_side.real_beets_dirs()}",
    )
    return {
        "version": beets_side.BEETS_VERSION,
        "passes": {
            o.beets_pass.name: {
                "exit_code": o.result.exit_code,
                "requests": len(o.requests),
                "probe_records": len(o.result.records),
                "db": o.result.dump,
                "mutant": o.mutant,
                "log": str(o.beets_pass.log_path),
            }
            for o, _ in passes
        },
        "upstream_failed": sorted(failed),
        **beets_side.beets_summary(covered),
    }


def _requests_report(
    opts: RunOptions,
    out: Path,
    child: ChildResult,
    album_requests: dict[str, requests_report.AlbumRequests],
    profiles: dict[str, requests_report.VoteProfile],
    control_by_key: dict[str, control_albums.ControlSpec],
    checks: _Checks,
) -> None:
    """KAMP-856: ``report/requests/``, and the baseline rule if asked.

    Kept out of ``summary.*``: request counts differ between trees by
    design, and the summary must stay byte-identical across them.
    """
    records: dict[str, dict[str, Any]] = {}
    items_path = Path(child.out_dir) / "requests_items.jsonl" if child.out_dir else None
    if items_path is not None and items_path.exists():
        for line in items_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                records[rec["item"]] = rec
    problems: list[str] | None = None
    if opts.requests_baseline is not None:
        base = requests_report.load(opts.requests_baseline / "report")
        problems = requests_report.compare_with_baseline(
            base, album_requests, ignore_query=opts.requests_ignore_query
        )
        if "inc" in opts.requests_ignore_query:
            # Ignoring inc in the sequence must not hide a dropped include.
            problems += requests_report.includes_problems(album_requests)
    summary = requests_report.write(
        out / requests_report.OUT_DIR,
        album_requests,
        profiles,
        records,
        controls=control_by_key,
        problems=problems,
    )
    print(
        f"  requests: {summary['calls']} calls over {summary['albums']} albums"
        f" ({summary['truncated_by_miss']} truncated by a miss,"
        f" {summary['miss_attempts']} miss attempts)",
        flush=True,
    )
    if problems is not None:
        checks.check(
            not problems,
            f"requests within the baseline {opts.requests_baseline}"
            f" ({len(problems)} problem(s)) {problems[:10]}",
        )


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
    if opts.beets_python is not None:
        problems += beets_side.beets_install_problems(opts.beets_python, production)
    if problems:
        for p in problems:
            print(f"REFUSED: {p}", flush=True)
        return EXIT_REFUSED
    if scratch.exists() and any(scratch.iterdir()):
        print(f"REFUSED: scratch {scratch} is not empty; give a new one", flush=True)
        return EXIT_REFUSED
    if (
        opts.beets_python is not None
        and opts.beets_runner is None
        and not opts.beets_python.exists()
    ):
        # The harness never installs beets: that is the user's one network
        # step, from PyPI only (README, "beets comparison").
        print(
            f"usage: no beets interpreter at {opts.beets_python}. Install it"
            " once (PyPI wheels only, outside the repo):\n"
            + beets_side.install_commands(),
            flush=True,
        )
        return 2
    if opts.beets_mutant and opts.beets_mutant not in beets_side.MUTANTS:
        print(f"usage: --beets-config-mutant is one of {beets_side.MUTANTS}")
        return 2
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

    # ---- beets inputs (KAMP-854): stamped copies, before Kamp moves them
    beets_on = opts.beets_python is not None
    beets_runner = opts.beets_runner or beets_side.run_beets
    control_pass: beets_side.BeetsPass | None = None
    real_pass: beets_side.BeetsPass | None = None
    beets_inputs: dict[str, dict[str, str]] = {}
    beets_dirs_before = beets_side.real_beets_dirs()
    if beets_on:
        control_pass = beets_side.BeetsPass(
            "controls", layout.root / "beets" / "controls"
        )
        beets_side.prepare_control_inputs(
            control_pass.create(),
            scratch / "beets-control-src",
            {k: originals[k] for k in control_by_key},
        )
        if not opts.beets_controls_only:
            real_pass = beets_side.BeetsPass("real", layout.root / "beets" / "real")
            beets_side.prepare_real_inputs(
                real_pass.create(), layout.watch, [it.key for it in items]
            )
        beets_inputs = {
            p.name: recheck_stage.tree_hashes(p.in_dir)
            for p in (control_pass, real_pass)
            if p is not None
        }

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
        # Built online (so the User-Agent and interval are validated), then
        # held offline until beets' pass: a miss aborts rather than redoing
        # Kamp's upstream work.
        cache.offline = opts.offline or opts.beets_online_only
        mb_source = MusicBrainzSource()
        control_source = CatalogueSource(control_albums.control_catalogue())
        with musicbrainzngs_at(server.port):
            for key in keys:
                source = control_source if key in control_by_key else mb_source
                references[key] = reference_for(originals[key], source)
                if cache.aborted.is_set() and not opts.requests:
                    break
        ref_done = time.monotonic()
        child = None
        child_items = sorted(keys)
        if opts.requests or not cache.aborted.is_set():
            child = run_child(
                layout,
                opts.import_code_dir or opts.code_dir,
                cache_port=server.port,
                items=child_items,
                abort=None if opts.requests else cache.aborted,
                timeout=opts.child_timeout,
                extra={"requests_mode": True} if opts.requests else None,
            )
        real_beets: beets_side.PassOutcome | None = None
        # beets' failures are its albums' business (excluded, listed); the
        # run-wide check covers the reference and Kamp.
        failures_before_beets = cache.stats.upstream_failures
        if real_pass is not None and not cache.aborted.is_set():
            assert opts.beets_python is not None
            # --beets-online-only: the reference and Kamp ran offline
            # against the cache; only beets' own lookups may go upstream.
            cache.offline = opts.offline
            real_beets = beets_side.run_pass(
                real_pass,
                server,
                beets_runner,
                opts.beets_python,
                mutant=opts.beets_mutant,
                any_version=opts.beets_any_version,
                timeout=opts.beets_timeout,
            )
        stats = cache.stats
        identity = cache.identity()
        album_requests = requests_report.per_album(server.requests, child_items)
        profiles = {
            k: requests_report.vote_profile(a, cache.cached_body)
            for k, a in album_requests.items()
        }

    # The controls carry fake MBIDs: their own stand-in, never the user's
    # cache or upstream.
    control_beets: beets_side.PassOutcome | None = None
    if control_pass is not None:
        assert opts.beets_python is not None
        control_beets = beets_side.run_control_pass(
            control_pass,
            beets_runner,
            opts.beets_python,
            cache_dir=scratch / "beets-control-cache",
            mutant=opts.beets_mutant,
            any_version=opts.beets_any_version,
            timeout=opts.beets_timeout,
        )

    if stats.offline_misses and opts.requests:
        # Not a pass either: report/requests/ marks every album a miss
        # truncated, and its counts are never presented as complete.
        print(
            f"  info  {len(stats.offline_misses)} offline miss(es); albums truncated"
            f" by a miss: {sum(1 for a in album_requests.values() if a.truncated)}"
        )
    elif stats.offline_misses:
        checks.check(
            False,
            f"offline cache complete ({len(stats.offline_misses)} miss(es), first"
            f" {stats.offline_misses[0]})",
        )
    if failures_before_beets:
        checks.check(
            False,
            f"no upstream failures before beets ({failures_before_beets}, first"
            f" {stats.failure_samples[:3]})",
        )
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
    release_scores = {
        o["item"]: o.get("release_score") for o in (child.outcomes if child else [])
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
            release_score=release_scores.get(key),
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

    beets_info: dict[str, Any] = {}
    if beets_on:
        beets_info = _beets_checks(
            checks,
            results,
            control_by_key,
            [it.key for it in items],
            id_owner,
            control_beets,
            real_beets,
            expect_real=real_pass is not None,
            inputs_before=beets_inputs,
            dirs_before=beets_dirs_before,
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
            "upstream_failure_samples": stats.failure_samples,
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
    if beets_on:
        run_info["beets"] = beets_info
    out = scratch / "report"
    control_names = {c.album.lower() for c in controls}
    kamp_index_albums = sum(
        1
        for a in (child.index_library.get("albums", []) if child else [])
        if str(a.get("album", "")).lower() not in control_names
    )
    summary = write_report(
        out, results, kamp_index_albums, run_info, beets=real_beets is not None
    )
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
    if child is not None:
        _requests_report(
            opts, out, child, album_requests, profiles, control_by_key, checks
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
