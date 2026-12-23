"""Positive-control albums that travel the real path of every run (KAMP-834/836).

Eight synthetic albums are tagged exactly as the reference would tag them,
then seven are damaged in one known way. They go through the same copy,
stamp, Kamp child, scans, reader and diff as the real albums. Each carries
a release MBID, so Kamp skips MusicBrainz ("already tagged"), and since
KAMP-836 it first repairs what it can locally. Each control says two
things: which fields the damage shows in the *original* files, and which
must still differ from the reference after *Kamp*:

- ``untouched``: none, none.
- ``no-numbers``: ``track_number`` and ``track_total`` (one TRCK frame
  holds both); Kamp restores both (numbered file names, total = file
  count), so none after.
- ``year``: ``date`` on one track, to a year that is neither the release
  date nor the original date; Kamp patches it back to the album's year.
- ``artist``: ``album_artist`` on half the tracks: a 2:2 tie, which Kamp
  refuses to break (``no_dominant_value``), so it still differs after.
- ``unnumbered``: numbers stripped and file names unnumbered: Kamp must
  not invent a number, nor a total with no number beside it.
- ``bandcamp``: the ``year`` damage plus a ``KAMP_SALE_ITEM_ID`` stamp:
  Bandcamp-owned, so Kamp leaves the stray year alone.
- ``disc-folders`` (KAMP-837): a two-disc release, files in ``Disc 1/``
  and ``Disc 2/`` with every disc tag stripped: ``disc_number`` and
  ``disc_total`` differ in the original; Kamp takes them from the folders,
  so none after. Before KAMP-837 both still differ (the control fails).
- ``disc-titles`` (KAMP-837): the same two discs in one folder, with the
  disc only in the album title ("... (Disc 2)") and no disc tags:
  ``album``, ``disc_number`` and ``disc_total`` differ in the original;
  Kamp strips the marker and takes the disc from it, so none after (and
  no player split).

Every field still differing after Kamp must come out ``kamp_differs``. A
broken library -> harness-id mapping, a broken reader on moved files, a
broken child or a Kamp that no longer repairs fails these, not only a
broken diff. The files are fake MP3s, so no encoder is needed and nothing
about them depends on the machine. No control exercises a MusicBrainz
overwrite: they all skip MusicBrainz, and its precedence policy is
deferred (KAMP-836 follow-up).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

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
_NUMBERS = frozenset({"track_number", "track_total"})


@dataclass(frozen=True)
class ControlSpec:
    variant: str
    number: int
    #: Fields that differ from the reference in the original files.
    original_fields: frozenset[str]
    #: Fields that must still differ from the reference after Kamp.
    kamp_fields: frozenset[str]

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
    ControlSpec("untouched", 1, frozenset(), frozenset()),
    # TRCK holds "n/N", so stripping the number takes the total with it.
    ControlSpec("no-numbers", 2, _NUMBERS, frozenset()),
    ControlSpec("year", 3, frozenset({"date"}), frozenset()),
    ControlSpec("artist", 4, frozenset({"album_artist"}), frozenset({"album_artist"})),
    ControlSpec("unnumbered", 5, _NUMBERS, _NUMBERS),
    ControlSpec("bandcamp", 6, frozenset({"date"}), frozenset({"date"})),
    ControlSpec(
        "disc-folders", 7, frozenset({"disc_number", "disc_total"}), frozenset()
    ),
    ControlSpec(
        "disc-titles",
        8,
        frozenset({"album", "disc_number", "disc_total"}),
        frozenset(),
    ),
)

#: Controls laid out as two discs of two tracks.
_TWO_DISCS = frozenset({"disc-folders", "disc-titles"})

#: KAMP-854: fields that must still differ from the reference after beets
#: (``beets import`` with the musicbrainz plugin, quiet, autotag on), with
#: the reason for each. Every control carries its release MBID, so beets
#: looks it up by id: distance ~0, a strong recommendation, and quiet mode
#: applies it, rewriting every field from the release. Hence "none" for all
#: eight, including two where Kamp deliberately keeps the damage (artist,
#: bandcamp): that contrast is a finding, not a beets failure.
#:
#: Confirmed against real beets 2.15.0 (the ``-m harness`` e2e, before any
#: real-fixture run): all eight matched by MBID with a strong
#: recommendation, distance 0.0 except disc-titles (0.0078, one ``album``
#: penalty for the "(Disc N)" suffix), and no systematic diff appeared
#: (``compilation``, ``original_date`` and per-disc ``track_total`` were the
#: suspects). Change one only with a written reason; never loosen silently.
BEETS_FIELDS: dict[str, frozenset[str]] = {s.variant: frozenset() for s in CONTROLS}
BEETS_REASONS: dict[str, str] = {
    "untouched": "matched by MBID and applied: every field from the release",
    "no-numbers": "files map to tracks by title and length; track and"
    " tracktotal are written from the release",
    "year": "the release date goes on every track (original_date: no)",
    "artist": "albumartist comes from the release credit; beets has no tie"
    " rule, it overwrites (Kamp keeps the 2:2 tie)",
    "unnumbered": "as no-numbers: the mapping needs no number in the file",
    "bandcamp": "beets ignores KAMP_SALE_ITEM_ID and overwrites the stray"
    " year (Kamp keeps it: Bandcamp owns the tags)",
    "disc-folders": "albums_in_dir joins Disc N folders into one task;"
    " per_disc_numbering: yes writes disc, disctotal and per-disc numbers",
    "disc-titles": "one folder, one task: album from the release (no"
    " '(Disc N)'), disc from the matched medium",
}

#: Writes an audio file of the given length (ms) at a path.
AudioWriter = Callable[[Path, int], None]


def _fake_audio(path: Path, length_ms: int) -> None:
    # Kamp's controls stay fake MP3s, so Kamp's baseline doesn't move.
    write_fake_mp3(path)


def _disc_of(spec: ControlSpec, i: int) -> tuple[int, int]:
    """(disc, position) of the *i*-th title (1-based)."""
    if spec.variant in _TWO_DISCS:
        return (i + 1) // 2, 2 - i % 2
    return 1, i


def _media(spec: ControlSpec) -> list[dict[str, Any]]:
    base = spec.number * 10
    media: dict[int, list[dict[str, Any]]] = {}
    for i, title in enumerate(_TITLES, start=1):
        disc, position = _disc_of(spec, i)
        media.setdefault(disc, []).append(
            {
                "number": str(position),
                "title": title,
                "length": 120000 + i * 1000,
                "recording_id": f"00000000-0000-4000-9000-{base + i:012d}",
            }
        )
    return [
        {"position": d, "format": "Digital Media", "tracks": tracks}
        for d, tracks in sorted(media.items())
    ]


def _release(spec: ControlSpec) -> dict[str, Any]:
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
        "media": _media(spec),
    }


def control_catalogue() -> Catalogue:
    return Catalogue.of(_release(s) for s in CONTROLS)


def build_controls(dest: Path, audio: AudioWriter = _fake_audio) -> list[ControlSpec]:
    """Write every control album under ``dest/<key>/``; return the specs.

    *audio* writes each file before it is tagged: fake MP3s by default
    (Kamp's controls); ``reader.write_silent_mp3`` for beets, which needs
    real MPEG frames of the catalogue's track lengths (KAMP-854).
    """
    source = CatalogueSource(control_catalogue())
    lengths = {t: 120000 + i * 1000 for i, t in enumerate(_TITLES, start=1)}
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
            name = f"{t.track_number:02d} - {t.title}.mp3"
            if spec.variant in _TWO_DISCS:
                # TPOS holds "d/D", so stripping the disc takes its total.
                drop = ("disc_number",)
            if spec.variant == "disc-folders":
                name = f"Disc {t.disc_number}/{name}"
            if spec.variant == "disc-titles":
                # One folder: the disc is only in the album title.
                name = f"{t.disc_number}-{name}"
                t = replace(t, album=f"{t.album} (Disc {t.disc_number})")
            if spec.variant in ("no-numbers", "unnumbered"):
                drop = ("track_number",)
            if spec.variant == "unnumbered":
                name = f"{t.title}.mp3"
            if spec.variant in ("year", "bandcamp") and i == 1:
                t = replace(t, date=DAMAGED_YEAR)
            if spec.variant == "bandcamp" and i == 2:
                t = replace(t, sale_item_id="1000001")
            if spec.variant == "artist" and i < len(tags) // 2:
                t = replace(t, album_artist="Harness Control Band & Guest")
            path = dest / spec.key / name
            path.parent.mkdir(parents=True, exist_ok=True)
            audio(path, lengths[t.title])
            write_mp3_tags(path, t, drop=drop)
    return list(CONTROLS)


def metric_problems(spec: ControlSpec, kamp: list[TrackTags]) -> list[str]:
    """The metric each damage left after Kamp must show up in."""
    problems: list[str] = []
    missing = missing_track_numbers(kamp)
    years = distinct_years(kamp)
    splits = player_split_groups(kamp)
    want_missing = len(kamp) if "track_number" in spec.kamp_fields else 0
    if missing != want_missing:
        problems.append(f"missing track numbers {missing}, expected {want_missing}")
    if (len(years) > 1) != ("date" in spec.kamp_fields):
        problems.append(f"years {sorted(years)}")
    if (splits > 0) != ("album_artist" in spec.kamp_fields):
        problems.append(f"player splits {splits}")
    return problems
