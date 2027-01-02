"""KAMP-849 harness: the advanced edit grid, with real writes to synthetic files.

KAMP-851 added every other tag field: column groups, locked IDs, the
compilation box and editable totals.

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
from ..media import (
    set_mp3_artist,
    set_mp3_date,
    set_mp3_mbids,
    set_mp3_numbers,
)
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
    "Detail Album": 3,
    "Flag Album": 3,
}
#: The driver knows these.
RELEASE_ID = "11111111-1111-4111-8111-111111111111"
RECORDING_ID = "22222222-2222-4222-8222-22222222222{}"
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
VALIDATE = "a number past its total, a total below its number and a word each say why, and Save sends nothing"
SAVE_FAILS = "one request has exactly the changed fields; the row whose file changed stays pending and says so"
RETRY = "the second Save sends that row alone, and it is written"
PERSIST = "disc and track numbers are in the files, and still there after a rescan"
EARLY = "library.changed before the answer does not clear the draft"
LEAVE = "Escape, Cancel and the breadcrumb ask; keeping keeps the edits, another tab does not ask, Discard leaves"
QUICK = "quick edit still saves a title, and its Tab goes title, artist, next title"
GROUPS = "column groups show and hide, every column has Set for all, and the choice survives a reload"
STORAGE = "a junk or unreadable stored choice still opens the grid, and a failing write still toggles"
LAYOUT = "with every group on, no cell the focus moves to stops under the header or the row headings"
MBID = "an ID ignores typing until its pencil or F2, and copy hands over the whole value, locked rows too"
HIDDEN = "a bad date in a hidden column is said in the row heading, counted on its toggle, and blocks Save"
DETAIL_SAVE = "totals, the original date and an ID are saved as exactly those fields, and the files keep their release date"
FLAGS = "compilation toggles and shows mixed, and Set for all on it and on Composer saves a boolean and a list"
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
    GROUPS,
    STORAGE,
    LAYOUT,
    MBID,
    HIDDEN,
    DETAIL_SAVE,
    FLAGS,
    FOCUS,
    KEYS,
]

RULES = "kamp_ui/src/shared/advancedEdit.ts"
COMPONENTS = "kamp_ui/src/renderer/src/components"
COLUMNS = "kamp_ui/src/shared/advancedColumns.ts"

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
        f"{COMPONENTS}/cellKeys.ts",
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
    # KAMP-851.
    "mutant-total-not-saved": (
        RULES,
        "if (value !== undefined) fields[f] = wire(f, value)",
        "if (value !== undefined && f !== 'disc_total') fields[f] = wire(f, value)",
    ),
    "mutant-total-sent-alone": (
        RULES,
        "const beside = pair?.number === f &&",
        "const beside = f === 'title' && pair?.number === f &&",
    ),
    "mutant-pair-not-judged": (
        RULES,
        "if (field !== at) return null",
        "if (field !== at || at !== null) return null",
    ),
    "mutant-any-date": (
        RULES,
        "return year >= 1 && month >= 1 && month <= 12 && day >= 1 && day <= days[month - 1]",
        "return year + month + day + days.length > 0 // mutant",
    ),
    "mutant-flag-as-text": (
        RULES,
        "field === 'compilation' ? value === '1' :",
        "field === 'compilation' ? value :",
    ),
    "mutant-starts-unlocked": (
        f"{COMPONENTS}/EditableCell.tsx",
        "const [unlocked, setUnlocked] = useState(false)",
        "const [unlocked, setUnlocked] = useState(true)",
    ),
    "mutant-copy-is-cut": (
        f"{COMPONENTS}/CopyButton.tsx",
        "writeText(value)",
        "writeText(value.slice(0, 8))",
    ),
    "mutant-hidden-error-is-lost": (
        f"{COMPONENTS}/AdvancedEditGrid.tsx",
        "{hiddenProblems(draft, row.id, visible).map(",
        "{hiddenProblems(draft, row.id, visible).slice(0, 0).map(",
    ),
    "mutant-choice-not-saved": (
        COLUMNS,
        "storage().setItem(GROUPS_KEY, JSON.stringify(groups))",
        "storage() // mutant",
    ),
    "mutant-junk-is-trusted": (
        COLUMNS,
        "return Array.isArray(value) && value.every(isGroup) ? value : DEFAULT_GROUPS",
        "return value as readonly ColumnGroup[] // mutant",
    ),
    "mutant-read-not-caught": (
        COLUMNS,
        "  } catch {\n    return DEFAULT_GROUPS\n  }\n}\n\nexport function saveGroups",
        "  } finally {\n    // mutant\n  }\n}\n\nexport function saveGroups",
    ),
    "mutant-write-not-caught": (
        COLUMNS,
        "// The columns are still shown; only the next opening forgets.",
        "throw new Error('mutant')",
    ),
    "mutant-no-scroll-padding": (
        "kamp_ui/src/renderer/src/assets/advanced-edit.css",
        "scroll-padding: 96px 8px 8px calc(var(--adv-head) + 17px);",
        "scroll-padding: 60px 8px 8px 0;",
    ),
}

#: Written before the first run. Every check starts from a reloaded page and
#: saves only to its own album, so a mutant fails where its mistake is used and
#: nowhere after. Retry goes on from Save: a mutant that leaves the wrong rows
#: pending there fails both.
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    "mutant-quick-stays-on": {MODES},
    "mutant-same-value-is-a-change": {STAGE, REVERT, FLAGS},
    "mutant-enter-goes-across": {RING},
    "mutant-undo-does-nothing": {UNDO, AUTO},
    "mutant-set-all-first-row": {SET_ALL, FLAGS},
    "mutant-numbers-by-text": {AUTO},
    "mutant-nothing-is-invalid": {VALIDATE, HIDDEN},
    "mutant-failed-is-written": {SAVE_FAILS, RETRY},
    "mutant-reload-takes-the-version": {SAVE_FAILS, RETRY, EARLY},
    "mutant-failed-keeps-its-version": {RETRY},
    "mutant-disc-is-dropped": {PERSIST, DETAIL_SAVE},
    "mutant-leaves-without-asking": {LEAVE},
    "mutant-quick-tab-is-lost": {QUICK},
    "mutant-mouse-ring": {FOCUS},
    "mutant-keys-leak": {KEYS},
    "mutant-total-not-saved": {DETAIL_SAVE},
    "mutant-total-sent-alone": {DETAIL_SAVE},
    "mutant-pair-not-judged": {VALIDATE},
    "mutant-any-date": {HIDDEN},
    "mutant-flag-as-text": {FLAGS},
    "mutant-starts-unlocked": {MBID},
    "mutant-copy-is-cut": {MBID},
    "mutant-hidden-error-is-lost": {HIDDEN},
    # With nothing written, the failing write is never reached either.
    "mutant-choice-not-saved": {GROUPS, STORAGE},
    "mutant-junk-is-trusted": {STORAGE},
    "mutant-read-not-caught": {STORAGE},
    "mutant-write-not-caught": {STORAGE},
    # Without the padding a cell scrolled into view also stops under the
    # header, so VALIDATE's click on one lands on the column heading.
    "mutant-no-scroll-padding": {LAYOUT, VALIDATE},
}


def build_fixture(scratch: Path, label: str) -> SyntheticLibrary:
    lib = build_library(
        scratch / label / "media" / "library", ALBUMS, artist=ARTIST, seconds=20
    )
    paths: dict[str, list[Path]] = {album: [] for album in ALBUMS}
    for track in lib.tracks:
        paths[track.album].append(track.path)
    set_mp3_artist(paths["Grid Album"][4], "Guest")
    # A full release date, IDs, and no disc tag at all: the library reads
    # disc 1, and the daemon judges the file.
    for n, path in enumerate(paths["Detail Album"], start=1):
        set_mp3_date(path, "2001-05-17")
        set_mp3_mbids(path, release=RELEASE_ID, recording=RECORDING_ID.format(n))
        set_mp3_numbers(path, track=f"{n}/3", disc=None)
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
    ("mutant-nothing-is-invalid", VALIDATE): '"off":false,"quiet":false',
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
    ("mutant-same-value-is-a-change", FLAGS): '"space":false',
    ("mutant-set-all-first-row", FLAGS): '"all":false',
    ("mutant-nothing-is-invalid", HIDDEN): '"counted":true,"blocked":false',
    ("mutant-disc-is-dropped", DETAIL_SAVE): '"request":false',
    ("mutant-total-not-saved", DETAIL_SAVE): '"request":false',
    ("mutant-total-sent-alone", DETAIL_SAVE): '"request":false,"written":false',
    ("mutant-pair-not-judged", VALIDATE): '"why":false',
    ("mutant-any-date", HIDDEN): '"heading":false',
    ("mutant-flag-as-text", FLAGS): '"request":false,"written":false',
    ("mutant-starts-unlocked", MBID): '"sealed":false',
    ("mutant-copy-is-cut", MBID): '"ignored":true,"copied":false',
    ("mutant-hidden-error-is-lost", HIDDEN): '"heading":false,"counted":true',
    ("mutant-choice-not-saved", GROUPS): '"chosen":true,"kept":false',
    ("mutant-choice-not-saved", STORAGE): '"toggled":true,"written":false',
    ("mutant-junk-is-trusted", STORAGE): '"junk":false,"opened":true',
    ("mutant-read-not-caught", STORAGE): '"junk":true,"opened":false',
    ("mutant-write-not-caught", STORAGE): '"read":true,"toggled":false',
    ("mutant-no-scroll-padding", LAYOUT): '"padded":false',
    ("mutant-no-scroll-padding", VALIDATE): "would hit TH.adv-column",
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
