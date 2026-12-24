"""KAMP-76 harness: tier 1 chooses the MusicBrainz release by evidence.

Runs the real tag-compare pipeline (``scripts.harness.tagcompare.run``) on
four synthetic albums with no MBIDs, so Kamp's tier-1 lookup runs, against
the loopback stand-in and a scratch cache. Each album has several editions
in the committed catalogue (tests/fixtures/musicbrainz/catalogue.json,
KAMP-76 entries) that share recordings, so per-track votes tie and only the
scorer can tell them apart. The files are silent MP3s with the catalogue's
lengths, so the duration component is real. Nothing reaches the network,
the user's cache, the production state dir or port 47483.

    python -m scripts.harness.examples.kamp76_release_choice --controls

``--controls`` runs four trees and checks each failed exactly what it must
(expected failures written from the catalogue before the first run):

- the branch: nothing, and an offline rerun on the same cache gives a
  byte-identical report;
- ``main`` (before KAMP-76): the old vote order takes the lowest MBID among
  tied editions, so pressing-matters, counted-out and nothing-physical get
  the wrong edition, and nothing is scored; missing-facts is right by luck
  (the right edition has the lowest MBID);
- mutant ``FORMAT_WEIGHT = 0.0``: only pressing-matters (digital, lowest
  MBID, wins the tie);
- mutant earliest-date reversed: pressing-matters (the later vinyl) and
  missing-facts (the later digital edition).
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from ..controls import Outcome, check_controls, mutant, worktree
from ..isolation import REPO_ROOT, ScratchLayout
from ..tagcompare import run as run_mod
from ..tagcompare.guard import ProductionPaths
from ..tagcompare.reader import (
    audio_files,
    read_tags,
    write_mp3_tags,
    write_silent_mp3,
)
from ..tagcompare.standin import Catalogue, StandInMusicBrainz
from kamp_core.album_tags import TrackTags

UA = "kamp-harness-kamp76/0 ( loopback stand-in only )"


def _mbid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


#: album -> (artist, the edition whose tracks and lengths the files copy,
#: the edition the branch must choose, why).
ALBUMS: dict[str, tuple[str, int, int, str]] = {
    "Pressing Matters": (
        "Edition Ensemble",
        302,
        302,
        "identical editions: CD and vinyl over digital, then the earlier date",
    ),
    "Counted Out": (
        "Tally Quartet",
        312,
        312,
        "five files: the plain edition over the deluxe CD (count beats format)",
    ),
    "Nothing Physical": (
        "Stream Only Trio",
        322,
        322,
        "no physical edition: the lengths decide over the remaster",
    ),
    "Missing Facts": (
        "Unknown Quantities",
        332,
        331,
        "no format, no lengths: neutral, so the earlier date decides",
    ),
}

SCENARIOS = [*(n.lower().replace(" ", "-") for n in ALBUMS), "scored", "run-checks"]

#: Written from the catalogue before the first run (see the docstring).
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    "main": {"pressing-matters", "counted-out", "nothing-physical", "scored"},
    "mutant-format-weight": {"pressing-matters"},
    "mutant-date-order": {"pressing-matters", "missing-facts"},
}

MUTANT_FILE = "kamp_core/release_scoring.py"
MUTANTS: dict[str, tuple[str, str]] = {
    "mutant-format-weight": ("FORMAT_WEIGHT = 0.01\n", "FORMAT_WEIGHT = 0.0\n"),
    "mutant-date-order": (
        "            date_sort_key(c.date),\n",
        "            -date_sort_key(c.date),\n",
    ),
}


def build_source(root: Path) -> Path:
    """One folder per album: silent MP3s tagged like a plain rip, no MBIDs."""
    cat = Catalogue.load()
    for album, (artist, copy_of, _, _) in ALBUMS.items():
        tracks = cat.releases[_mbid(copy_of)]["media"][0]["tracks"]
        for i, t in enumerate(tracks, start=1):
            path = root / "kamp76" / album / f"{i:02d} - {t['title']}.mp3"
            write_silent_mp3(path, int(t["length"]))
            write_mp3_tags(
                path,
                TrackTags(
                    rel_path="",
                    album=album,
                    album_artist=artist,
                    artist=artist,
                    title=t["title"],
                    track_number=i,
                ),
            )
    return root


def _chosen(scratch: Path) -> dict[str, set[str]]:
    """Release MBIDs Kamp wrote, per album tag, read from its library."""
    out: dict[str, set[str]] = {}
    library = ScratchLayout(scratch / "run").library
    for path in audio_files(library):
        tags = read_tags(path, path.name)
        out.setdefault(tags.album, set()).add(tags.release_mbid)
    return out


def run_tree(
    label: str,
    code_dir: Path,
    scratch: Path,
    source: Path,
    production: ProductionPaths,
    upstream: str,
    *,
    offline: bool,
    compare_with: Path | None = None,
) -> list[Outcome]:
    opts = run_mod.RunOptions(
        source=source,
        scratch=scratch,
        cache=scratch.parent / "cache",
        offline=offline,
        user_agent="" if offline else UA,
        upstream=upstream,
        min_interval=0.0,
        production=production,
        code_dir=code_dir,
        compare_with=compare_with,
        child_timeout=1800,
    )
    code = run_mod.run(opts)
    chosen = _chosen(scratch)
    summary_path = scratch / "report" / "summary.json"
    summary: dict[str, Any] = (
        json.loads(summary_path.read_text(encoding="utf-8"))
        if summary_path.exists()
        else {}
    )
    outcomes = []
    for album, (_, _, want, why) in ALBUMS.items():
        got = chosen.get(album, set())
        ok = got == {_mbid(want)}
        outcomes.append(
            Outcome(
                album.lower().replace(" ", "-"),
                "PASS" if ok else "FAIL",
                f"{why}: chose {sorted(got)}, expected {_mbid(want)}",
            )
        )
    scored = summary.get("release_scores", {})
    outcomes.append(
        Outcome(
            "scored",
            "PASS" if scored.get("albums_scored") == len(ALBUMS) else "FAIL",
            f"release_scores: {json.dumps(scored, sort_keys=True)}",
        )
    )
    outcomes.append(
        Outcome("run-checks", "PASS" if code == 0 else "FAIL", f"run exit {code}")
    )
    for o in outcomes:
        print(f"  [{label}] {o.result:4}  {o.name}: {o.detail}", flush=True)
    return outcomes


def _never_in_use(port: int, host: str = "127.0.0.1") -> bool:
    return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--controls", action="store_true", help="all four trees")
    ap.add_argument("--scratch", type=Path, default=None)
    args = ap.parse_args(argv)
    scratch = (
        args.scratch
        or Path(tempfile.gettempdir()) / time.strftime("kamp76-harness-%Y%m%d-%H%M%S")
    ).resolve()
    scratch.mkdir(parents=True, exist_ok=False)
    print(f"KAMP-76 harness: scratch {scratch} (kept)", flush=True)
    prod = scratch / "prod"
    production = ProductionPaths(prod / "state", prod / "Music", prod / "Incoming")
    for d in (production.state_dir, production.library, production.watch_folder):
        assert d is not None
        d.mkdir(parents=True)
    source = build_source(scratch / "source")
    # The user's Kamp listens on 47483; the run only uses this to word a
    # message, and the production state here is a stand-in, so never probe it.
    setattr(run_mod, "port_in_use", _never_in_use)

    results: dict[str, list[Outcome]] = {}
    with StandInMusicBrainz(Catalogue.load()) as upstream:
        # The branch fills the scratch cache from the stand-in; every other
        # tree asks a subset (main hydrates one candidate) and runs offline.
        results["branch"] = run_tree(
            "branch",
            REPO_ROOT,
            scratch / "branch",
            source,
            production,
            upstream.url,
            offline=False,
        )
        rerun = run_tree(
            "branch-rerun",
            REPO_ROOT,
            scratch / "branch-rerun",
            source,
            production,
            upstream.url,
            offline=True,
            compare_with=scratch / "branch",
        )
        results["branch"] += [
            Outcome("rerun-identical", r.result, r.detail)
            for r in rerun
            if r.name == "run-checks"
        ]
        requests_after_branch = len(upstream.requests)
        if args.controls:
            with worktree("main", scratch / "trees") as main_tree:
                results["main"] = run_tree(
                    "main",
                    main_tree,
                    scratch / "main",
                    source,
                    production,
                    upstream.url,
                    offline=True,
                )
            for label, (old, new) in MUTANTS.items():
                with mutant(MUTANT_FILE, old, new, scratch / "trees") as tree:
                    results[label] = run_tree(
                        label,
                        tree,
                        scratch / label,
                        source,
                        production,
                        upstream.url,
                        offline=True,
                    )
        offline_upstream = len(upstream.requests) - requests_after_branch
    print(
        f"stand-in requests: {requests_after_branch} (branch), {offline_upstream}"
        " after it (offline runs must make none)",
        flush=True,
    )
    if offline_upstream:
        print("FAILED: an offline run reached the stand-in", flush=True)
        return 1
    if not args.controls:
        failed = [o.name for o in results["branch"] if not o.passed]
        print("branch:", "ok" if not failed else f"FAILED {failed}")
        return 1 if failed else 0
    check_controls(results, EXPECTED_FAILURES, expected_names=SCENARIOS)
    print("KAMP-76 harness: every tree failed exactly what it must", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
