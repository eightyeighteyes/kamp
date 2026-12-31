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

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from kamp_core import album_evidence as ae
from kamp_core import curation_proposal as cp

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
from ..media import set_mp3_mbids

DRIVER = REPO_ROOT / "scripts" / "drive_needs_review.mjs"
SEED_CHILD = Path(__file__).with_name("kamp846_seed_child.py")

ARTIST = "Harness"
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

#: Every check the driver records, in order. A tree that reports fewer
#: stopped early, and is a mismatch, never a control that "failed as
#: expected" (KAMP-817 review).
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


def _mbid(n: int) -> str:
    return f"846{n:05d}-0000-4000-8000-000000000000"


def release(
    n: int,
    album: str,
    *,
    title: str | None = None,
    date: str = "2024",
    label: str = "",
    renamed: dict[int, str] | None = None,
) -> ae.ReleaseValues:
    """A release that agrees with *album*'s files except where told."""
    count = ALBUMS[album]
    return ae.ReleaseValues(
        mbid=_mbid(n),
        title=title or album,
        album_artist=ARTIST,
        date=date,
        original_date="",
        label=label,
        release_group_mbid="",
        media=(
            ae.ReleaseMedium(
                position=1,
                format="CD",
                track_count=count,
                tracks=tuple(
                    ae.ReleaseTrack(
                        disc=1,
                        position=i,
                        title=(renamed or {}).get(
                            i, SyntheticLibrary.title_for(album, i - 1)
                        ),
                        artist=ARTIST,
                        recording_mbid=_mbid(n * 100 + i),
                        length=0.0,
                    )
                    for i in range(1, count + 1)
                ),
            ),
        ),
    )


YEARS = release(50, "Years")


def _spec(
    album: str,
    outcome: str,
    reasons: list[str],
    *ranked: tuple[ae.ReleaseValues, float],
    runner_up: dict[str, Any] | None = None,
    dismissed: bool = False,
) -> dict[str, Any]:
    match: dict[str, Any] = {"tier": "none"}
    evidence: dict[str, Any] = {"not_undoable": []}
    if ranked:
        best, score = ranked[0]
        match = {
            "tier": "ranked",
            "release": ae.release_values_to_json(best),
            "best": {"mbid": best.mbid, "score": score, "evidence": score},
        }
    if runner_up is not None:
        # A row from before KAMP-845: the runner-up is a score with no values.
        match["runner_up"] = runner_up
    else:
        evidence["candidates"] = cp.candidates_json((v, "GB", s, s) for v, s in ranked)
    evidence["album"] = {"match": match}
    return {
        "album": album,
        "decision": {
            "outcome": outcome,
            "reasons": reasons,
            "mb_values": [],
            "local_patches": [],
            "kept_user_fields": [],
            "exempt": None,
        },
        "evidence": evidence,
        "changes": [],
        "dismissed": dismissed,
    }


