"""KAMP-850 harness: the detail tags reach the library, the files and back.

A real daemon (``IsolatedDaemon``, scratch state) over albums written with
plain mutagen under Picard's names, never through Kamp's own table, so a wrong
name can't agree with itself. No MusicBrainz: nothing is imported, and the
network guard would stop a lookup.

    python -m scripts.harness.examples.kamp850_tag_fields --tree branch
    python -m scripts.harness.examples.kamp850_tag_fields --controls

Checks (every one is reported; a check that can't run is a FAIL):

- H1 scan: one MP3, FLAC, Ogg and M4A each list all thirteen detail fields, in
  the API and in the ``tracks`` row, and none records a source of its own.
- H2 rescan: new mtimes alone change no value and no source; an outside edit
  of every file (composer, track total) then lands, and nothing else moves.
- H3 batch edit: every field of ``POST /tracks/batch-tags`` this ticket added,
  on all four formats. Plain mutagen reads the values back, each is recorded
  ``user``, and a rescan changes neither.
- H4 upgrade: origin/main's daemon builds a library and a review is saved in
  it. The tree under test opens it: one backup, schema 70, every detail field
  filled without touching a file, the review still open, and the next scan
  reads nothing again. The time of the first fill is reported.
- H5 refusals: a bad UUID, a total below its number and a stale version fail
  their own rows, with their files' bytes unchanged, and the good row lands.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

import mutagen.flac
import mutagen.id3
import mutagen.mp4
import mutagen.oggvorbis

from ..controls import Outcome, check_controls, worktree
from ..daemon import IsolatedDaemon
from ..isolation import REPO_ROOT, ScratchLayout
from ..media import encode_audio
from ..reviews import SEED_CHILD, review_spec

H1 = "H1 scan"
H2 = "H2 rescan"
H3 = "H3 batch edit"
H4 = "H4 upgrade"
H5 = "H5 refusals"
CHECKS = [H1, H2, H3, H4, H5]

MAIN_TREE = "origin/main"

#: label -> [(file, old, new)]; each ``old`` must occur exactly once at HEAD.
MUTANTS: dict[str, list[tuple[str, str, str]]] = {
    "mutant-reader": [
        (
            "kamp_core/detail_tags.py",
            'total("discnumber", "disctotal", "totaldiscs")',
            'total("discnumber", "totaldiscs")',
        )
    ],
    "mutant-rescan-skips": [
        (
            "kamp_core/library.py",
            '                " mb_recording_id=?, genre=?, label=?,"\n'
            "                f\" {', '.join(f'{n}=?' for n in DETAIL_FIELDS)}"
            ' WHERE id=?",\n',
            '                " mb_recording_id=?, genre=?, label=? WHERE id=?",\n',
        ),
        (
            "kamp_core/library.py",
            "                    (*_upd(tid, t)[:-1], *_detail_params(t), tid)\n",
            "                    _upd(tid, t)\n",
        ),
    ],
    "mutant-no-user": [
        (
            "kamp_core/batch_tags.py",
            '{_source_name(name): "user" for name in changed}',
            '{_source_name(name): "import" for name in changed}',
        )
    ],
    "mutant-no-backfill": [
        (
            "kamp_core/library.py",
            "        self._backfill_details(on_disk)\n",
            "",
        )
    ],
    "mutant-hash-all-fields": [
        (
            "kamp_core/curation_review.py",
            "from .tag_provenance import CORE_TAG_FIELDS\n",
            "from .tag_provenance import TAG_FIELDS as CORE_TAG_FIELDS\n",
        )
    ],
    "mutant-no-total-check": [
        (
            "kamp_core/batch_tags.py",
            "        row.problem = te.check_totals(row.fields, tags, queued)\n",
            "",
        )
    ],
}

#: Written before the first run.
#: - origin/main has none of it: no columns, no fields in the batch. It fails
#:   everything, which says little by itself, so each check has a mutant too.
#: - reader: the FLAC and Ogg disc totals are never read. H1, H2 and H4 compare
#:   them, and H3's read-back calls the written total lost. H5 uses MP3s.
#: - rescan skips the new columns: only an outside edit shows it (H2). H3's
#:   values are in the DB before its rescan.
#: - no user: the edit lands but nothing protects it (H3).
#: - no backfill: the upgraded library stays NULL (H4).
#: - hash over all fields: every stored review hash reads as an outside change
#:   when the library is opened (H4).
#: - no total check: the total below the number is written (H5).
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    MAIN_TREE: set(CHECKS),
    "mutant-reader": {H1, H2, H3, H4},
    "mutant-rescan-skips": {H2},
    "mutant-no-user": {H3},
    "mutant-no-backfill": {H4},
    "mutant-hash-all-fields": {H4},
    "mutant-no-total-check": {H5},
}

ARTIST = "Harness"
FORMATS = ("mp3", "flac", "ogg", "m4a")
BULK = 500  # files in H4's library besides the others, to time the fill
FILL_LINE = "KAMP-850: read the detail tags"


def _uuid(n: int) -> str:
    return f"{n:08d}-0850-4000-8000-000000000000"


#: What the files say, in the API's form.
DETAILS: dict[str, Any] = {
    "track_total": 4,
    "disc_total": 2,
    "compilation": True,
    "original_date": "1969-09-26",
    "mb_release_group_id": _uuid(1),
    "mb_artist_ids": f"{_uuid(2)}; {_uuid(3)}",
    "composer": "First Writer; Second Writer",
    "sort_artist": "Harness, The",
    "sort_album_artist": "Harness, The",
    "sort_album": "Formats, The",
    "sort_title": "Song, A",
    "isrc": "GBAYE0601690",
    "catalog_number": "CAT 1; CAT 2",
}
#: What H3 writes: every one differs from DETAILS.
EDITS: dict[str, Any] = {
    "track_total": 9,
    "disc_total": 3,
    "compilation": False,
    "original_date": "1971",
    "mb_release_id": _uuid(11),
    "mb_recording_id": _uuid(12),
    "mb_release_group_id": _uuid(13),
    "mb_artist_ids": f"{_uuid(14)}; {_uuid(15)}",
    "composer": "Third Writer; Fourth Writer",
    "sort_artist": "Edited, The",
    "sort_album_artist": "Edited, The",
    "sort_album": "Edit, The",
    "sort_title": "Edit, An",
    "isrc": "USRC17607839",
    "catalog_number": "CAT 9",
}

# ------------------------------------------------- plain mutagen, both ways

#: field -> (ID3 frame, Vorbis comment, MP4 atom), from Picard's tag mapping.
_ITUNES = "----:com.apple.iTunes:"
NAMES: dict[str, tuple[str, str, str]] = {
    "original_date": ("TDOR", "ORIGINALDATE", f"{_ITUNES}ORIGINALDATE"),
    "mb_release_id": (
        "TXXX:MusicBrainz Album Id",
        "MUSICBRAINZ_ALBUMID",
        f"{_ITUNES}MusicBrainz Album Id",
    ),
    "mb_recording_id": (
        "UFID:http://musicbrainz.org",
        "MUSICBRAINZ_TRACKID",
        f"{_ITUNES}MusicBrainz Track Id",
    ),
    "mb_release_group_id": (
        "TXXX:MusicBrainz Release Group Id",
        "MUSICBRAINZ_RELEASEGROUPID",
        f"{_ITUNES}MusicBrainz Release Group Id",
    ),
    "mb_artist_ids": (
        "TXXX:MusicBrainz Artist Id",
        "MUSICBRAINZ_ARTISTID",
        f"{_ITUNES}MusicBrainz Artist Id",
    ),
    "composer": ("TCOM", "COMPOSER", "\xa9wrt"),
    "sort_artist": ("TSOP", "ARTISTSORT", "soar"),
    "sort_album_artist": ("TSO2", "ALBUMARTISTSORT", "soaa"),
    "sort_album": ("TSOA", "ALBUMSORT", "soal"),
    "sort_title": ("TSOT", "TITLESORT", "sonm"),
    "isrc": ("TSRC", "ISRC", f"{_ITUNES}ISRC"),
    "catalog_number": (
        "TXXX:CATALOGNUMBER",
        "CATALOGNUMBER",
        f"{_ITUNES}CATALOGNUMBER",
    ),
}
#: title, artist, album artist, album.
_BASIC = (
    ("TIT2", "TITLE", "\xa9nam"),
    ("TPE1", "ARTIST", "\xa9ART"),
    ("TPE2", "ALBUMARTIST", "aART"),
    ("TALB", "ALBUM", "\xa9alb"),
)


def _open(path: Path) -> Any:
    """The file's tags by format, never through ``mutagen.File`` (CLAUDE.md)."""
    if path.suffix == ".mp3":
        try:
            return mutagen.id3.ID3(str(path))
        except Exception:  # no header yet
            return mutagen.id3.ID3()
    if path.suffix == ".m4a":
        return mutagen.mp4.MP4(str(path))
    if path.suffix == ".flac":
        return mutagen.flac.FLAC(str(path))
    return mutagen.oggvorbis.OggVorbis(str(path))


