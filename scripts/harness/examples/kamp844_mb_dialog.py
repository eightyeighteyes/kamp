"""KAMP-844 harness: the MusicBrainz dialog's bulk choice, filter, More fields and keys.

``scripts/drive_mb_dialog.mjs`` drives the real renderer over CDP against a
real daemon, with MusicBrainz answered by a CDP ``Fetch`` stub in the driver
(no network, no product change; ``kamp_harness_server.py`` is not used
because check 14 needs a real Apply that writes tags). This script runs it on
four trees and checks each failed exactly what it must:

    python -m scripts.harness.examples.kamp844_mb_dialog --tree branch
    python -m scripts.harness.examples.kamp844_mb_dialog --controls

The branch must pass all 15 checks. ``mutant-applyall`` makes ``applyAll``
leave every row as it was: it must fail only the three checks a bulk choice
decides. ``mutant-nostop`` removes the dialog's ``stopPropagation``: it must
fail only the window key-spy check. ``mutant-numbers`` leaves the numbers out
of the batch Apply sends (KAMP-849): it must fail only the Apply check. Each tree gets its OWN synthetic library,
because check 14 writes tags into it (KAMP-844 review, B4). All need 47483
free: next to a running Kamp every tree refuses, exit 3, before anything is
built or started.
"""

from __future__ import annotations

import sys
from pathlib import Path

from .. import (
    REPO_ROOT,
    ControlMismatch,
    Outcome,
    SyntheticLibrary,
    build_library,
)
from ..media import set_mp3_date, set_mp3_numbers
from ..ui_example import UiExample, failure_detail

DRIVER = REPO_ROOT / "scripts" / "drive_mb_dialog.mjs"

ARTIST = "Harness"
ALBUM = "MBAlbum"

STUB = "the MusicBrainz stub served the search and the release; the daemon made no MusicBrainz call"
PRE = "before the release loads, the bulk controls and Apply are disabled, the count says Loading, and L does nothing"
COUNT = "the header counts the 6 applicable differing rows"
INITIAL = "the dialog opens on Mixed: every row on MusicBrainz but the shifted disc"
ALL_LOCAL = (
    "All local sets every applicable row to Local and leaves an agreeing row alone"
)
MIXED = "one row set apart shows Mixed"
TRACKS_MB = (
    "Tracks All MusicBrainz moves the track rows to MB and leaves the album rows alone"
)
FILTER = "diffs-only hides the one agreeing track and says so; off shows it"
SPLIT = 'the release date row says "differs across tracks" with a 2024 x4 / 2023 x1 breakdown'
MORE = "More fields opened by itself with 2 differ; the track 4 disc shift is a loud row with a toggle, above them"
WARNING = "the track-count warning says 5 in library, 4 on MusicBrainz"
KEYS = "L and A set every applicable row; ArrowRight and ArrowLeft switch candidates"
ESCAPE = "Escape closes the dialog and focus returns to the MusicBrainz pill"
APPLY = "Enter on the dialog applies: chosen MB title, date and disc number written, local choices and other numbers unchanged"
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
        "kamp_ui/src/renderer/src/hooks/useDialogKeys.ts",
        "e.stopPropagation() // KAMP-844: no key reaches App while the dialog is open",
        "// mutant: the stop is removed",
    ),
    # Apply's batch has the titles and artists, and no number (KAMP-849).
    "mutant-numbers": (
        "kamp_ui/src/shared/mbApply.ts",
        "} else fields[field] = n",
        "} // mutant: the number is not sent",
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
#: mutant-numbers changes what Apply sends and nothing the dialog shows (14).
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    "mutant-applyall": {ALL_LOCAL, TRACKS_MB, KEYS},
    "mutant-nostop": {NO_LEAK},
    "mutant-numbers": {APPLY},
}


def library_root(scratch: Path, label: str) -> Path:
    """One library per tree: check 14 writes tags, so trees must not share."""
    return scratch / label / "media" / "library"


def build_fixture(scratch: Path, label: str) -> SyntheticLibrary:
    """Harness / MBAlbum, five tracks; track 5 dated 2023, the rest 2024.

    Track 4's file has no disc total: with "1/1", disc 2 would be past it
    and Apply would leave it out (KAMP-849).
    """
    lib = build_library(
        library_root(scratch, label), {ALBUM: 5}, artist=ARTIST, seconds=20
    )
    set_mp3_numbers(lib.tracks[3].path, track="4/5", disc="1")
    set_mp3_date(lib.tracks[4].path, "2023")
    return lib


def check_mutant_reasons(results: dict[str, list[Outcome]]) -> None:
    """Each mutant must fail for its own reason, not another."""
    leak = failure_detail(results, "mutant-nostop", NO_LEAK)
    if not leak.startswith("window=[") or leak.startswith("window=[]"):
        raise ControlMismatch(f"mutant-nostop failed {NO_LEAK!r} another way: {leak}")
    local = failure_detail(results, "mutant-applyall", ALL_LOCAL)
    if '"MB"' not in local:
        raise ControlMismatch(
            f"mutant-applyall failed {ALL_LOCAL!r} another way: {local}"
        )
    applied = failure_detail(results, "mutant-numbers", APPLY)
    if '"written":true,"discWritten":false' not in applied:
        raise ControlMismatch(f"mutant-numbers failed {APPLY!r} another way: {applied}")


EXAMPLE = UiExample(
    name="kamp-844",
    driver=DRIVER,
    check_names=CHECK_NAMES,
    expected_failures=EXPECTED_FAILURES,
    mutants=MUTANTS,
    build_fixture=build_fixture,
    check_reasons=check_mutant_reasons,
)

if __name__ == "__main__":
    sys.exit(EXAMPLE.main())
