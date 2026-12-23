"""Re-check tags: repair albums already in the library (KAMP-838).

The import pipeline repairs each album's tags locally before MusicBrainz
(KAMP-836). Albums imported before that, or tagged by hand since, can still
show up split in a player. Re-check runs the same normaliser and writer over
albums already in the library: a preview lists every proposed change (old
-> new, per file and field), what Kamp refused to guess and what it skipped;
nothing is written until the caller applies the exact preview it was shown.

Local only: no MusicBrainz request on any path (KAMP-842 owns that).

Pure apart from reading and writing the unit's own files: no DB, no network,
no musicbrainzngs. The caller (the daemon's spawn worker, the CLI) builds
:class:`LibraryTrackRow` s from the DB and hands them to :func:`build_units`.

**Units.** A library album is not a watch item. The mover renders each
file's folder from its own tags, so a year split is one DB album in two
``{year} - {album}`` folders, and an album-artist split is two DB albums,
usually in two artist folders (the default template), which Re-check does
not join. A unit is a connected group of DB albums and the folders that hold
their files; a "Disc N" folder counts as its parent (KAMP-837's rule). Every
audio file in those folders joins the unit, indexed or not, so a file the
scanner never indexed (KAMP-798) is read and, if unreadable, blocks the unit.

**Refusals on top of the import rules.** One DB album can be two real
releases with the same name (an original and a remaster, self-titled
albums) in two folders, and the year rule would flatten one onto the other.
So a unit spread over several folders is refused when the folders share a
track position, or when a track has no number to check. A blank or
"Unknown Album" album is refused outright: the template files unrelated
singles there.
"""

from __future__ import annotations

import hashlib
import json
import os
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Mapping, Sequence

from .album_normalizer import (
    DUPLICATE_AUDIO_COPIES,
    DUPLICATE_TRACK_NUMBERS,
    MISSING_ARTIST_OR_ALBUM,
    TagPatch,
    apply_patches,
    assess_album,
    folder_disc,
    junk_path,
    patches_for_import,
)
from .album_tags import TrackTags
from .tag_reader import AUDIO_SUFFIXES, read_album_tags
from .tag_writer import apply_patches_to_files, plan_track_fields

#: A unit spread over more folders than this is skipped: a real album rarely
#: sits in more than a few, and a large group means unrelated albums share
#: folders (a flat folder of singles), which no album rule should touch.
MAX_UNIT_DIRS = 4
#: The same for files: a 300-file unit is a box set at most, and reading
#: every file of a larger one would stall a preview.
MAX_UNIT_FILES = 300

# Unit-level skip codes (internal identifiers; REASONS has the user strings).
SKIP_BANDCAMP = "bandcamp"
SKIP_DEFERRED = "deferred"
SKIP_MISSING_FILES = "missing_files"
SKIP_UNREADABLE = "unreadable"
SKIP_TOO_BIG = "too_big"
SKIP_UNKNOWN_ALBUM = "unknown_album"
SKIP_SEVERAL_ALBUMS = "several_albums"
SKIP_NO_TRACK_NUMBERS = "no_track_numbers"
#: A file left alone at apply time because it is playing or queued next.
FILE_PLAYING = "playing"
#: A total asked for with no number to attach it to (never invented).
FIELD_UNSATISFIABLE = "unsatisfiable"