def write_plain(path: Path, number: int, fields: Mapping[str, Any]) -> None:
    """Set *fields* on *path*, track *number* of disc 1; the rest is kept."""
    f = _open(path)
    column = {".mp3": 0, ".m4a": 2}.get(path.suffix, 1)
    for name, value in fields.items():
        if name not in NAMES:
            continue
        key, values = NAMES[name][column], str(value).split("; ")
        if column == 1:
            f[key] = values
        elif column == 2:
            f[key] = (
                [mutagen.mp4.MP4FreeForm(v.encode()) for v in values]
                if key.startswith(_ITUNES)
                else values
            )
        else:
            _id3_text(f, key, values)
    total = fields.get("track_total")
    discs = fields.get("disc_total")
    if column == 0:
        if total:
            _id3_text(f, "TRCK", [f"{number}/{total}"])
        if discs:
            _id3_text(f, "TPOS", [f"1/{discs}"])
        if "compilation" in fields:
            _id3_text(f, "TCMP", ["1" if fields["compilation"] else "0"])
        f.save(str(path))
        return
    if column == 1:
        if total:
            f["TRACKNUMBER"], f["TRACKTOTAL"] = [str(number)], [str(total)]
        if discs:
            f["DISCNUMBER"], f["DISCTOTAL"] = ["1"], [str(discs)]
        if "compilation" in fields:
            f["COMPILATION"] = ["1" if fields["compilation"] else "0"]
    else:
        if total:
            f["trkn"] = [(number, total)]
        if discs:
            f["disk"] = [(1, discs)]
        if "compilation" in fields:
            f["cpil"] = bool(fields["compilation"])
    f.save()


