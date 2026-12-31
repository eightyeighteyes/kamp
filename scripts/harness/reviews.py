"""Synthetic Needs Review rows for a harness library (KAMP-846, KAMP-847).

A release that agrees with a :func:`build_library` album except where told, the
review around it, and saving them into the scratch database once the daemon has
scanned the files. Nothing here asks MusicBrainz: every release is made up.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from kamp_core import album_evidence as ae
from kamp_core import curation_proposal as cp

from .electron import ElectronRun
from .isolation import REPO_ROOT
from .media import SyntheticLibrary, set_mp3_mbids

ARTIST = "Harness"
SEED_CHILD = Path(__file__).parent / "examples" / "kamp846_seed_child.py"


def fake_mbid(n: int) -> str:
    return f"846{n:05d}-0000-4000-8000-000000000000"


def release(
    n: int,
    album: str,
    count: int,
    *,
    title: str | None = None,
    date: str = "2024",
    label: str = "",
    renamed: dict[int, str] | None = None,
) -> ae.ReleaseValues:
    """A release that agrees with *album*'s *count* files except where told."""
    return ae.ReleaseValues(
        mbid=fake_mbid(n),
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
                        recording_mbid=fake_mbid(n * 100 + i),
                        length=0.0,
                    )
                    for i in range(1, count + 1)
                ),
            ),
        ),
    )


def review_spec(
    album: str,
    outcome: str,
    reasons: list[str],
    *ranked: tuple[ae.ReleaseValues, float],
    runner_up: dict[str, Any] | None = None,
    changes: Sequence[Mapping[str, Any]] = (),
    dismissed: bool = False,
) -> dict[str, Any]:
    """A review of *album*, with *ranked* releases best first.

    *changes* are what Kamp wrote at import, each naming its ``track`` number.
    """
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
        "changes": [dict(c) for c in changes],
        "dismissed": dismissed,
    }


def tag_with_release(lib: SyntheticLibrary, album: str, r: ae.ReleaseValues) -> None:
    """Give *album*'s files *r*'s IDs, so *r* leaves nothing to change."""
    for track in lib.tracks:
        if track.album == album:
            recording = r.media[0].tracks[track.index].recording_mbid
            set_mp3_mbids(track.path, release=r.mbid, recording=recording)


def seed_reviews(
    run: ElectronRun,
    albums: Mapping[str, int],
    specs: Sequence[dict[str, Any]],
    timeout: float = 60.0,
) -> None:
    """Save *specs* once the daemon has scanned every track of *albums*."""
    api = run.daemon.api
    api.post("/api/v1/library/scan")
    ids: dict[tuple[str, int], int] = {}
    deadline = time.monotonic() + timeout
    while len(ids) < sum(albums.values()):
        if time.monotonic() > deadline:
            raise RuntimeError(f"the daemon indexed only {sorted(ids)}")
        time.sleep(0.2)
        for album in albums:
            query = urlencode({"album_artist": ARTIST, "album": album})
            for t in api.get(f"/api/v1/tracks?{query}"):
                ids[(album, int(t["track_number"]))] = int(t["id"])
    for spec in specs:
        album = spec["album"]
        spec["track_ids"] = [ids[(album, n + 1)] for n in range(albums[album])]
        for change in spec["changes"]:
            change["track_id"] = ids[(album, change.pop("track"))]
    path = run.layout.root / "reviews.json"
    path.write_text(json.dumps(list(specs)), encoding="utf-8")
    subprocess.run(
        [sys.executable, SEED_CHILD, run.layout.state / "library.db", path],
        env=run.daemon.env,
        cwd=REPO_ROOT,
        check=True,
        timeout=120,
    )