def review_specs() -> list[dict[str, Any]]:
    """Every review, not in list order, so the order shown is the API's."""
    years = _spec("Years", "fix_and_flag", ["year_conflict"], (YEARS, 0.97))
    # Track 2 had another year before Kamp's fix.
    years["changes"] = [
        {"track": 2, "field": "release_date", "previous": "2023", "new": "2024"}
    ]
    return [
        years,
        _spec(
            "Twins",
            "fix_and_flag",
            ["several_close_matches"],
            (release(40, "Twins", date="2020"), 0.88),
            runner_up={
                "mbid": _mbid(41),
                "score": 0.86,
                "evidence": 0.86,
                "release_track_count": 2,
                "date": "2021",
                "country": "US",
            },
        ),
        # Stored out of order: the first chip must still be the most severe.
        _spec(
            "Low B",
            "hold",
            ["year_conflict", "several_close_matches", "low_confidence_match"],
            (release(30, "Low B", date="1999"), 0.71),
        ),
        _spec(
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
        _spec("Silent", "hold", ["no_match_found"]),
        _spec("Old", "hold", ["no_match_found"], dismissed=True),
    ]


def build_fixture(scratch: Path, label: str) -> SyntheticLibrary:
    lib = build_library(
        scratch / label / "media" / "library", ALBUMS, artist=ARTIST, seconds=20
    )
    # "Years" already carries its release's IDs, so nothing is left to change.
    for track in lib.tracks:
        if track.album == "Years":
            recording = YEARS.media[0].tracks[track.index].recording_mbid
            set_mp3_mbids(track.path, release=YEARS.mbid, recording=recording)
    return lib


def seed_reviews(run: ElectronRun, timeout: float = 60.0) -> None:
    """Save the reviews once the daemon has scanned every track."""
    api = run.daemon.api
    api.post("/api/v1/library/scan")
    ids: dict[tuple[str, int], int] = {}
    deadline = time.monotonic() + timeout
    while len(ids) < sum(ALBUMS.values()):
        if time.monotonic() > deadline:
            raise RuntimeError(f"the daemon indexed only {sorted(ids)}")
        time.sleep(0.2)
        for album in ALBUMS:
            query = f"album_artist={ARTIST}&album={album.replace(' ', '%20')}"
            for t in api.get(f"/api/v1/tracks?{query}"):
                ids[(album, int(t["track_number"]))] = int(t["id"])
    specs = review_specs()
    for spec in specs:
        album = spec["album"]
        spec["track_ids"] = [ids[(album, n + 1)] for n in range(ALBUMS[album])]
        for change in spec["changes"]:
            change["track_id"] = ids[(album, change.pop("track"))]
    path = run.layout.root / "reviews.json"
    path.write_text(json.dumps(specs), encoding="utf-8")
    subprocess.run(
        [sys.executable, SEED_CHILD, run.layout.state / "library.db", path],
        env=run.daemon.env,
        cwd=REPO_ROOT,
        check=True,
        timeout=120,
    )


# ---------------------------------------------------------------- the trees


def run_tree(
    label: str, ui_dir: Path, scratch: Path, *, build: bool, seeded: bool = True
) -> list[Outcome]:
    print(f"[{label}] renderer {ui_dir}", flush=True)
    lib = build_fixture(scratch, label)
    with ElectronRun(
        scratch / label / "run", ui_dir=ui_dir, seed=lib, build=build
    ) as run:
        if seeded:
            seed_reviews(run)
        result = run.drive([find_node(), str(DRIVER)])
    run.report_teardown()
    if not run.teardown_ok:
        bad = [name for name, ok, _ in run.teardown if not ok]
        raise ControlMismatch(f"{label}: teardown left {bad}")
    outcomes = result.complete(CHECK_NAMES)
    print(f"[{label}] {summarize(outcomes)}", flush=True)
    return outcomes


def run_label(label: str, scratch: Path, build: bool) -> list[Outcome]:
    ui = REPO_ROOT / "kamp_ui"
    if label == "branch":
        return run_tree(label, ui, scratch, build=build)
    if label == "empty-store":
        # The branch's own renderer: only the store differs.
        return run_tree(label, ui, scratch, build=build, seeded=False)
    if label in MUTANTS:
        path, old, new = MUTANTS[label]
        with mutant(path, old, new, scratch / "trees" / label) as wt:
            # Unlinked before mutant() removes the worktree (see the helper).
            with linked_node_modules(wt / "kamp_ui"):
                return run_tree(label, wt / "kamp_ui", scratch, build=True)
    raise SystemExit(f"unknown tree {label!r}")


def check_reasons(results: dict[str, list[Outcome]]) -> None:
    """Each mutant must fail for its own reason, not another."""
    detail = {
        (label, o.name): o.detail for label, outs in results.items() for o in outs
    }
    keys = detail[("mutant-stop", KEYS_PASS)]
    if not keys.startswith("missing=[") or keys.startswith("missing=[]"):
        raise ControlMismatch(f"mutant-stop failed {KEYS_PASS!r} another way: {keys}")
    removed = detail[("mutant-norefresh", REMOVE)]
    if '"badge":"5"' not in removed:
        raise ControlMismatch(
            f"mutant-norefresh failed {REMOVE!r} another way: {removed}"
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

    scratch = (args.scratch or Path(tempfile.mkdtemp(prefix="kamp-846-"))).resolve()
    print(f"scratch: {scratch} (kept)", flush=True)
    labels = list(EXPECTED_FAILURES) if args.controls else [args.tree]
    results: dict[str, list[Outcome]] = {}
    try:
        for label in labels:
            # "branch" runs first and has built the renderer by then.
            build = not args.no_build and "branch" not in results
            results[label] = run_label(label, scratch, build)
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
    check_reasons(results)
    print("controls: every tree failed exactly what it must")
    return 0


if __name__ == "__main__":
    sys.exit(main())
