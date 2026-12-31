"""KAMP-846 harness: the Needs Review view against a real daemon and renderer.

``scripts/drive_needs_review.mjs`` drives the view over CDP. The reviews are
synthetic, saved after the daemon has scanned the synthetic files. MusicBrainz
is never asked: the one pick that would ask is answered by a CDP ``Fetch``
stub. This script runs the driver on four trees and checks each failed exactly
what it must:

    python -m scripts.harness.examples.kamp846_needs_review --tree branch
    python -m scripts.harness.examples.kamp846_needs_review --controls

- ``branch`` passes everything.
- ``empty-store`` is the branch with no reviews: every check about a review
  must fail, so none of them can pass on an empty view.
- ``mutant-norefresh`` drops the reload on ``library.changed``.
- ``mutant-stop`` makes the view swallow its keys.

All need 47483 free: next to a running Kamp every tree refuses, exit 3,
before anything is built or started.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from kamp_core import album_evidence as ae

from .. import (
    REPO_ROOT,
    ControlMismatch,
    ElectronRun,
    Outcome,
    SyntheticLibrary,
    build_library,
)
from .. import reviews
from ..reviews import ARTIST, fake_mbid, review_spec, seed_reviews, tag_with_release
from ..ui_example import UiExample, failure_detail

DRIVER = REPO_ROOT / "scripts" / "drive_needs_review.mjs"

ALBUMS = {"Silent": 2, "Low A": 3, "Low B": 2, "Twins": 2, "Years": 3, "Old": 2}

ORDER = "Needs Review sits right after Library"
BADGE = "the tab's badge and accessible name say 5 are waiting"
NO_BLOCK = (
    "while one album's details are held, the list is shown and another album loads"
)
FOCUS = "opening the view focuses the first row, the list's only tab stop"
ROWS = "rows are grouped by reason, most severe first, with their match and reasons"
DIFFERS = "each row says how many fields differ"
MOVE = "J, K, Down and Up move the selection and the focus, with one tab stop"
DETAIL = "the detail lists the 4 differing fields and names the one track whose title differs"
MATCHING = "the 4 agreeing fields are behind a toggle"
SWITCH = "choosing the second release shows its own 2 differences"
PICK_STAYS = "a chosen release stays chosen when the library changes"
APPLIED = "an album Kamp already fixed shows what Kamp changed, on which track"
OFFLINE = "a refused lookup keeps the details, lists local reasons only and counts down"
RETRY = "Try again asks again after the wait and shows the release"
DISMISSED = "the Dismissed filter shows only the dismissed album"
RECLICK = "clicking the current tab returns to the open list and closes the drawer"
SEARCH = "clicking the tab clears a search that covers the view"
DRAWER = "narrow: a row opens the drawer, Escape closes it and returns focus to the row"
KEYS_PASS = "the view's keys and the transport keys all reach the window"
PERSIST = "the view and its badge are back after a reload"
REMOVE = "an album dismissed elsewhere leaves the list, and the next one takes over"
EMPTY = "with everything dismissed the view says so and the badge is gone"
NO_MB = "MusicBrainz was never asked"

#: Every check the driver records, in order.
CHECK_NAMES = [
    ORDER,
    BADGE,
    NO_BLOCK,
    FOCUS,
    ROWS,
    DIFFERS,
    MOVE,
    DETAIL,
    MATCHING,
    SWITCH,
    PICK_STAYS,
    APPLIED,
    OFFLINE,
    RETRY,
    DISMISSED,
    RECLICK,
    SEARCH,
    DRAWER,
    KEYS_PASS,
    PERSIST,
    REMOVE,
    EMPTY,
    NO_MB,
]

#: label -> (file, old, new). Each ``old`` must occur exactly once at HEAD.
MUTANTS: dict[str, tuple[str, str, str]] = {
    # The badge is still seeded when the app connects; changes are missed.
    "mutant-norefresh": (
        "kamp_ui/src/renderer/src/App.tsx",
        "void useStore.getState().refreshReviews() // KAMP-846\n",
        "// mutant: no refresh when the library changes\n",
    ),
    "mutant-stop": (
        "kamp_ui/src/renderer/src/components/NeedsReviewView.tsx",
        "const onKeyDown = (e: React.KeyboardEvent): void => {\n",
        "const onKeyDown = (e: React.KeyboardEvent): void => {\n"
        "    e.stopPropagation() // mutant\n",
    ),
}

#: Written before the first run. With no reviews, only the checks that are not
#: about a review can pass. Without the refresh, the three checks that change a
#: review from outside fail: PICK_STAYS waits for the refresh it is about.
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    "empty-store": set(CHECK_NAMES) - {ORDER, SEARCH, PERSIST, EMPTY, NO_MB},
    "mutant-norefresh": {PICK_STAYS, REMOVE, EMPTY},
    "mutant-stop": {KEYS_PASS},
}


# ---------------------------------------------------------------- the reviews


def release(n: int, album: str, **differs: Any) -> ae.ReleaseValues:
    """A release that agrees with *album*'s files except where told."""
    return reviews.release(n, album, ALBUMS[album], **differs)