#: Every code a user can see, as the words they see. The first three follow
#: the epic's wording; the rest are drafts flagged for review in the PR.
REASONS: Mapping[str, str] = {
    "no_track_numbers": "No track numbers",
    "filename_numbers_ambiguous": "No track numbers",
    "year_conflict": "Tracks disagree on year",
    "missing_artist_or_album": "Missing artist or album title",
    "no_dominant_value": "Tracks disagree on album",
    "would_merge_two_albums": "Looks like more than one album",
    "duplicate_track_numbers": "Duplicate track numbers",
    "duplicate_audio_copies": "Duplicate copies of tracks",
    "disc_assignment_unknown": "Disc numbers unclear",
    "track_total_contradicts_numbers": "Track total doesn't match the numbers",
    "album_artist_mirrors_track_artist": "Each track names its own album artist",
    "unknown_tracks_present": "Some files could not be read",
    SKIP_BANDCAMP: "Bought on Bandcamp: Kamp keeps its tags",
    SKIP_DEFERRED: "A tag edit is still waiting to finish",
    SKIP_MISSING_FILES: "Some files are missing",
    SKIP_UNREADABLE: "Some files could not be read",
    SKIP_TOO_BIG: "Too many folders or files to check as one album",
    SKIP_UNKNOWN_ALBUM: "Missing artist or album title",
    SKIP_SEVERAL_ALBUMS: "Looks like more than one album",
    FILE_PLAYING: "Playing now",
    FIELD_UNSATISFIABLE: "No number to attach it to",
}

#: Refusals that, for Re-check, also mean "maybe more than one album here":
#: the import rule's signs plus duplicates, so a library folder holding two
#: copies of a release never has its year flattened (review F2).
_EXTRA_SEVERAL_ALBUMS_SIGNS = frozenset(
    {DUPLICATE_TRACK_NUMBERS, DUPLICATE_AUDIO_COPIES}
)
_UNKNOWN_ALBUM_NAMES = frozenset({"", "unknown album"})

Status = Literal["applied", "stale", "skipped"]


def reason_text(code: str) -> str:
    """The user-facing words for *code* (the code itself if it has none)."""
    return REASONS.get(code, code)


# ---------------------------------------------------------------- rows, units


@dataclass(frozen=True)
class LibraryTrackRow:
    """One local file the library knows, as the caller read it from the DB.

    *bandcamp* is any provenance sign the DB holds (a ``sale_item_id`` on the
    album or the file source, a stream source on the track); *deferred* is a
    pending deferred tag op. Either keeps the whole unit untouched.
    """

    track_id: int
    album_id: int | None
    album_artist: str
    album: str
    path: str
    bandcamp: bool = False
    deferred: bool = False


@dataclass(frozen=True)
class RecheckUnit:
    """A group of DB albums and the folders that hold their files.

    *root* is the common parent of its folders; *files* are POSIX paths
    relative to it (the normaliser's ``rel_path``). Plain values only, so a
    unit crosses the spawn-worker boundary as is.
    """

    root: str
    files: tuple[str, ...]
    albums: tuple[tuple[str, str], ...]
    folders: int = 1
    skip: str = ""

    def holds(self, album_artist: str, album: str) -> bool:
        key = (album_artist.casefold(), album.casefold())
        return any((a.casefold(), b.casefold()) == key for a, b in self.albums)


def _name_key(path: str) -> str:
    """How two spellings of one path compare: NFC (APFS keeps NFD names as
    created) and the OS's case rule (``normcase`` folds case on Windows)."""
    return os.path.normcase(unicodedata.normalize("NFC", path))


def _is_debris(path: str) -> bool:
    """AppleDouble ``._x.mp3`` files, dot-files and ``__MACOSX`` folders."""
    p = Path(path)
    return p.name.startswith(".") or "__MACOSX" in p.parts


def _dir_key(directory: str) -> str:
    """The album folder a directory belongs to: "Disc 2" counts as its parent."""
    parent, leaf = os.path.split(directory)
    return parent if leaf and folder_disc(leaf) is not None else directory


class _Groups:
    """Union-find over album and folder nodes."""

    def __init__(self) -> None:
        self.parent: dict[tuple[str, Any], tuple[str, Any]] = {}

    def find(self, node: tuple[str, Any]) -> tuple[str, Any]:
        self.parent.setdefault(node, node)
        while self.parent[node] != node:
            self.parent[node] = self.parent[self.parent[node]]
            node = self.parent[node]
        return node

    def union(self, a: tuple[str, Any], b: tuple[str, Any]) -> None:
        self.parent[self.find(a)] = self.find(b)