def _id3_text(tags: Any, key: str, values: list[str]) -> None:
    tags.delall(key)
    if key.startswith("TXXX:"):
        frame = mutagen.id3.TXXX(encoding=3, desc=key[5:], text=values)
    else:
        frame = getattr(mutagen.id3, key)(encoding=3, text=values)
    tags.add(frame)


def read_plain(path: Path) -> dict[str, Any]:
    """Every field of EDITS as the file holds it, "; " between several values."""
    f = _open(path)
    column = {".mp3": 0, ".m4a": 2}.get(path.suffix, 1)

    def values(key: str) -> list[str]:
        if column == 0:
            frame = f.get(key)
            if frame is None:
                return []
            if key.startswith("UFID:"):
                return [frame.data.decode("ascii")]
            return [str(t) for t in frame.text]
        found = f.get(key) or []
        return [v.decode() if isinstance(v, bytes) else str(v) for v in found]

    def one(key: str) -> str:
        return next(iter(values(key)), "")

    out: dict[str, Any] = {n: "; ".join(values(k[column])) for n, k in NAMES.items()}
    if column == 2:
        out["track_total"] = (f.get("trkn") or [(0, 0)])[0][1]
        out["disc_total"] = (f.get("disk") or [(0, 0)])[0][1]
        out["compilation"] = bool(f.get("cpil"))
    elif column == 1:
        out["track_total"] = int(one("TRACKTOTAL") or 0)
        out["disc_total"] = int(one("DISCTOTAL") or 0)
        out["compilation"] = one("COMPILATION") == "1"
    else:
        out["track_total"] = int((one("TRCK") + "/0").split("/")[1])
        out["disc_total"] = int((one("TPOS") + "/0").split("/")[1])
        out["compilation"] = one("TCMP") == "1"
    return out


