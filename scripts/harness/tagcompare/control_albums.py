"""Positive-control albums that travel the real path of every run (KAMP-834).

Four synthetic albums are tagged exactly as the reference would tag them,
then three are damaged in one known way. They go through the same copy,
stamp, Kamp child, scans, reader and diff as the real albums. Each carries
a release MBID, so Kamp leaves its tags alone ("already tagged") and the
diff against the reference must report exactly the damage:

- ``untouched``: no field.
- ``no-numbers``: ``track_number`` and ``track_total`` (one TRCK frame
  holds both), and missing numbers on every track.
- ``year``: ``date`` on one track, to a year that is neither the release
  date nor the original date, so no divergence rule can absorb it (and the
  album carries more than one year).
- ``artist``: ``album_artist`` on half the tracks (and a player split).

Every damaged field must come out ``kamp_differs``. A broken library ->
harness-id mapping, a broken reader on moved files or a broken child fails
these, not only a broken diff. The files are fake MP3s, so no encoder is
needed and nothing about them depends on the machine.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from kamp_core.album_tags import (
    TrackTags,
    distinct_years,
    missing_track_numbers,
    player_split_groups,
)
from kamp_core.release_match import reference_tags

from .reader import write_fake_mp3, write_mp3_tags
from .reference import CatalogueSource
from .standin import Catalogue

#: The damage year: neither the controls' release year nor original year.
DAMAGED_YEAR = "1987"

_TITLES = ("Control One", "Control Two", "Control Three", "Control Four")


@dataclass(frozen=True)
class ControlSpec:
    variant: str
    number: int
    expected_fields: frozenset[str]

    @property
    def release_id(self) -> str:
        return f"00000000-0000-4000-9000-{self.number:012d}"

    @property
    def album(self) -> str:
        return f"Harness Control {self.variant.replace('-', ' ').title()}"

    @property
    def key(self) -> str:
        # "C" sorts after the numbered real albums.
        return f"C{self.number} - {self.album}"


CONTROLS: tuple[ControlSpec, ...] = (
    ControlSpec("untouched", 1, frozenset()),
    # TRCK holds "n/N", so stripping the number takes the total with it.
    ControlSpec("no-numbers", 2, frozenset({"track_number", "track_total"})),
    ControlSpec("year", 3, frozenset({"date"})),
    ControlSpec("artist", 4, frozenset({"album_artist"})),
)


def _release(spec: ControlSpec) -> dict[str, Any]:
    base = spec.number * 10
    return {
        "id": spec.release_id,
        "title": spec.album,
        "artist_credit": [
            {
                "name": "Harness Control Band",
                "artist_id": "00000000-0000-4000-9000-0000000000aa",
                "sort_name": "Harness Control Band",
            }
        ],
        "date": "2011-02-03",
        "country": "XW",
        "status": "Official",
        "release_group": {
            "id": f"00000000-0000-4000-9000-{spec.number + 100:012d}",
            "primary_type": "Album",
            "first_release_date": "2009",
        },
        "media": [
            {
                "position": 1,
                "format": "Digital Media",
                "tracks": [
                    {
                        "number": str(i),
                        "title": title,
                        "length": 120000 + i * 1000,
                        "recording_id": f"00000000-0000-4000-9000-{base + i:012d}",
                    }
                    for i, title in enumerate(_TITLES, start=1)
                ],
            }
        ],
    }


def control_catalogue() -> Catalogue:
    return Catalogue.of(_release(s) for s in CONTROLS)


def build_controls(dest: Path) -> list[ControlSpec]:
    """Write every control album under ``dest/<key>/``; return the specs."""
    source = CatalogueSource(control_catalogue())
    for spec in CONTROLS:
        release = source.lookup(spec.release_id)
        assert release is not None
        stubs = [
            TrackTags(rel_path=f"{i:02d}.mp3", harness_id=str(i), title=t)
            for i, t in enumerate(_TITLES, start=1)
        ]
        tags = reference_tags(stubs, release)
        for i, t in enumerate(tags):
            drop: tuple[str, ...] = ()
            if spec.variant == "no-numbers":
                drop = ("track_number",)
            elif spec.variant == "year" and i == 1:
                t = replace(t, date=DAMAGED_YEAR)
            elif spec.variant == "artist" and i < len(tags) // 2:
                t = replace(t, album_artist="Harness Control Band & Guest")
            path = dest / spec.key / f"{i + 1:02d} - {t.title}.mp3"
            write_fake_mp3(path)
            write_mp3_tags(path, t, drop=drop)
    return list(CONTROLS)


def metric_problems(spec: ControlSpec, kamp: list[TrackTags]) -> list[str]:
    """The metric each damage must also show up in, checked on Kamp's state."""
    problems: list[str] = []
    missing = missing_track_numbers(kamp)
    years = distinct_years(kamp)
    splits = player_split_groups(kamp)
    want_missing = len(kamp) if spec.variant == "no-numbers" else 0
    if missing != want_missing:
        problems.append(f"missing track numbers {missing}, expected {want_missing}")
    if (len(years) > 1) != (spec.variant == "year"):
        problems.append(f"years {sorted(years)}")
    if (splits > 0) != (spec.variant == "artist"):
        problems.append(f"player splits {splits}")
    return problems