def build_units(
    rows: Iterable[LibraryTrackRow],
    *,
    list_dir: Callable[[str], list[str]] = os.listdir,
) -> list[RecheckUnit]:
    """Group the library's local files into units, sorted by root.

    Reads directory listings only (no tags), so it is cheap for the whole
    library. A file without an album row joins only through its folder.
    """
    rows = [r for r in rows if not _is_debris(r.path)]
    groups = _Groups()
    by_dir: dict[str, list[LibraryTrackRow]] = defaultdict(list)
    for row in rows:
        directory = os.path.dirname(row.path)
        by_dir[directory].append(row)
        if row.album_id is not None:
            groups.union(("a", row.album_id), ("d", _dir_key(directory)))

    components: dict[tuple[str, Any], set[str]] = defaultdict(set)
    for node in list(groups.parent):
        if node[0] == "d":
            components[groups.find(node)].add(node[1])

    units = []
    for dir_keys in components.values():
        directories = sorted(d for d in by_dir if _dir_key(d) in dir_keys)
        members = [r for d in directories for r in by_dir[d]]
        files: dict[str, str] = {_name_key(r.path): r.path for r in members}
        for directory in directories:
            try:
                names = list_dir(directory)
            except OSError:
                continue  # a vanished folder: plan_unit reports missing files
            for name in names:
                path = os.path.join(directory, name)
                if (
                    not _is_debris(path)
                    and os.path.splitext(name)[1].lower() in AUDIO_SUFFIXES
                    and os.path.isfile(path)
                ):
                    # The on-disk spelling wins: it is the one that opens.
                    files[_name_key(path)] = path
        root = os.path.commonpath(sorted(dir_keys))
        albums = sorted(
            {(r.album_artist, r.album) for r in members if r.album_id is not None}
        )
        units.append(
            RecheckUnit(
                root=root,
                files=tuple(
                    sorted(
                        Path(os.path.relpath(p, root)).as_posix()
                        for p in files.values()
                    )
                ),
                albums=tuple(albums),
                folders=len(dir_keys),
                skip=_unit_skip(members, albums, len(dir_keys), len(files)),
            )
        )
    return sorted(units, key=lambda u: u.root)


def _unit_skip(
    members: Sequence[LibraryTrackRow],
    albums: Sequence[tuple[str, str]],
    folders: int,
    files: int,
) -> str:
    if any(r.bandcamp for r in members):
        return SKIP_BANDCAMP
    if any(r.deferred for r in members):
        return SKIP_DEFERRED
    if any(album.strip().casefold() in _UNKNOWN_ALBUM_NAMES for _, album in albums):
        return SKIP_UNKNOWN_ALBUM
    if folders > MAX_UNIT_DIRS or files > MAX_UNIT_FILES:
        return SKIP_TOO_BIG
    return ""


def unit_for_album(
    units: Iterable[RecheckUnit], album_artist: str, album: str
) -> RecheckUnit | None:
    """The unit holding the DB album (album artist, album), matched NOCASE."""
    return next((u for u in units if u.holds(album_artist, album)), None)


# ---------------------------------------------------------------- plan


@dataclass(frozen=True)
class RecheckPlan:
    """What :func:`apply_unit` would write for one unit, and why not more.

    *changes* holds only patches the writer would really make (a field that
    already reads right is not listed). *token* names the files' sizes and
    mtimes and the planned writes: apply refuses a plan it no longer matches.
    """

    unit: RecheckUnit
    skip: str = ""
    changes: tuple[TagPatch, ...] = ()
    unsatisfiable: tuple[tuple[str, str], ...] = ()
    refused: tuple[tuple[str, str | None], ...] = ()
    album_after: tuple[str, str] | None = None
    token: str = ""

    @property
    def files_changed(self) -> int:
        return len({p.rel_path for p in self.changes})