def write_track(
    path: Path, number: int, title: str, album: str, fields: Mapping[str, Any]
) -> Path:
    """A track of *album* with its basic tags and *fields*."""
    f = _open(path)
    column = {".mp3": 0, ".m4a": 2}.get(path.suffix, 1)
    for names, value in zip(_BASIC, (title, ARTIST, ARTIST, album)):
        if column == 0:
            _id3_text(f, names[0], [value])
        else:
            f[names[column]] = [value]
    if column == 0:
        f.save(str(path))
    else:
        f.save()
    write_plain(path, number, fields)
    return path


class Sources:
    """One blank file of each format, copied for every track."""

    def __init__(self, folder: Path) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        self._of = {
            "mp3": encode_audio(folder / "blank.mp3", 1.0),
            "flac": encode_audio(folder / "blank.flac", 1.0, fmt="flac"),
        }
        # The suite's committed containers: nothing here can encode these two.
        for fmt in ("ogg", "m4a"):
            fixture = REPO_ROOT / "tests" / "fixtures" / "audio" / f"blank.{fmt}"
            self._of[fmt] = Path(shutil.copyfile(fixture, folder / f"blank.{fmt}"))

    def track(
        self,
        library: Path,
        album: str,
        number: int,
        fmt: str,
        fields: Mapping[str, Any],
    ) -> Path:
        folder = library / ARTIST / album
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{number:03d}.{fmt}"
        shutil.copyfile(self._of[fmt], path)
        return write_track(path, number, f"{album} {number}", album, fields)

    def formats(self, library: Path) -> list[Path]:
        return [
            self.track(library, "Formats", n, fmt, DETAILS)
            for n, fmt in enumerate(FORMATS, 1)
        ]


# ---------------------------------------------------------------- the checks

Row = dict[str, Any]


def problems(rows: Sequence[Row], wanted: Mapping[str, Any]) -> list[str]:
    """Each value of *wanted* that a row doesn't have, by title."""
    return [
        f"{r.get('title')}: {name}={r.get(name)!r}, want {value!r}"
        for r in rows
        for name, value in wanted.items()
        if r.get(name) != value
    ]


def outcome(name: str, found: Sequence[str], ok: str) -> Outcome:
    return Outcome(name, "FAIL" if found else "PASS", "; ".join(found[:4]) or ok)


def check_refusals(
    results: Sequence[Row],
    changed: Sequence[bool],
    wanted: Sequence[tuple[str, str | None, str | None]],
) -> Outcome:
    """H5: each row's (status, reason, field), and which files' bytes changed."""
    got = [(r["status"], r["reason"], r["field"]) for r in results]
    found = [f"row {i}: {g}, want {w}" for i, (g, w) in enumerate(zip(got, wanted))]
    found = [f for f, g, w in zip(found, got, wanted) if g != w]
    if len(got) != len(wanted):
        found.append(f"{len(got)} results for {len(wanted)} rows")
    for i, (touched, want) in enumerate(zip(changed, wanted)):
        if touched != (want[0] == "written"):
            found.append(f"row {i}: file {'changed' if touched else 'unchanged'}")
    return outcome(H5, found, "three refused, one written")


def check_upgrade(
    *,
    rows: Sequence[Row],
    wanted_rows: int,
    version: int,
    new_backups: int,
    review_status: str,
    touched_files: int,
    fills: Sequence[str],
    later_fills: Sequence[str],
) -> Outcome:
    found = problems(rows, DETAILS)
    if len(rows) != wanted_rows:
        found.append(f"{len(rows)} tracks, want {wanted_rows}")
    if version != 70:
        found.append(f"schema {version}")
    if new_backups != 1:
        found.append(f"{new_backups} new backups, want 1")
    if review_status != "open":
        found.append(f"the review is {review_status!r}")
    if touched_files:
        found.append(f"{touched_files} files changed")
    if not fills:
        found.append("nothing was filled")
    if later_fills:
        found.append("a later scan read the files again")
    line = fills[0][fills[0].index(FILL_LINE) :].strip() if fills else ""
    return outcome(H4, found, line)


