"""KAMP-894 harness: one album search settles a well-tagged album.

Runs the real import pipeline over four synthetic albums in the tag-compare
evidence child, which records every MusicBrainz call an album made, the
release it chose and the tags left on disk. MusicBrainz is the loopback
stand-in behind a scratch cache: nothing reaches the network, the user's
cache or the production state dir.

    python -m scripts.harness.examples.kamp894_album_first

Three trees run, each about ten seconds: this checkout, the commit before
the change (:data:`BASE_REF`) and one mutant. Checks:

- A1 well-tagged, 10 tracks: one search and one lookup, no search per
  track, and the same release and tags as before the change.
- A2 a Various Artists compilation, A3 a blank album tag: the same
  requests and the same result as before the change.
- A4 the trap. The album search finds only a re-recording of the same name
  whose tracks run 8 s longer, which the scorer still calls a confident
  match (:data:`TRAP_EVIDENCE`). The release the files came from is spelled
  differently ("Color"), so only the per-track searches find it. It must be
  chosen, as before the change.

The commit before the change must fail A1 alone, and a tree that takes any
album search result as conclusive must fail A4 alone. Each clause of the
rule has its own unit test (``tests/test_release_conclusive.py``).
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from kamp_core.album_tags import TrackTags

from ..controls import Outcome, check_controls, mutant, worktree
from ..isolation import REPO_ROOT, ScratchLayout
from ..tagcompare.evidence import EVIDENCE_CHILD
from ..tagcompare.kamp_side import run_child
from ..tagcompare.mbcache import CacheServer, MusicBrainzCache
from ..tagcompare.reader import write_mp3_tags, write_silent_mp3
from ..tagcompare.standin import Catalogue, StandInMusicBrainz

#: main just before KAMP-894.
BASE_REF = "2fb5629d"

MUTANT = "mutant-always-conclusive"
MUTANT_EDIT = (
    "kamp_daemon/tagger.py",
    "    if not is_conclusive(observed, raws[best.mbid], best):\n",
    "    if False:\n",
)

USER_AGENT = "kamp-harness-894/0 ( loopback stand-in only )"
_BAND = "Albumfirst Control Band"
_VA = "Various Artists"
_DATE = "2011-03-04"
_LENGTHS_MS = tuple(150_000 + 13_000 * i for i in range(10))
#: How much longer each track of A4's re-recording runs: the far end of what
#: the scorer still reads as the same lengths.
TRAP_SHIFT_MS = 8_000


def _mbid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


@dataclass(frozen=True)
class Album:
    name: str
    title: str
    release: int
    artist: str = _BAND
    tracks: int = 6
    #: What the files' album tag says; None: the title.
    album_tag: str | None = None

    def track_title(self, i: int) -> str:
        return f"{self.name[:2]} Albumfirst Song {i}"

    def track_artist(self, i: int) -> str:
        return f"Albumfirst Act {i}" if self.artist == _VA else self.artist


ALBUMS = (
    Album("A1-well-tagged", "Albumfirst Plain Sailing", 89401, tracks=10),
    Album("A2-compilation", "Albumfirst Mixed Company", 89402, artist=_VA),
    Album("A3-blank-album", "Albumfirst No Label", 89403, album_tag=""),
    Album(
        "A4-trap",
        "Color of the Harbor Lights at Evening",
        89404,
        album_tag="Colour of the Harbour Lights at Evening",
    ),
)
TRAP = ALBUMS[-1]
#: The re-recording named exactly as A4's files are.
TRAP_RELEASE = 89405
#: Evidence of (the right release, the re-recording) for A4's files,
#: computed from the served bodies before the first run; a test pins both.
TRAP_EVIDENCE = (0.986, 0.966)

CHECKS = [a.name for a in ALBUMS]
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    BASE_REF: {"A1-well-tagged"},
    MUTANT: {"A4-trap"},
}


def _credit(name: str) -> list[dict[str, str]]:
    n = sum(name.encode())
    return [{"name": name, "artist_id": _mbid(894_000 + n), "sort_name": name}]


def _release(album: Album, mbid: int, title: str, shift_ms: int = 0) -> dict[str, Any]:
    return {
        "id": _mbid(mbid),
        "title": title,
        "artist_credit": _credit(album.artist),
        "date": _DATE,
        "country": "XW",
        "status": "Official",
        "release_group": {
            "id": _mbid(mbid + 500),
            "primary_type": "Album",
            "first_release_date": _DATE[:4],
        },
        "media": [
            {
                "position": 1,
                "format": "CD",
                "tracks": [
                    {
                        "number": str(i),
                        "title": album.track_title(i),
                        "length": _LENGTHS_MS[i - 1] + shift_ms,
                        "recording_id": _mbid(mbid * 100 + i),
                        "artist_credit": _credit(album.track_artist(i)),
                    }
                    for i in range(1, album.tracks + 1)
                ],
            }
        ],
    }


def catalogue() -> Catalogue:
    trap = _release(TRAP, TRAP_RELEASE, str(TRAP.album_tag), TRAP_SHIFT_MS)
    return Catalogue.of([*(_release(a, a.release, a.title) for a in ALBUMS), trap])


def file_tags(album: Album, i: int) -> TrackTags:
    return TrackTags(
        rel_path="",
        album=album.title if album.album_tag is None else album.album_tag,
        album_artist=album.artist,
        artist=album.track_artist(i),
        title=album.track_title(i),
        track_number=i,
        track_total=album.tracks,
        date=_DATE,
    )


def build_albums(watch: Path) -> None:
    for album in ALBUMS:
        for i in range(1, album.tracks + 1):
            path = watch / album.name / f"{i:02d} - {album.track_title(i)}.mp3"
            write_silent_mp3(path, _LENGTHS_MS[i - 1])
            write_mp3_tags(path, file_tags(album, i))


# ------------------------------------------------------------------ checks


@dataclass(frozen=True)
class Seen:
    """What one album's record shows."""

    searches: int  # by album name
    recordings: int  # one per track
    lookups: int
    release: str
    source: str
    on_disk: list[dict[str, Any]]
    decision: Any

    @classmethod
    def of(cls, record: Mapping[str, Any]) -> "Seen":
        ev: Mapping[str, Any] = record.get("evidence") or {}
        calls = Counter(ev.get("mb_calls") or [])
        match = ev.get("match") or {}
        return cls(
            searches=calls["search_releases"],
            recordings=calls["search_recordings"],
            lookups=calls["get_release_by_id"],
            release=str(match.get("best_mbid", "")),
            source=str(match.get("source", "")),
            on_disk=list(ev.get("on_disk") or []),
            decision=ev.get("decision"),
        )

    @property
    def requests(self) -> tuple[int, int, int]:
        return (self.searches, self.recordings, self.lookups)