def _split_guard(tracks: Sequence[TrackTags]) -> str:
    """Why a unit spread over several folders must not be joined, or "".

    Two folders that both hold a track on one (disc, track) position are two
    releases, not one album split by year. A track with no number can't be
    checked, so the unit is refused rather than guessed.
    """
    seen: dict[tuple[int, int], set[str]] = defaultdict(set)
    for t in tracks:
        if not t.track_number:
            return SKIP_NO_TRACK_NUMBERS
        folder = _dir_key(os.path.dirname(t.rel_path))
        seen[(t.disc_number or 1, t.track_number)].add(folder)
    return SKIP_SEVERAL_ALBUMS if any(len(f) > 1 for f in seen.values()) else ""


def _token(root: Path, files: Sequence[str], changes: Sequence[TagPatch]) -> str:
    stats = []
    for rel in files:
        st = (root / rel).stat()
        stats.append([rel, st.st_size, st.st_mtime_ns])
    planned = [[p.rel_path, p.field, p.new] for p in changes]
    blob = json.dumps([stats, planned], sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _album_after(tracks: Sequence[TrackTags]) -> tuple[str, str] | None:
    """The album the scanner will file most of these tracks under."""
    keys = Counter((t.album_artist or t.artist, t.album) for t in tracks)
    return min(keys.items(), key=lambda kv: (-kv[1], kv[0]))[0] if keys else None


def plan_unit(unit: RecheckUnit) -> RecheckPlan:
    """Read the unit's files and plan its repair. Writes nothing."""
    if unit.skip:
        return RecheckPlan(unit=unit, skip=unit.skip)
    root = Path(unit.root)
    paths = [root / rel for rel in unit.files]
    if not paths or any(not p.is_file() for p in paths):
        return RecheckPlan(unit=unit, skip=SKIP_MISSING_FILES)
    tracks = read_album_tags(root, paths)
    if any(not t.read_ok for t in tracks):
        return RecheckPlan(unit=unit, skip=SKIP_UNREADABLE)
    if unit.folders > 1:
        guard = _split_guard(tracks)
        if guard:
            return RecheckPlan(unit=unit, skip=guard)
    result = assess_album(tracks)
    if result.exempt:
        return RecheckPlan(unit=unit, skip=SKIP_BANDCAMP)
    refused = tuple((u.code, u.field) for u in result.undecidable)
    dominant = result.field_stats.get("album")
    if (MISSING_ARTIST_OR_ALBUM, "album") in refused or (
        dominant is not None
        and dominant.dominant.strip().casefold() in _UNKNOWN_ALBUM_NAMES
    ):
        return RecheckPlan(unit=unit, skip=SKIP_UNKNOWN_ALBUM, refused=refused)

    patches = patches_for_import(result, file_count=len(tracks))
    if any(code in _EXTRA_SEVERAL_ALBUMS_SIGNS for code, _ in refused):
        patches = tuple(p for p in patches if p.field != "date")

    by_file: dict[str, dict[str, Any]] = defaultdict(dict)
    for p in patches:
        by_file[p.rel_path][p.field] = p.new
    current = {t.rel_path: t for t in tracks}
    written: set[tuple[str, str]] = set()
    unsatisfiable: list[tuple[str, str]] = []
    for rel, fields in by_file.items():
        planned = plan_track_fields(current[rel], fields)
        written.update((rel, f) for f in planned.written)
        unsatisfiable.extend((rel, f) for f in planned.unsatisfiable)
    changes = tuple(p for p in patches if (p.rel_path, p.field) in written)
    return RecheckPlan(
        unit=unit,
        changes=changes,
        unsatisfiable=tuple(sorted(unsatisfiable)),
        refused=refused,
        album_after=_album_after(apply_patches(tracks, changes)),
        token=_token(root, unit.files, changes),
    )


# ---------------------------------------------------------------- apply


@dataclass(frozen=True)
class RecheckResult:
    """What one apply did: per-file writes, failures and files left alone."""

    plan: RecheckPlan
    status: Status
    written: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    failed: Mapping[str, str] = field(default_factory=dict)
    skipped_files: Mapping[str, str] = field(default_factory=dict)

    @property
    def written_paths(self) -> list[Path]:
        root = Path(self.plan.unit.root)
        return [root / rel for rel in sorted(self.written)]


def apply_unit(
    unit: RecheckUnit,
    *,
    expected_token: str,
    locked_paths: Iterable[str] = (),
) -> RecheckResult:
    """Write the plan the caller previewed, file by file.

    The unit is planned again and written only if the plan still matches
    *expected_token*: a file touched or a rule changed since the preview
    means the user would get writes they never saw (status ``stale``).
    Files in *locked_paths* (playing, queued next) are left alone and
    reported. A file that fails is reported and the rest are still written.
    """
    plan = plan_unit(unit)
    if plan.skip:
        return RecheckResult(plan=plan, status="skipped")
    if plan.token != expected_token:
        return RecheckResult(plan=plan, status="stale")
    root = Path(unit.root)
    locked = {_name_key(str(Path(p))) for p in locked_paths}
    skipped = {
        p.rel_path: FILE_PLAYING
        for p in plan.changes
        if _name_key(str(root / p.rel_path)) in locked
    }
    report = apply_patches_to_files(
        root, [p for p in plan.changes if p.rel_path not in skipped]
    )
    return RecheckResult(
        plan=plan,
        status="applied",
        written={rel: r.written for rel, r in report.results.items() if r.written},
        failed=dict(report.failed),
        skipped_files=skipped,
    )


# ---------------------------------------------------------------- JSON


def _plan_json(plan: RecheckPlan) -> dict[str, Any]:
    changes: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in plan.changes:
        changes[p.rel_path].append({"field": p.field, "old": p.old, "new": p.new})
    not_changed: dict[str, list[dict[str, str]]] = defaultdict(list)
    for rel, name in plan.unsatisfiable:
        not_changed[rel].append(
            {"field": name, "reason": reason_text(FIELD_UNSATISFIABLE)}
        )
    refused: dict[str, dict[str, Any]] = {}
    for code, field_name in plan.refused:
        text = reason_text(code)
        refused.setdefault(text, {"code": code, "field": field_name, "reason": text})
    return {
        "root": plan.unit.root,
        "albums": [{"album_artist": a, "album": b} for a, b in plan.unit.albums],
        "skip": plan.skip or None,
        "skip_reason": reason_text(plan.skip) if plan.skip else None,
        "files": [
            {
                "path": rel,
                "changes": changes.get(rel, []),
                "not_changed": not_changed.get(rel, []),
            }
            for rel in plan.unit.files
            if rel in changes or rel in not_changed
        ],
        "file_count": len(plan.unit.files),
        "change_count": len(plan.changes),
        "refused": list(refused.values()),
        "album_after": (
            {"album_artist": plan.album_after[0], "album": plan.album_after[1]}
            if plan.album_after
            else None
        ),
        "token": plan.token,
    }


def to_json(obj: RecheckPlan | RecheckResult) -> dict[str, Any]:
    """The one JSON shape the API and the CLI share."""
    if isinstance(obj, RecheckPlan):
        return _plan_json(obj)
    out = _plan_json(obj.plan)
    out["status"] = obj.status
    out["written"] = [
        {"path": rel, "fields": list(fields)}
        for rel, fields in sorted(obj.written.items())
    ]
    out["failed"] = [
        {"path": rel, "error": err} for rel, err in sorted(obj.failed.items())
    ]
    out["skipped"] = [
        {"path": rel, "reason": reason_text(code)}
        for rel, code in sorted(obj.skipped_files.items())
    ]
    return out
