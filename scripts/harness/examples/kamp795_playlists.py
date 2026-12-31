"""KAMP-795 harness: Playlists as a top-level view, on the Electron driver.

The KAMP-817 worked example. ``scripts/drive_playlists_view.mjs`` drives the
real renderer over CDP through ``scripts/harness/electron.mjs``; this script
runs it on two trees and checks each failed exactly what it must:

    python -m scripts.harness.examples.kamp795_playlists --tree branch
    python -m scripts.harness.examples.kamp795_playlists --tree mutant
    python -m scripts.harness.examples.kamp795_playlists --controls

The branch must pass all 12 checks. The mutant makes ``placeNewPanel``
append every new built-in (``const at = -1``), so an existing user's saved
layout gets Playlists at the end of the strip: it must fail only the legacy
layout check, with Playlists last. Both need 47483 free: next to a running
Kamp every tree refuses, exit 3, before anything is built or started.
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

DRIVER = REPO_ROOT / "scripts" / "drive_playlists_view.mjs"

#: The mutation: every new built-in is appended, as before KAMP-795.
MUTANT_FILE = "kamp_ui/src/shared/panelPlacement.ts"
MUTANT_OLD = "const at = registryOrder.indexOf(id)"
MUTANT_NEW = "const at = -1"

LEGACY = "legacy saved layout: Needs Review and Playlists sit between Library and Now Playing"

#: Every check the driver records, in order. A tree that reports fewer
#: stopped early, and is a mismatch, never a control that "failed as
#: expected" (KAMP-817 review).
CHECK_NAMES = [
    LEGACY,
    "Library has no Albums | Playlists selector",
    "the Playlists tab activates the view",
    "daemon persists active_view=playlists",
    "the harness playlist exists",
    "clicking a playlist card opens it in the Playlists pane",
    "leaving Playlists and coming back by tab keeps the playlist open",
    "clicking the Playlists tab while on it returns to the grid",
    "a reload restores the Playlists view",
    "search shows the playlist",
    "a search result opens the playlist in Playlists and clears search",
    "with no playlists the toolbar still offers New Playlist and New Magic Playlist",
]

#: Written before the first run, from App.tsx and panelPlacement.ts. The
#: legacy layout lacks Needs Review (KAMP-846), Playlists and Wishlist;
#: appended, the main slot is [base, library, now-playing, downloads,
#: crate, review, playlists, wishlist].
#: Downloads is an icon, and Crate and Wishlist are hidden while Bandcamp is
#: disconnected (the harness daemon has no account), so the visible strip
#: ends in Playlists. No other check depends on the order.
EXPECTED_FAILURES: dict[str, set[str]] = {"branch": set(), "mutant": {LEGACY}}


def run_tree(
    label: str, ui_dir: Path, scratch: Path, lib: SyntheticLibrary, build: bool
) -> list[Outcome]:
    """One tree: its own daemon, Electron profile and results."""
    print(f"[{label}] renderer {ui_dir}", flush=True)
    with ElectronRun(scratch / label, ui_dir=ui_dir, seed=lib, build=build) as run:
        result = run.drive([find_node(), str(DRIVER)])
    run.report_teardown()
    if not run.teardown_ok:
        bad = [name for name, ok, _ in run.teardown if not ok]
        raise ControlMismatch(f"{label}: teardown left {bad}")
    outcomes = result.complete(CHECK_NAMES)
    print(f"[{label}] {summarize(outcomes)}", flush=True)
    return outcomes


def run_label(
    label: str, scratch: Path, lib: SyntheticLibrary, build: bool
) -> list[Outcome]:
    if label == "branch":
        return run_tree(label, REPO_ROOT / "kamp_ui", scratch, lib, build)
    if label == "mutant":
        with mutant(MUTANT_FILE, MUTANT_OLD, MUTANT_NEW, scratch / "trees") as wt:
            # Unlinked before mutant() removes the worktree (see the helper).
            with linked_node_modules(wt / "kamp_ui"):
                # Always built: the mutant's out/ is its own, in the worktree.
                return run_tree(label, wt / "kamp_ui", scratch, lib, build=True)
    raise SystemExit(f"unknown tree {label!r}")


def check_mutant_reason(outcomes: list[Outcome]) -> None:
    """The mutant must fail the legacy check because Playlists went last."""
    legacy = next(o for o in outcomes if o.name == LEGACY)
    if legacy.detail.split(" | ")[-1] != "Playlists":
        raise ControlMismatch(f"mutant failed {LEGACY!r} another way: {legacy.detail}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--tree", choices=sorted(EXPECTED_FAILURES))
    group.add_argument("--controls", action="store_true")
    ap.add_argument("--scratch", type=Path, default=None)
    ap.add_argument(
        "--no-build", action="store_true", help="reuse the branch's kamp_ui/out"
    )
    args = ap.parse_args(argv)

    scratch = (args.scratch or Path(tempfile.mkdtemp(prefix="kamp-795-"))).resolve()
    print(f"scratch: {scratch} (kept)", flush=True)
    labels = list(EXPECTED_FAILURES) if args.controls else [args.tree]
    try:
        lib = build_library(
            scratch / "media" / "library", {"AlbumA": 2}, artist="Harness", seconds=20
        )
        results = {
            label: run_label(label, scratch, lib, not args.no_build) for label in labels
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
    check_mutant_reason(results["mutant"])
    print("controls: every tree failed exactly what it must")
    return 0


if __name__ == "__main__":
    sys.exit(main())