# ---------------------------------------------------------------- the run


@contextmanager
def _tree(label: str, scratch: Path) -> Iterator[Path]:
    if label == "branch":
        yield REPO_ROOT
        return
    ref = MAIN_TREE if label == MAIN_TREE else "HEAD"
    with worktree(ref, scratch / "trees") as wt:
        for path, old, new in MUTANTS.get(label, []):
            target = wt / path
            text = target.read_text(encoding="utf-8")
            if text.count(old) != 1:  # a mutant that matched nothing proves nothing
                raise ValueError(f"{label}: {old!r} x{text.count(old)} in {path}")
            target.write_text(text.replace(old, new), encoding="utf-8")
        yield wt


def _bump(path: Path) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


class Library:
    """One scratch library, read over the API and straight from its DB."""

    def __init__(self, layout: ScratchLayout) -> None:
        self.layout = layout
        self.db = layout.state / "library.db"

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[Row]:
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, params)]
        finally:
            con.close()

    def rows(self, album: str) -> list[Row]:
        return self.query(
            "SELECT * FROM tracks WHERE album = ? ORDER BY track_number", (album,)
        )

    def sources(self, album: str) -> dict[tuple[int, str], str]:
        return {
            (r["track_number"], r["field"]): r["source"]
            for r in self.query(
                "SELECT t.track_number, s.field, s.source FROM track_tag_sources s"
                " JOIN tracks t ON t.id = s.track_id WHERE t.album = ?",
                (album,),
            )
        }

    def scanned_mtimes(self) -> dict[str, float]:
        return {
            r["uri"]: r["file_mtime"]
            for r in self.query("SELECT uri, file_mtime FROM track_sources")
        }

    def rescan(self, daemon: IsolatedDaemon, files: Sequence[Path]) -> None:
        """Bump every mtime, scan, and prove that the scan read each file again."""
        for path in files:
            _bump(path)
        daemon.api.post("/api/v1/library/scan")
        stored = self.scanned_mtimes()
        late = [p.name for p in files if stored.get(str(p)) != p.stat().st_mtime]
        if late:
            raise RuntimeError(f"not measured: the scan didn't re-read {late}")

    @staticmethod
    def tracks(
        daemon: IsolatedDaemon, album: str, *, versions: bool = False
    ) -> list[Row]:
        query = {"album_artist": ARTIST, "album": album}
        if versions:
            query["versions"] = "true"
        rows = daemon.api.get(f"/api/v1/tracks?{urllib.parse.urlencode(query)}")
        return sorted(rows, key=lambda r: int(r["track_number"]))


def _batch(daemon: IsolatedDaemon, edits: Sequence[Row]) -> list[Row]:
    reply = daemon.api.post("/api/v1/tracks/batch-tags", {"tracks": list(edits)})
    return list(reply["results"])


def _edit(track: Row, **fields: Any) -> Row:
    return {
        "track_id": track["id"],
        "file_version": track["file_version"],
        "fields": fields,
    }


