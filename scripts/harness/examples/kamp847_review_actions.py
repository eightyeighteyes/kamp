"""KAMP-847 harness: acting on Needs Review, with real writes to synthetic files.

``scripts/drive_review_actions.mjs`` accepts, edits, skips, dismisses and undoes
over CDP, and reads the tags back from disk. The files are built per tree in the
scratch dir. MusicBrainz is never asked: every release is stored with its
review.

    python -m scripts.harness.examples.kamp847_review_actions --tree branch
    python -m scripts.harness.examples.kamp847_review_actions --controls

``branch`` passes everything; each mutant is one mistake a review of the plan
named, and must fail only its own checks. All need 47483 free: next to a
running Kamp every tree refuses, exit 3, before anything is built or started.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from .. import (
    REPO_ROOT,
    ControlMismatch,
    ElectronRun,
    Outcome,
    SyntheticLibrary,
    build_library,
    reviews,
)
from ..reviews import ARTIST, review_spec, seed_reviews, tag_with_release
from ..ui_example import UiExample, failure_detail

DRIVER = REPO_ROOT / "scripts" / "drive_review_actions.mjs"

#: In list order. Each check acts on albums of its own, so one that fails can't
#: change what the next one sees. The held-Enter albums are last: without the
#: guard a held Enter files everything below them.
HELD = [
    "Enter A",
    "Enter B",
    "Choices",
    "Skipper",
    "Dismissed",
    "Editor",
    "Locked",
    "Stale",
    "Limited",
    "Bat 1",
    "Bat 2",
    "Bat 3",
    "Keys",
    "Hold 1",
    "Hold 2",
    "Hold 3",
    "Hold 4",
    "Hold 5",
]
#: Already carries its release's IDs, so accepting it writes nothing.
SAME = "Same"
ALBUMS = {album: 2 for album in HELD} | {"Enter A": 3, "Locked": 3, SAME: 3}

ENTER = "Enter sends one accept, the next album has the focus while it is out, and the tags land on disk"
UNDO = "Undo in the toast puts the old tags back on disk and the album back on the list, focused"
NO_WRITE = "undoing an accept that wrote nothing reopens the album and leaves every file byte alone"
NEXT_RELEASE = "C shows the other release's differences and writes nothing"
ON_BUTTON = "Enter on another focused button presses that button and accepts nothing"
SKIP = "S moves the album to the end with no request, and Ctrl+Z brings it back"
DISMISS = "D dismisses the album and Ctrl+Z lists it again, focused"
RESTORE = "a dismissed album comes back with R from the Dismissed filter"
EDIT = "E opens that album's page in edit mode"
PARTIAL = (
    "a locked file keeps the album open and is named, and Retry writes only that file"
)
STALE = "tags changed behind the screen: the real 409 writes nothing and shows the new differences"
LIMITED = "a refused lookup turns Accept off with a countdown, and on again after it"
CANCEL = (
    "Enter on a range asks with the count, and Escape files nothing and keeps the range"
)
HELD_RANGE = "a held Enter opens the question and does not answer it"
DIALOG_KEYS = "no key reaches the window while the question is open"
BATCH = (
    "a yes reads each album again and files all three, with the release the user chose"
)
BATCH_UNDO = "one Ctrl+Z takes the whole batch back, tags and list"
KEYS_PASS = "the action keys still reach the window"
HELD_LIST = "a held Enter in the list files one album"
HELD_BUTTON = "a held Enter on the Accept button files one album"
NO_MB = "MusicBrainz was never asked"

#: Every check the driver records, in order.
CHECK_NAMES = [
    ENTER,
    UNDO,
    NO_WRITE,
    NEXT_RELEASE,
    ON_BUTTON,
    SKIP,
    DISMISS,
    RESTORE,
    EDIT,
    PARTIAL,
    STALE,
    LIMITED,
    CANCEL,
    HELD_RANGE,
    DIALOG_KEYS,
    BATCH,
    BATCH_UNDO,
    KEYS_PASS,
    HELD_LIST,
    HELD_BUTTON,
    NO_MB,
]

ACTIONS = "kamp_ui/src/shared/reviewActions.ts"
SESSION = "kamp_ui/src/shared/reviewSession.ts"

#: label -> (file, old, new). Each ``old`` must occur exactly once at HEAD.
MUTANTS: dict[str, tuple[str, str, str]] = {
    "mutant-partial-is-done": (
        ACTIONS,
        "if (body.status === 'resolved') return { kind: 'filed', wrote }",
        "if (body.status) return { kind: 'filed', wrote } // mutant",
    ),
    "mutant-409-is-done": (
        ACTIONS,
        "if (status === 409 && item) return { kind: 'changed', message, item }",
        "if (status === 409 && item) return { kind: 'filed', wrote: false } // mutant",
    ),
    # The API's own undo: tags back, review resolved, so nothing is listed.
    "mutant-undo-not-listed": (
        SESSION,
        "call === 'undo' ? { return_to_list: true } : undefined",
        "undefined // mutant",
    ),
    "mutant-no-write-undo": (
        SESSION,
        "out.wrote ? 'undo' : 'reopen'",
        "'undo' /* mutant */",
    ),
    "mutant-held-enter": (
        ACTIONS,
        "if (key === 'enter' && e.repeat) return 'block'",
        "if (key === 'enter' && e.repeat) return at.onControl ? null : 'accept'",
    ),
    "mutant-dialog-leak": (
        "kamp_ui/src/renderer/src/hooks/useDialogKeys.ts",
        "e.stopPropagation() // KAMP-844: no key reaches App while the dialog is open",
        "// mutant: the stop is removed",
    ),
    # A batch files the default release over the one the user chose.
    "mutant-batch-ignores-pick": (
        SESSION,
        "if (picked !== null && picked !== item.selected_mbid) {",
        "if (Number(picked) === -1) { // mutant",
    ),
}

#: Written before the first run. Checks act on albums of their own, so a
#: mutant fails only where its mistake is used. Both held-Enter checks lose
#: their guard together: the first runs through the list, which takes the
#: second one's albums too.
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    "mutant-partial-is-done": {PARTIAL},
    "mutant-409-is-done": {STALE},
    "mutant-undo-not-listed": {UNDO, BATCH_UNDO},
    "mutant-no-write-undo": {NO_WRITE},
    "mutant-held-enter": {HELD_LIST, HELD_BUTTON},
    "mutant-dialog-leak": {DIALOG_KEYS},
    "mutant-batch-ignores-pick": {BATCH},
}


# ---------------------------------------------------------------- the reviews


def _release(n: int, album: str, **differs: Any) -> Any:
    return reviews.release(n, album, ALBUMS[album], **differs)


SAME_RELEASE = _release(99, SAME)


def review_specs() -> list[dict[str, Any]]:
    """One held review per album, least confident first, then ``Same``."""
    specs = []
    for i, album in enumerate(HELD):
        differs: dict[str, Any] = {}
        if album == "Enter A":
            differs = {
                "title": "Enter A Remastered",
                "date": "2011",
                "renamed": {2: "Renamed Two"},
            }
        ranked = [(_release(10 + i, album, **differs), 0.40 + i / 100)]
        if album in ("Choices", "Bat 2"):
            ranked.append((_release(60 + i, album, label="Second Label"), 0.3))
        specs.append(review_spec(album, "hold", ["low_confidence_match"], *ranked))
    # Kamp redated track 2 at import. Undoing the accept must not undo that.
    redated = {"track": 2, "field": "release_date", "previous": "2023", "new": "2024"}
    specs.append(
        review_spec(
            SAME,
            "fix_and_flag",
            ["year_conflict"],
            (SAME_RELEASE, 0.97),
            changes=[redated],
        )
    )
    return specs


def build_fixture(scratch: Path, label: str) -> SyntheticLibrary:
    lib = build_library(
        scratch / label / "media" / "library", ALBUMS, artist=ARTIST, seconds=20
    )
    tag_with_release(lib, SAME, SAME_RELEASE)
    return lib


def prepare(run: ElectronRun, label: str) -> None:
    seed_reviews(run, ALBUMS, review_specs())


# ---------------------------------------------------------------- the trees


#: What each mutant's failure must say, so it failed for its own reason.
REASONS = {
    ("mutant-partial-is-done", PARTIAL): '"failed":false',
    ("mutant-409-is-done", STALE): '"told":false',
    ("mutant-undo-not-listed", UNDO): '"tagsBack":true,"listed":false',
    ("mutant-undo-not-listed", BATCH_UNDO): '"tagsBack":true,"listed":false',
    ("mutant-no-write-undo", NO_WRITE): '"calls":["accept","undo"]',
    ("mutant-held-enter", HELD_LIST): '"tooMany":true',
    ("mutant-dialog-leak", DIALOG_KEYS): '"delivered":true,"quiet":false',
    ("mutant-batch-ignores-pick", BATCH): '"filed":true,"chosen":false',
}


def check_reasons(results: dict[str, list[Outcome]]) -> None:
    for (label, name), want in REASONS.items():
        detail = failure_detail(results, label, name)
        if want not in detail:
            raise ControlMismatch(f"{label} failed {name!r} another way: {detail}")


EXAMPLE = UiExample(
    name="kamp-847",
    driver=DRIVER,
    check_names=CHECK_NAMES,
    expected_failures=EXPECTED_FAILURES,
    mutants=MUTANTS,
    build_fixture=build_fixture,
    check_reasons=check_reasons,
    prepare=prepare,
    driver_args=lambda lib: [sys.executable, str(lib.root / ARTIST)],
)

if __name__ == "__main__":
    sys.exit(EXAMPLE.main())