def check_album(album: Album, now: Seen, before: Seen) -> Outcome:
    """One album of a tree against the same album before the change."""
    problems = []
    want = _mbid(album.release)
    if before.release != want:
        # Then "the same as before" would prove nothing.
        problems.append(f"{BASE_REF} chose {before.release!r}, expected {want}")
    if now.release != want:
        problems.append(f"chose {now.release!r}, expected {want}")
    if len(now.on_disk) != album.tracks:
        problems.append(f"{len(now.on_disk)} files written, expected {album.tracks}")
    if now.on_disk != before.on_disk or now.decision != before.decision:
        problems.append("tags or decision differ from before")
    if album.name.startswith("A1-"):
        if now.requests != (1, 0, 1):
            problems.append("expected one search and one lookup")
    elif album.name.startswith("A4-"):
        if now.recordings != before.recordings:
            problems.append(f"{before.recordings} recording searches before")
    elif now.requests != before.requests:
        problems.append(f"requests before {before.requests}")
    detail = (
        f"searches {now.searches}, per track {now.recordings}, lookups {now.lookups},"
        f" source {now.source!r}"
    )
    return Outcome(
        album.name,
        "FAIL" if problems else "PASS",
        detail + (f": {'; '.join(problems)}" if problems else ""),
    )


def check_albums(
    records: Mapping[str, Mapping[str, Any]], base: Mapping[str, Mapping[str, Any]]
) -> list[Outcome]:
    return [
        check_album(a, Seen.of(records[a.name]), Seen.of(base[a.name])) for a in ALBUMS
    ]


# ------------------------------------------------------------------ the run


def run_tree(label: str, code_dir: Path, scratch: Path) -> dict[str, dict[str, Any]]:
    """Every album's record. Raises when the child was not guarded or did
    not finish: that is never an outcome."""
    layout = ScratchLayout(scratch / label).create()
    build_albums(layout.watch)
    with (
        StandInMusicBrainz(catalogue()) as upstream,
        MusicBrainzCache(
            scratch / f"{label}-cache",
            offline=False,
            upstream=upstream.url,
            user_agent=USER_AGENT,
            min_interval=0.0,
        ) as cache,
        CacheServer(cache) as server,
    ):
        child = run_child(
            layout,
            code_dir,
            cache_port=server.port,
            items=CHECKS,
            timeout=300,
            script=EVIDENCE_CHILD,
        )
    if not child.marker_ok or child.probe_connections or child.exit_code != 0:
        raise RuntimeError(
            f"{label}: child exit {child.exit_code}\n{child.log[-2000:]}"
        )
    records = {r["item"]: r for r in child.outcomes}
    if set(records) != set(CHECKS):
        raise RuntimeError(f"{label}: records for {sorted(records)} only")
    return records


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--scratch", type=Path, default=None)
    args = ap.parse_args(argv)
    default = Path(tempfile.gettempdir()) / time.strftime("kamp894-%Y%m%d-%H%M%S")
    scratch = (args.scratch or default).resolve()
    scratch.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    print(f"KAMP-894 harness: scratch {scratch} (kept)", flush=True)

    records = {"branch": run_tree("branch", REPO_ROOT, scratch)}
    with worktree(BASE_REF, scratch / "trees") as tree:
        records[BASE_REF] = run_tree(BASE_REF, tree, scratch)
    with mutant(*MUTANT_EDIT, scratch / "trees") as tree:
        records[MUTANT] = run_tree(MUTANT, tree, scratch)

    results = {
        label: check_albums(found, records[BASE_REF])
        for label, found in records.items()
    }
    for label, outcomes in results.items():
        for o in outcomes:
            print(f"  [{label}] {o.result:4}  {o.name}: {o.detail}", flush=True)
    check_controls(results, EXPECTED_FAILURES, expected_names=CHECKS)
    print(
        "KAMP-894 harness: every tree failed exactly what it must"
        f" ({time.monotonic() - started:.0f} s)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