class TreeRun:
    def __init__(self, code: Path, scratch: Path) -> None:
        self.code = code
        self.scratch = scratch
        self.sources = Sources(scratch / "blank")

    def run(self, report: Callable[[Outcome], None]) -> list[Outcome]:
        out: list[Outcome] = []

        def measure(name: str, check: Callable[[], Outcome]) -> None:
            try:
                result = check()
            except Exception as exc:  # noqa: BLE001 - a check that can't run fails
                result = Outcome(name, "FAIL", f"{type(exc).__name__}: {exc}")
            out.append(result)
            report(result)

        layout = ScratchLayout(self.scratch / "run").create()
        lib = Library(layout)
        files = self.sources.formats(layout.library)
        plain = [
            self.sources.track(layout.library, "Plain", n, "mp3", {"track_total": 4})
            for n in range(1, 5)
        ]
        with IsolatedDaemon(layout, code_dir=self.code) as daemon:
            daemon.api.post("/api/v1/library/scan")
            measure(H1, lambda: self.scan(daemon, lib))
            measure(H2, lambda: self.rescan(daemon, lib, files))
            measure(H3, lambda: self.edit(daemon, lib, files))
            measure(H5, lambda: self.refuse(daemon, plain))
        measure(H4, self.upgrade)
        return sorted(out, key=lambda o: CHECKS.index(o.name))

    def scan(self, daemon: IsolatedDaemon, lib: Library) -> Outcome:
        listed = lib.tracks(daemon, "Formats")
        stored = lib.rows("Formats")
        found = problems(listed, DETAILS) + problems(stored, DETAILS)
        if len(listed) != len(FORMATS) or len(stored) != len(FORMATS):
            found.append(f"{len(listed)} tracks listed, {len(stored)} stored")
        own = {f for _n, f in lib.sources("Formats") if f in DETAILS}
        if own:
            found.append(f"a plain scan recorded sources for {sorted(own)}")
        return outcome(H1, found, f"{len(DETAILS)} fields x {len(listed)} formats")

    def rescan(
        self, daemon: IsolatedDaemon, lib: Library, files: Sequence[Path]
    ) -> Outcome:
        before = (lib.rows("Formats"), lib.sources("Formats"))
        lib.rescan(daemon, files)
        after = (lib.rows("Formats"), lib.sources("Formats"))
        found = [] if before == after else ["new mtimes alone changed the library"]
        outside = {"composer": "Outside Writer", "track_total": 7}
        for number, path in enumerate(files, 1):
            write_plain(path, number, outside)
        lib.rescan(daemon, files)
        found += problems(lib.tracks(daemon, "Formats"), {**DETAILS, **outside})
        return outcome(H2, found, "mtimes change nothing, an outside edit lands")

    def edit(
        self, daemon: IsolatedDaemon, lib: Library, files: Sequence[Path]
    ) -> Outcome:
        tracks = lib.tracks(daemon, "Formats", versions=True)
        results = _batch(daemon, [_edit(t, **EDITS) for t in tracks])
        found = [
            f"{r['track_id']}: {r['status']} {r['reason']} {r['field']}"
            for r in results
            if r["status"] != "written"
        ]
        found += problems([{"title": p.name, **read_plain(p)} for p in files], EDITS)

        def recorded(when: str) -> list[str]:
            have = lib.sources("Formats")
            return [
                f"{when}: track {n} {f} is {have.get((n, f), 'import')}"
                for n in range(1, len(files) + 1)
                for f in EDITS
                if have.get((n, f)) != "user"
            ]

        found += recorded("after the edit")
        lib.rescan(daemon, files)
        found += problems(lib.tracks(daemon, "Formats"), EDITS)
        found += recorded("after a rescan")
        return outcome(H3, found, f"{len(EDITS)} fields x {len(files)} formats, user")

    def refuse(self, daemon: IsolatedDaemon, files: Sequence[Path]) -> Outcome:
        bad_id, low_total, stale, good = Library.tracks(daemon, "Plain", versions=True)
        # Row 2's number is 2 of 4: a total of 1 is below it.
        _bump(files[2])
        before = [p.read_bytes() for p in files]
        results = _batch(
            daemon,
            [
                _edit(bad_id, mb_recording_id="not-a-uuid", composer="X"),
                _edit(low_total, track_total=1, composer="X"),
                _edit(stale, composer="X"),
                _edit(good, composer="X"),
            ],
        )
        changed = [p.read_bytes() != b for p, b in zip(files, before)]
        return check_refusals(
            results,
            changed,
            [
                ("failed", "invalid_value", "mb_recording_id"),
                ("failed", "number_exceeds_total", "track_total"),
                ("failed", "stale_file", None),
                ("written", None, None),
            ],
        )

    def upgrade(self) -> Outcome:
        layout = ScratchLayout(self.scratch / "upgrade").create()
        lib = Library(layout)
        files = self.sources.formats(layout.library)
        reviewed = [
            self.sources.track(layout.library, "Reviewed", n, "mp3", DETAILS)
            for n in (1, 2)
        ]
        bulk = [
            self.sources.track(layout.library, "Bulk", n, "mp3", DETAILS)
            for n in range(1, BULK + 1)
        ]
        everything = [*files, *reviewed, *bulk]
        with worktree(MAIN_TREE, self.scratch / "base") as base:
            with IsolatedDaemon(layout, code_dir=base) as daemon:
                daemon.api.post("/api/v1/library/scan")
                ids = [int(t["id"]) for t in lib.tracks(daemon, "Reviewed")]
                spec = review_spec("Reviewed", "fix_and_flag", ["year_conflict"])
                seed = self.scratch / "reviews.json"
                seed.write_text(json.dumps([{**spec, "track_ids": ids}]))
                subprocess.run(
                    [sys.executable, str(SEED_CHILD), str(lib.db), str(seed)],
                    env=daemon.env,
                    cwd=base,
                    check=True,
                    timeout=120,
                )
        status = "SELECT status FROM curation_reviews"
        if (
            len(ids) != 2
            or lib.query("SELECT version FROM schema_version") != [{"version": 69}]
            or lib.query(status) != [{"status": "open"}]
        ):
            return Outcome(H4, "FAIL", "not measured: main built no v69 with a review")
        before = [(p.stat().st_mtime_ns, p.stat().st_size) for p in everything]
        backups = len(list(layout.state.glob("library.db.bak-*")))
        with IsolatedDaemon(layout, code_dir=self.code) as daemon:
            # The start-up scan and this one may overlap, as any two scans can,
            # and then both fill. What counts is that a scan after them doesn't.
            daemon.api.post("/api/v1/library/scan")
            time.sleep(5.0)
            fills = [x for x in daemon.log.lines_since(0) if FILL_LINE in x]
            mark = daemon.log.mark()
            daemon.api.post("/api/v1/library/scan")
            time.sleep(1.0)
            later = [x for x in daemon.log.lines_since(mark) if FILL_LINE in x]
            rows = [r for a in ("Formats", "Reviewed", "Bulk") for r in lib.rows(a)]
        after = [(p.stat().st_mtime_ns, p.stat().st_size) for p in everything]
        wanted_rows = len(everything)
        return check_upgrade(
            rows=rows,
            wanted_rows=wanted_rows,
            version=int(lib.query("SELECT version FROM schema_version")[0]["version"]),
            new_backups=len(list(layout.state.glob("library.db.bak-*"))) - backups,
            review_status=str(lib.query(status)[0]["status"]),
            touched_files=sum(a != b for a, b in zip(before, after)),
            fills=fills,
            later_fills=later,
        )


