"""KAMP-844 harness: the MusicBrainz dialog's bulk choice, filter, More fields and keys.

``scripts/drive_mb_dialog.mjs`` drives the real renderer over CDP against a
real daemon, with MusicBrainz answered by a CDP ``Fetch`` stub in the driver
(no network, no product change; ``kamp_harness_server.py`` is not used
because check 14 needs a real Apply that writes tags). This script runs it on
three trees and checks each failed exactly what it must:

    python -m scripts.harness.examples.kamp844_mb_dialog --tree branch
    python -m scripts.harness.examples.kamp844_mb_dialog --controls

The branch must pass all 15 checks. ``mutant-applyall`` makes ``applyAll``
leave every row as it was: it must fail only the three checks a bulk choice
decides. ``mutant-nostop`` removes the dialog's ``stopPropagation``: it must
fail only the window key-spy check. Each tree gets its OWN synthetic library,
because check 14 writes tags into it (KAMP-844 review, B4). All need 47483
free: next to a running Kamp every tree refuses, exit 3, before anything is
built or started.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from .. import (
    REPO_ROOT,
    ControlMismatch,
    ElectronRun,
    HarnessIsolationError,
    Outcome,
    SyntheticLibrary,
    build_library,
    check_controls,
    linked_node_modules,
    mutant,
    summarize,
)
from ..electron import find_node
from ..media import set_mp3_date

DRIVER = REPO_ROOT / "scripts" / "drive_mb_dialog.mjs"

ARTIST = "Harness"
ALBUM = "MBAlbum"

STUB = "the MusicBrainz stub served the search and the release; the daemon made no MusicBrainz call"
PRE = "before the release loads, the bulk controls and Apply are disabled, the count says Loading, and L does nothing"
COUNT = "the header counts the 5 applicable differing rows"
INITIAL = "the dialog opens on All MusicBrainz"
ALL_LOCAL = (
    "All local sets every applicable row to Local and leaves an agreeing row alone"
)
MIXED = "one row set apart shows Mixed"
TRACKS_MB = (
    "Tracks All MusicBrainz moves the track rows to MB and leaves the album rows alone"
)
FILTER = "diffs-only hides the 2 agreeing tracks and says so; off shows them"
SPLIT = 'the release date row says "differs across tracks" with a 2024 x4 / 2023 x1 breakdown'
MORE = "More fields opened by itself with 3 differ; the track 4 disc shift is loud, has no toggle and is not in the header count"
WARNING = "the track-count warning says 5 in library, 4 on MusicBrainz"
KEYS = "L and A set every applicable row; ArrowRight and ArrowLeft switch candidates"
ESCAPE = "Escape closes the dialog and focus returns to the MusicBrainz pill"
APPLY = "Enter on the dialog applies: chosen MB title and date written, local choices and disc/track numbers unchanged"
NO_LEAK = (
    "while the dialog is open no key reaches the window (ArrowRight, Space, Q, C, ?, L)"
)

#: Every check the driver records, in order. A tree that reports fewer
#: stopped early, and is a mismatch, never a control that "failed as
#: expected" (KAMP-817 review).
CHECK_NAMES = [
    STUB,
    PRE,
    COUNT,
    INITIAL,
    ALL_LOCAL,
    MIXED,
    TRACKS_MB,
    FILTER,
    SPLIT,
    MORE,
    WARNING,
    KEYS,
    ESCAPE,
    APPLY,
    NO_LEAK,
]

#: label -> (file, old, new). Each ``old`` must occur exactly once at HEAD.
MUTANTS: dict[str, tuple[str, str, str]] = {
    # applyAll returns an unchanged copy: no bulk choice changes a row.
    "mutant-applyall": (
        "kamp_ui/src/shared/mbDialogState.ts",
        "if (r.applicable && r.sel) next[r.sel.group][r.sel.key] = choice",
        "void choice // mutant: applyAll leaves every row as it was",
    ),
    # The dialog's key listener no longer stops keys reaching App.
    "mutant-nostop": (
        "kamp_ui/src/renderer/src/components/MusicBrainzModal.tsx",
        "e.stopPropagation() // KAMP-844: no key reaches App while the dialog is open",
        "// mutant: the stop is removed",
    ),
}

#: Written before the first run, from the final check sequence (review
#: should-fix 8; the derivation is in the PR). Every bulk check starts from a
#: state set by per-row clicks, so a failed bulk check cannot carry into the
#: next. Under mutant-applyall: All local leaves the rows MB (5), the Tracks
#: bulk leaves them Local (7), L leaves them MB (12); L before hydration is
#: ignored either way (2), and Mixed (6) and Apply (14) are set per row.
#: Under mutant-nostop only the window spy (15) can tell: the earlier keys
#: reach App with nothing for it to do (no search, nothing queued, L and A
#: unbound), and ?, Q and C, which open things, are pressed only in 15.
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    "mutant-applyall": {ALL_LOCAL, TRACKS_MB, KEYS},
    "mutant-nostop": {NO_LEAK},
}


def library_root(scratch: Path, label: str) -> Path:
    """One library per tree: check 14 writes tags, so trees must not share."""
    return scratch / label / "media" / "library"


def build_fixture(scratch: Path, label: str) -> SyntheticLibrary:
    """Harness / MBAlbum, five tracks; track 5 dated 2023, the rest 2024."""
    lib = build_library(
        library_root(scratch, label), {ALBUM: 5}, artist=ARTIST, seconds=20
    )
    set_mp3_date(lib.tracks[4].path, "2023")
    return lib


def run_tree(label: str, ui_dir: Path, scratch: Path, build: bool) -> list[Outcome]:
    """One tree: its own library, daemon, Electron profile and results."""
    print(f"[{label}] renderer {ui_dir}", flush=True)
    lib = build_fixture(scratch, label)
    with ElectronRun(
        scratch / label / "run", ui_dir=ui_dir, seed=lib, build=build
    ) as run:
        result = run.drive([find_node(), str(DRIVER)])
    run.report_teardown()
    if not run.teardown_ok:
        bad = [name for name, ok, _ in run.teardown if not ok]
        raise ControlMismatch(f"{label}: teardown left {bad}")
    outcomes = result.complete(CHECK_NAMES)
    print(f"[{label}] {summarize(outcomes)}", flush=True)
    return outcomes


def run_label(label: str, scratch: Path, build: bool) -> list[Outcome]:
    if label == "branch":
        return run_tree(label, REPO_ROOT / "kamp_ui", scratch, build)
    if label in MUTANTS:
        path, old, new = MUTANTS[label]
        with mutant(path, old, new, scratch / "trees" / label) as wt:
            # Unlinked before mutant() removes the worktree (see the helper).
            with linked_node_modules(wt / "kamp_ui"):
                # Always built: the mutant's out/ is its own, in the worktree.
                return run_tree(label, wt / "kamp_ui", scratch, build=True)
    raise SystemExit(f"unknown tree {label!r}")


def check_mutant_reasons(results: dict[str, list[Outcome]]) -> None:
    """Each mutant must fail for its own reason, not another."""
    leak = next(o for o in results["mutant-nostop"] if o.name == NO_LEAK)
    if not leak.detail.startswith("window=[") or leak.detail.startswith("window=[]"):
        raise ControlMismatch(
            f"mutant-nostop failed {NO_LEAK!r} another way: {leak.detail}"
        )
    local = next(o for o in results["mutant-applyall"] if o.name == ALL_LOCAL)
    if '"MB"' not in local.detail:
        raise ControlMismatch(
            f"mutant-applyall failed {ALL_LOCAL!r} another way: {local.detail}"
        )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--tree", choices=sorted(EXPECTED_FAILURES))
    group.add_argument("--controls", action="store_true")
    ap.add_argument("--scratch", type=Path, default=None)
    ap.add_argument(
        "--no-build", action="store_true", help="reuse the branch's kamp_ui/out"
    )
    args = ap.parse_args(argv)

    scratch = (args.scratch or Path(tempfile.mkdtemp(prefix="kamp-844-"))).resolve()
    print(f"scratch: {scratch} (kept)", flush=True)
    labels = list(EXPECTED_FAILURES) if args.controls else [args.tree]
    try:
        results = {
            label: run_label(label, scratch, not args.no_build) for label in labels
        }
    except HarnessIsolationError as exc:
        print(f"REFUSED: {exc}", flush=True)
        return 3
    (scratch / "results.json").write_text(
        json.dumps({k: [o.__dict__ for o in v] for k, v in results.items()}, indent=2),
        encoding="utf-8",
    )
    if not args.controls:
        return 0 if all(o.passed for o in results[args.tree]) else 1
    check_controls(results, EXPECTED_FAILURES, expected_names=CHECK_NAMES)
    check_mutant_reasons(results)
    print("controls: every tree failed exactly what it must")
    return 0


if __name__ == "__main__":
    sys.exit(main())