YEARS = release(50, "Years")


def review_specs() -> list[dict[str, Any]]:
    """Every review, not in list order, so the order shown is the API's."""
    # Track 2 had another year before Kamp's fix.
    redated = {"track": 2, "field": "release_date", "previous": "2023", "new": "2024"}
    return [
        review_spec(
            "Years",
            "fix_and_flag",
            ["year_conflict"],
            (YEARS, 0.97),
            changes=[redated],
        ),
        review_spec(
            "Twins",
            "fix_and_flag",
            ["several_close_matches"],
            (release(40, "Twins", date="2020"), 0.88),
            runner_up={
                "mbid": fake_mbid(41),
                "score": 0.86,
                "evidence": 0.86,
                "release_track_count": 2,
                "date": "2021",
                "country": "US",
            },
        ),
        # Stored out of order: the first chip must still be the most severe.
        review_spec(
            "Low B",
            "hold",
            ["year_conflict", "several_close_matches", "low_confidence_match"],
            (release(30, "Low B", date="1999"), 0.71),
        ),
        review_spec(
            "Low A",
            "hold",
            ["low_confidence_match"],
            (
                release(
                    20,
                    "Low A",
                    title="Low A Remastered",
                    date="2011",
                    renamed={2: "Renamed Two"},
                ),
                0.52,
            ),
            (release(21, "Low A", label="Second Label"), 0.41),
        ),
        review_spec("Silent", "hold", ["no_match_found"]),
        review_spec("Old", "hold", ["no_match_found"], dismissed=True),
    ]


def build_fixture(scratch: Path, label: str) -> SyntheticLibrary:
    lib = build_library(
        scratch / label / "media" / "library", ALBUMS, artist=ARTIST, seconds=20
    )
    # "Years" already carries its release's IDs, so nothing is left to change.
    tag_with_release(lib, "Years", YEARS)
    return lib


# ---------------------------------------------------------------- the trees


def prepare(run: ElectronRun, label: str) -> None:
    if label != "empty-store":
        seed_reviews(run, ALBUMS, review_specs())


def check_reasons(results: dict[str, list[Outcome]]) -> None:
    """Each mutant must fail for its own reason, not another."""
    keys = failure_detail(results, "mutant-stop", KEYS_PASS)
    if not keys.startswith("missing=[") or keys.startswith("missing=[]"):
        raise ControlMismatch(f"mutant-stop failed {KEYS_PASS!r} another way: {keys}")
    removed = failure_detail(results, "mutant-norefresh", REMOVE)
    if '"badge":"5"' not in removed:
        raise ControlMismatch(
            f"mutant-norefresh failed {REMOVE!r} another way: {removed}"
        )


EXAMPLE = UiExample(
    name="kamp-846",
    driver=DRIVER,
    check_names=CHECK_NAMES,
    expected_failures=EXPECTED_FAILURES,
    mutants=MUTANTS,
    build_fixture=build_fixture,
    check_reasons=check_reasons,
    prepare=prepare,
)

if __name__ == "__main__":
    sys.exit(EXAMPLE.main())