def run_label(label: str, scratch: Path) -> list[Outcome]:
    print(f"[{label}] starting", flush=True)

    def report(o: Outcome) -> None:
        print(f"  [{label}] {o.result:4}  {o.name}: {o.detail}", flush=True)

    with _tree(label, scratch) as code:
        return TreeRun(code, scratch / label.replace("/", "-")).run(report)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--tree", choices=sorted(EXPECTED_FAILURES))
    group.add_argument("--controls", action="store_true")
    ap.add_argument("--scratch", type=Path, default=None)
    args = ap.parse_args(argv)
    scratch = (
        args.scratch or Path(tempfile.mkdtemp(prefix="kamp-850-tags-"))
    ).resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    print(f"scratch: {scratch} (kept)", flush=True)
    labels = list(EXPECTED_FAILURES) if args.controls else [args.tree]
    results = {label: run_label(label, scratch) for label in labels}
    (scratch / "results.json").write_text(
        json.dumps({k: [o.__dict__ for o in v] for k, v in results.items()}, indent=1),
        encoding="utf-8",
    )
    if not args.controls:
        failed = {o.name for o in results[args.tree] if not o.passed}
        expected = EXPECTED_FAILURES[args.tree]
        print(f"[{args.tree}] failed {sorted(failed)}, expected {sorted(expected)}")
        return 0 if failed == expected else 1
    check_controls(results, EXPECTED_FAILURES, expected_names=CHECKS)
    print("KAMP-850 harness: every tree failed exactly what it must")
    return 0


if __name__ == "__main__":
    sys.exit(main())
