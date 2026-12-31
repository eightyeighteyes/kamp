"""KAMP-884 harness: the Re-check dialog, deciding for real.

``scripts/drive_recheck_modal.mjs`` opens the dialog on one synthetic album per
check over CDP. The daemon is a real one whose MusicBrainz is the tag-compare
stand-in behind a scratch cache (the KAMP-863 setup), so outcomes, reasons,
renames and refusals are the product's own; only one expired preview is stubbed.

    python -m scripts.harness.examples.kamp884_recheck_modal --tree branch
    python -m scripts.harness.examples.kamp884_recheck_modal --controls

``branch`` passes everything; each mutant is one mistake a review of the plan
named, and must fail only its own checks. All need 47483 free: next to a
running Kamp every tree refuses, exit 3.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from .. import REPO_ROOT, ControlMismatch, ElectronRun, Outcome, SyntheticLibrary
from ..tagcompare.evidence import EvidenceControl, _release_obj
from ..tagcompare.mbcache import CacheServer, MusicBrainzCache
from ..tagcompare.standin import Catalogue, StandInMusicBrainz
from ..ui_example import DaemonFactory, UiExample, failure_detail
from . import kamp862_pipeline_decides as k862
from .kamp861_mb_broker import STANDIN_UA
from .kamp863_recheck_evidence import write_files

DRIVER = REPO_ROOT / "scripts" / "drive_recheck_modal.mjs"

# ---------------------------------------------------------------- the albums


def _spec(n: int, album: str) -> EvidenceControl:
    return EvidenceControl(album, n, album, "")


CLEAN = _spec(841, "Modal Clean")
YEARS = _spec(842, "Modal Years")
EDITED = _spec(843, "Modal Edited")
NOWHERE = _spec(844, "Modal Nowhere")
DISMISSED = _spec(845, "Modal Dismissed")
EXPIRED = _spec(846, "Modal Expired")
DOWN = _spec(847, "Modal Down")
#: Named by their releases; the files say ``RENAMES``' name instead.
RENAMED = _spec(848, "Follow After")
LATE = _spec(849, "Later After")
MERGED = _spec(850, "Merge Target")
RENAMES = {
    RENAMED.album: "Follow Before",
    LATE.album: "Later Before",
    MERGED.album: "Merge Source",
}

#: Every file claims its release's MBID, so a preview is one lookup.
CLAIMED = (CLEAN, YEARS, EDITED, EXPIRED, DOWN, RENAMED, LATE, MERGED)
#: MusicBrainz has no such release: held, with nothing of its own to repair.
UNLISTED = (NOWHERE, DISMISSED)
ARTIST = CLEAN.release_artist
USER_ARTIST = "Modal Own Artist"


def files_of(spec: EvidenceControl) -> dict[str, Any]:
    """How *spec*'s files differ from its release (``write_files``' arguments)."""
    return {
        "album": RENAMES.get(spec.album),
        "lower_titles": spec in (CLEAN, EXPIRED),
        "dated_1987": spec is YEARS,
        "claimed": spec in CLAIMED,
    }


def folders() -> dict[str, tuple[EvidenceControl, dict[str, Any]]]:
    """Folder (and album) name -> what is in it."""
    out = {
        RENAMES.get(s.album, s.album): (s, files_of(s)) for s in (*CLAIMED, *UNLISTED)
    }
    # The album "Merge Source" is renamed into was in the library all along.
    out[MERGED.album] = (MERGED, {**files_of(MERGED), "album": None})
    return out


def catalogue() -> Catalogue:
    return Catalogue.of([_release_obj(s, s.release) for s in CLAIMED])


def build_fixture(scratch: Path, label: str) -> SyntheticLibrary:
    root = scratch / label / "media" / "library"
    for name, (spec, how) in folders().items():
        write_files(spec, root / ARTIST / name, **how)
    return SyntheticLibrary(
        root,
        ARTIST,
        {name: spec.tracks for name, (spec, _) in folders().items()},
        fmt="mp3",
        seconds=200,
    )


# ---------------------------------------------------------------- MusicBrainz


def _musicbrainz_dir(lib_root: Path) -> Path:
    return lib_root.parents[1] / "musicbrainz"


class Asked:
    """The cache's view of every request: written down, for the driver to
    count, and refused with a 503 once the driver has made the ``down`` file."""

    def __init__(self, folder: Path) -> None:
        self.log = folder / "asked.log"
        self.down = folder / "down"

    def __call__(self, key: str) -> int:
        status = 503 if self.down.exists() else 0
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write(f"{status} {key}\n")
        return status


@contextmanager
def daemon(tree: Path) -> Iterator[DaemonFactory]:
    """A daemon whose every process asks the loopback stand-in."""
    folder = tree / "musicbrainz"
    folder.mkdir(parents=True, exist_ok=True)
    with StandInMusicBrainz(catalogue()) as standin:
        with MusicBrainzCache(
            folder / "cache",
            upstream=standin.url,
            user_agent=STANDIN_UA,
            min_interval=0.0,
            force=Asked(folder),
        ) as cache:
            with CacheServer(cache) as server:
                yield partial(
                    k862._Daemon, mb_host=f"127.0.0.1:{server.port}", retries="1"
                )


# ---------------------------------------------------------------- the library


def prepare(run: ElectronRun, label: str, timeout: float = 60.0) -> None:
    """Scan, set one artist as the user would, and dismiss one album."""
    api = run.daemon.api

    def tracks(album: str) -> list[dict[str, Any]]:
        query = urlencode({"album_artist": ARTIST, "album": album})
        return list(api.get(f"/api/v1/tracks?{query}"))

    def scanned(why: str, done: Any) -> None:
        api.post("/api/v1/library/scan")
        deadline = time.monotonic() + timeout
        while not done():
            if time.monotonic() > deadline:
                raise RuntimeError(f"the scan never finished: {why}")
            time.sleep(0.2)

    want = {name: spec.tracks for name, (spec, _) in folders().items()}
    scanned("every track", lambda: all(len(tracks(a)) == n for a, n in want.items()))
    first = next(t for t in tracks(EDITED.album) if t["track_number"] == 1)
    api.call("PATCH", f"/api/v1/tracks/{first['id']}/artist", {"artist": USER_ARTIST})
    # The edit endpoints leave the stored mtime behind (KAMP-845).
    scanned(
        "the edit",
        lambda: any(t["artist"] == USER_ARTIST for t in tracks(EDITED.album)),
    )
    key = {"album_artist": ARTIST, "album": DISMISSED.album}
    preview = api.post(f"/api/v1/albums/recheck/preview?{urlencode(key)}")
    api.post("/api/v1/albums/recheck/apply", {**key, "token": preview["token"]})
    [group] = api.get("/api/v1/reviews?status=open")["groups"]
    [item] = group["items"]
    api.post(f"/api/v1/reviews/{item['id']}/dismiss")


# ---------------------------------------------------------------- the checks

MATCHED = "a confident match says so and names its release"
FLAGGED = "a flagged album says what Apply does and shows its reasons"
EDITS = "a field the user edited is marked, and counted beside Apply"
SLOW = "a slow preview says it is asking MusicBrainz"
RECORDED = "a held album with nothing to write can be applied: the badge goes up and no file byte changes"
STAYS = "an album the user dismissed is said to stay dismissed, and Apply is off"
EXPIRY = "an expired preview shows the daemon's own words, and Check again recovers"
FOLLOWED = "the page moves to a renamed album before Apply answers, never empty, and the dialog stays"
LATE_REPLY = "a late answer about the old name does not empty the renamed album's page"
MERGE = "a rename into an album already listed waits for Apply, then moves"
WAITS = "MusicBrainz down: the button counts down, does nothing until then, and checks again after"
STAND_IN = "MusicBrainz was asked, and only the stand-in"

#: Every check the driver records, in order. MusicBrainz goes down last: the
#: daemon's cooldown is a real minute, whatever the page's clock says.
CHECK_NAMES = [
    MATCHED,
    FLAGGED,
    EDITS,
    SLOW,
    RECORDED,
    STAYS,
    EXPIRY,
    FOLLOWED,
    LATE_REPLY,
    MERGE,
    WAITS,
    STAND_IN,
]

RULES = "kamp_ui/src/shared/recheck.ts"
MODAL = "kamp_ui/src/renderer/src/components/RecheckModal.tsx"
STORE = "kamp_ui/src/renderer/src/store.ts"

#: label -> (file, old, new). Each ``old`` must occur exactly once at HEAD.
MUTANTS: dict[str, tuple[str, str, str]] = {
    "mutant-apply-needs-changes": (
        RULES,
        "(plan.change_count > 0 || flags(plan))",
        "plan.change_count > 0 /* mutant */",
    ),
    "mutant-promises-a-review": (
        RULES,
        "plan.creates_review === true && plan.review_dismissed !== true",
        "plan.creates_review === true // mutant",
    ),
    "mutant-no-edit-mark": (MODAL, "{c.user && <span", "{false && <span"),
    "mutant-no-release": (MODAL, "{release && <p", "{false && <p"),
    "mutant-no-reasons": (MODAL, "reasons.length > 0", "reasons.length < 0"),
    "mutant-no-slow-text": (
        MODAL,
        "setTimeout(() => setSlow(true), SLOW_PREVIEW_MS)",
        "setTimeout(() => setSlow(false), SLOW_PREVIEW_MS)",
    ),
    # What the client read before: a string detail or nothing.
    "mutant-string-detail-only": (
        RULES,
        "return typeof message === 'string' && message ? message : fallback",
        "return message ? fallback : fallback // mutant",
    ),
    "mutant-countdown-open": (
        "kamp_ui/src/renderer/src/components/MusicBrainzWait.tsx",
        "if (left <= 0) onRetry()",
        "onRetry() // mutant",
    ),
    # The dialog on the page's live album: it previews again after the rename.
    "mutant-live-album": (
        "kamp_ui/src/renderer/src/components/TrackList.tsx",
        "if (!album || !isFollowTarget(recheckFollow, album)) setRecheckTarget(null)",
        "setRecheckTarget((open) => open && album) // mutant",
    ),
    "mutant-no-follow": (
        RULES,
        "if (!follow || !sameKey(open, follow.from)) return { step: 'normal' }",
        "if (follow !== undefined) return { step: 'normal' } // mutant",
    ),
    "mutant-follow-too-early": (
        RULES,
        "if (target && (follow.done || !oldListed)) return",
        "if (target) return",
    ),
    "mutant-late-reply-lands": (
        STORE,
        "if (!mayShowTracks(selectedAlbum, open, now.recheckFollow, tracks.length)) return",
        "void [mayShowTracks, open] // mutant",
    ),
}

#: Written before the first run. Each check opens an album of its own. The two
#: follow mutants differ in the merge: only there is the new name listed before
#: anything is written.
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    "mutant-apply-needs-changes": {RECORDED},
    "mutant-promises-a-review": {STAYS},
    "mutant-no-edit-mark": {EDITS},
    "mutant-no-release": {MATCHED},
    "mutant-no-reasons": {FLAGGED},
    "mutant-no-slow-text": {SLOW},
    "mutant-string-detail-only": {EXPIRY},
    "mutant-countdown-open": {WAITS},
    "mutant-live-album": {FOLLOWED, LATE_REPLY, MERGE},
    "mutant-no-follow": {FOLLOWED, LATE_REPLY, MERGE},
    "mutant-follow-too-early": {MERGE},
    "mutant-late-reply-lands": {LATE_REPLY},
}

#: What each mutant's failure must say, so it failed for its own reason.
REASONS = {
    ("mutant-apply-needs-changes", RECORDED): '"canApply":false',
    ("mutant-promises-a-review", STAYS): '"said":false',
    ("mutant-no-edit-mark", EDITS): '"marked":false,"counted":true',
    ("mutant-no-release", MATCHED): '"outcome":true,"release":false',
    ("mutant-no-reasons", FLAGGED): '"outcome":true,"reasons":false',
    ("mutant-no-slow-text", SLOW): '"quick":true,"slow":false',
    ("mutant-string-detail-only", EXPIRY): '"told":false,"recovered":true',
    ("mutant-countdown-open", WAITS): '"counting":true,"quiet":false',
    ("mutant-live-album", FOLLOWED): '"moved":true,"dialogStayed":false',
    ("mutant-live-album", LATE_REPLY): '"moved":true,"summary":false',
    ("mutant-live-album", MERGE): '"moved":true,"summary":false',
    ("mutant-no-follow", FOLLOWED): '"moved":false',
    ("mutant-no-follow", LATE_REPLY): '"moved":false',
    ("mutant-no-follow", MERGE): '"stayed":true,"moved":false',
    ("mutant-follow-too-early", MERGE): '"stayed":false',
    ("mutant-late-reply-lands", LATE_REPLY): '"neverEmpty":false',
}


def check_reasons(results: dict[str, list[Outcome]]) -> None:
    for (label, name), want in REASONS.items():
        detail = failure_detail(results, label, name)
        if want not in detail:
            raise ControlMismatch(f"{label} failed {name!r} another way: {detail}")


EXAMPLE = UiExample(
    name="kamp-884",
    driver=DRIVER,
    check_names=CHECK_NAMES,
    expected_failures=EXPECTED_FAILURES,
    mutants=MUTANTS,
    build_fixture=build_fixture,
    check_reasons=check_reasons,
    prepare=prepare,
    driver_args=lambda lib: [str(lib.root / ARTIST), str(_musicbrainz_dir(lib.root))],
    daemon=daemon,
)

if __name__ == "__main__":
    sys.exit(EXAMPLE.main())
