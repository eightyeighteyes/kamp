"""KAMP-849 harness: the advanced edit grid, with real writes to synthetic files.

``scripts/drive_advanced_edit.mjs`` stages, numbers, validates, saves and leaves
over CDP. The row that fails fails for real: the driver changes its file's
modified time, and the daemon refuses it as stale. Saved numbers are read back
from disk as well as from the library.

    python -m scripts.harness.examples.kamp849_advanced_edit --tree branch
    python -m scripts.harness.examples.kamp849_advanced_edit --controls

``branch`` passes everything; each mutant is one mistake a review of the plan
named, and must fail only its own checks. All need 47483 free: next to a
running Kamp every tree refuses, exit 3, before anything is built or started.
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
from ..media import set_mp3_artist, set_mp3_numbers
from ..ui_example import UiExample, failure_detail

DRIVER = REPO_ROOT / "scripts" / "drive_advanced_edit.mjs"
ARTIST = "Harness"

#: What is saved, is saved on an album of its own.
ALBUMS = {
    "Grid Album": 5,
    "Bare Album": 4,
    "Save Album": 4,
    "Persist Album": 4,
    "Early Album": 2,
    "Quick Album": 3,
}
#: Bare Album's files, in its tracks' order. By plain text, 10 comes second.
BARE_FILES = ["1.mp3", "2.mp3", "3.mp3", "10.mp3"]

MODES = "Advanced puts the grid in place of the rows, and Quick edit is off only while edits are pending"
STAGE = "a typed cell is marked and counted, typing the old value back is no change, and nothing is sent"
RING = (
    "Tab and Enter go to the next cell and the row below, and Tab leaves after the last"
)
REVERT = "Escape and the reset arrow each put one cell back, and the grid stays open"
UNDO = (
    "Ctrl+Z and Ctrl+Shift+Z step through staged edits, and leave half-typed text alone"
)
SET_ALL = "Set for all stages nothing until its button, then takes a mixed column to one value"
AUTO = "Auto-number previews 1 to 4 in file order; Cancel stages nothing and Apply is one undo step"
VALIDATE = (
    "a number past the file total and a word each say why, and Save sends nothing"
)
SAVE_FAILS = "one request has exactly the changed fields; the row whose file changed stays pending and says so"
RETRY = "the second Save sends that row alone, and it is written"
PERSIST = "disc and track numbers are in the files, and still there after a rescan"
EARLY = "library.changed before the answer does not clear the draft"
LEAVE = "Escape, Cancel and the breadcrumb ask; keeping keeps the edits, another tab does not ask, Discard leaves"
QUICK = "quick edit still saves a title, and its Tab goes title, artist, next title"
FOCUS = "a mouse click then a key shows no focus ring on a grid button; Tab does"
KEYS = "no arrow or Space from a grid button reaches the window, and Space presses the button"

#: Every check the driver records, in order.
CHECK_NAMES = [
    MODES,
    STAGE,
    RING,
    REVERT,
    UNDO,
    SET_ALL,
    AUTO,
    VALIDATE,
    SAVE_FAILS,
    RETRY,
    PERSIST,
    EARLY,
    LEAVE,
    QUICK,
    FOCUS,
    KEYS,
]

RULES = "kamp_ui/src/shared/advancedEdit.ts"
COMPONENTS = "kamp_ui/src/renderer/src/components"

#: label -> (file, old, new). Each ``old`` must occur exactly once at HEAD.
MUTANTS: dict[str, tuple[str, str, str]] = {
    "mutant-quick-stays-on": (
        f"{COMPONENTS}/TrackList.tsx",
        "(s) => s.advancedEdit.draft !== null && isDirty(s.advancedEdit.draft)",
        "() => false // mutant",
    ),
    "mutant-same-value-is-a-change": (
        RULES,
        "([f, v]) => v !== row.original[f as GridField]",
        "([, v]) => v !== undefined // mutant",
    ),
    "mutant-enter-goes-across": (
        f"{COMPONENTS}/EditableCell.tsx",
        "ringStep(cellsAround(from, field), from,",
        "ringStep(cellsAround(from), from,",
    ),
    "mutant-undo-does-nothing": (
        RULES,
        "export const undo = (draft: Draft): Draft => step(draft, 'past', 'future')",
        "export const undo = (draft: Draft): Draft => draft // mutant",
    ),
    "mutant-set-all-first-row": (
        RULES,
        "draft.rows.map(({ id }) => ({ id, field, value }))",
        "draft.rows.slice(0, 1).map(({ id }) => ({ id, field, value })) // mutant",
    ),
    # 1, 10, 2, 3: the order of the file names as text.
    "mutant-numbers-by-text": (
        RULES,
        "for (const row of draft.rows) {",
        "for (const row of [...draft.rows].sort((a, b) => (a.uri < b.uri ? -1 : 1))) {",
    ),
    "mutant-nothing-is-invalid": (
        RULES,
        "return bad ? 'Fix the marked cells first.' : null",
        "return bad ? null : null // mutant",
    ),
    "mutant-failed-is-written": (
        RULES,
        "if (r.status === 'failed') {",
        "if (r.status === 'failed' && r.track_id < 0) { // mutant",
    ),
    "mutant-reload-takes-the-version": (
        RULES,
        "rows.push(held.id in draft.edits && !released.has(held.id) ? held : now)",
        "rows.push(now) // mutant",
    ),
    "mutant-failed-keeps-its-version": (
        RULES,
        "return r.track ? toRow(r.track) : row",
        "return r.track && r.status !== 'failed' ? toRow(r.track) : row // mutant",
    ),
    "mutant-disc-is-dropped": (
        RULES,
        "for (const f of GRID_FIELDS) {",
        "for (const f of GRID_FIELDS.slice(1)) { // mutant",
    ),
    "mutant-leaves-without-asking": (
        "kamp_ui/src/shared/advancedSession.ts",
        "if (!pending()) {",
        "if (!pending() || get().draft) { // mutant",
    ),
    "mutant-quick-tab-is-lost": (
        f"{COMPONENTS}/EditableTrackField.tsx",
        ".closest('.track-rows')",
        ".closest('.adv-edit') // mutant",
    ),
    "mutant-mouse-ring": (
        "kamp_ui/src/renderer/src/assets/layout.css",
        "html[data-focus-modality='mouse'] :focus-visible:not(input, textarea) {\n"
        "  outline: none !important;",
        "html[data-focus-modality='mouse'] :focus-visible:not(input, textarea) {\n"
        "  /* mutant */",
    ),
    "mutant-keys-leak": (
        RULES,
        "return onButton && BUTTON_KEYS.has(e.key) ? 'own' : null",
        "return onButton && e.key === 'none' ? 'own' : null // mutant",
    ),
}

#: Written before the first run. Every check starts from a reloaded page and
#: saves only to its own album, so a mutant fails where its mistake is used and
#: nowhere after. Retry goes on from Save: a mutant that leaves the wrong rows
#: pending there fails both.
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    "mutant-quick-stays-on": {MODES},
    "mutant-same-value-is-a-change": {STAGE, REVERT},
    "mutant-enter-goes-across": {RING},
    "mutant-undo-does-nothing": {UNDO, AUTO},
    "mutant-set-all-first-row": {SET_ALL},
    "mutant-numbers-by-text": {AUTO},
    "mutant-nothing-is-invalid": {VALIDATE},
    "mutant-failed-is-written": {SAVE_FAILS, RETRY},
    "mutant-reload-takes-the-version": {SAVE_FAILS, RETRY, EARLY},
    "mutant-failed-keeps-its-version": {RETRY},
    "mutant-disc-is-dropped": {PERSIST},
    "mutant-leaves-without-asking": {LEAVE},
    "mutant-quick-tab-is-lost": {QUICK},
    "mutant-mouse-ring": {FOCUS},
    "mutant-keys-leak": {KEYS},
}


def build_fixture(scratch: Path, label: str) -> SyntheticLibrary:
    lib = build_library(
        scratch / label / "media" / "library", ALBUMS, artist=ARTIST, seconds=20
    )
    paths: dict[str, list[Path]] = {album: [] for album in ALBUMS}
    for track in lib.tracks:
        paths[track.album].append(track.path)
    set_mp3_artist(paths["Grid Album"][4], "Guest")
    # Room for a second disc: the files' own totals are the limit.
    for n, path in enumerate(paths["Persist Album"], start=1):
        set_mp3_numbers(path, track=f"{n}/4", disc="1/2")
    for path, name in zip(paths["Bare Album"], BARE_FILES, strict=True):
        set_mp3_numbers(path, track=None, disc=None)
        path.rename(path.with_name(name))
    return lib


#: What a mutant's failure must say, so it failed for its own reason.
REASONS = {
    ("mutant-quick-stays-on", MODES): '"instead":true,"off":false',
    ("mutant-same-value-is-a-change", STAGE): '"counted":true,"noChange":false',
    ("mutant-same-value-is-a-change", REVERT): '"one":false',
    ("mutant-enter-goes-across", RING): '"ring":false,"left":true',
    ("mutant-undo-does-nothing", UNDO): '"steps":false,"typing":true',
    ("mutant-undo-does-nothing", AUTO): '"applied":true,"oneStep":false',
    ("mutant-set-all-first-row", SET_ALL): '"waits":true,"all":false',
    ("mutant-numbers-by-text", AUTO): '"order":true,"preview":false',
    ("mutant-nothing-is-invalid", VALIDATE): '"why":true,"off":false,"quiet":false',
    (
        "mutant-failed-is-written",
        SAVE_FAILS,
    ): '"request":true,"some":true,"pending":false',
    ("mutant-failed-is-written", RETRY): '"alone":false,"written":false',
    ("mutant-reload-takes-the-version", SAVE_FAILS): '"some":false',
    ("mutant-reload-takes-the-version", RETRY): '"alone":false',
    ("mutant-reload-takes-the-version", EARLY): '"reread":true,"kept":false',
    ("mutant-failed-keeps-its-version", RETRY): '"alone":true,"written":false',
    ("mutant-disc-is-dropped", PERSIST): '"written":true,"files":false',
    ("mutant-leaves-without-asking", LEAVE): '"clean":true,"asked":false',
    ("mutant-quick-tab-is-lost", QUICK): '"ring":false,"named":true',
    ("mutant-mouse-ring", FOCUS): '"mouse":false,"key":true',
    ("mutant-keys-leak", KEYS): '"delivered":true,"quiet":false',
}


def check_reasons(results: dict[str, list[Outcome]]) -> None:
    for (label, name), want in REASONS.items():
        detail = failure_detail(results, label, name)
        if want not in detail:
            raise ControlMismatch(f"{label} failed {name!r} another way: {detail}")


EXAMPLE = UiExample(
    name="kamp-849",
    driver=DRIVER,
    check_names=CHECK_NAMES,
    expected_failures=EXPECTED_FAILURES,
    mutants=MUTANTS,
    build_fixture=build_fixture,
    check_reasons=check_reasons,
    driver_args=lambda lib: [sys.executable, str(lib.root / ARTIST)],
)

if __name__ == "__main__":
    sys.exit(EXAMPLE.main())
