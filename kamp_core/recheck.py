"""Re-check tags: repair albums already in the library (KAMP-838).

The import pipeline repairs each album's tags locally before MusicBrainz
(KAMP-836). Albums imported before that, or tagged by hand since, can still
show up split in a player. Re-check runs the same normaliser and writer over
albums already in the library: a preview lists every proposed change (old
-> new, per file and field), what Kamp refused to guess and what it skipped;
nothing is written until the caller applies the exact preview it was shown.

**Decided by evidence (KAMP-863).** Given a :class:`RecheckLookup` (the
daemon's preview child asks MusicBrainz), :func:`plan_unit` decides like an
import (``album_evidence.decide``): auto-fix, fix and flag, or hold, with
the reasons, and plans the MusicBrainz writes alongside the local repair.
Without one (``kamp recheck --local-only``, the tag-compare stage) it is the
KAMP-838 local plan, unchanged. Provenance is not passed to ``decide``: the
user decided (2026-12-30) that Re-check may overwrite fields they edited,
and the caller marks those changes instead.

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

import dataclasses
import hashlib
import json
import os
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Mapping, Sequence

from . import album_evidence as ae
from . import curation_review as cr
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
from .curation_proposal import column_changes
from .recheck_lookup_types import RecheckLookup
from .tag_reader import AUDIO_SUFFIXES, read_album_tags
from .tag_writer import plan_track_fields

#: Outcomes whose apply records a review row (KAMP-863).
REVIEW_OUTCOMES = frozenset({"fix_and_flag", "hold"})

#: The MusicBrainz fields Re-check writes: exactly the ones undo restores
#: (``curation_review.UNDOABLE_FIELDS``), by their evidence names. Unlike an
#: import it writes no original date, release-group MBID, totals or
#: compilation flag (none is a ``tracks`` column), so a Re-check's every
#: MusicBrainz write can be undone through the Review API.
MB_FIELDS: tuple[str, ...] = tuple(
    name for name, column in ae.PROVENANCE_FIELD.items() if column in cr.UNDOABLE_FIELDS
)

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
    #: The DB track id of each of *files*, by position; None for a file the
    #: scanner never indexed (KAMP-863: provenance marks and review members).
    track_ids: tuple[int | None, ...] = ()

    def holds(self, album_artist: str, album: str) -> bool:
        key = (album_artist.casefold(), album.casefold())
        return any((a.casefold(), b.casefold()) == key for a, b in self.albums)

    def track_id_of(self, rel: str) -> int | None:
        """The track id of the file at *rel*, or None when it has none."""
        try:
            return self.track_ids[self.files.index(rel)]
        except (ValueError, IndexError):
            return None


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
        # Keyed like *files*, so the on-disk spelling that replaces a DB
        # spelling below keeps its track id (KAMP-863).
        ids: dict[str, int] = {_name_key(r.path): r.track_id for r in members}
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
        ordered = sorted(
            (Path(os.path.relpath(p, root)).as_posix(), ids.get(key))
            for key, p in files.items()
        )
        units.append(
            RecheckUnit(
                root=root,
                files=tuple(rel for rel, _ in ordered),
                albums=tuple(albums),
                folders=len(dir_keys),
                skip=_unit_skip(members, albums, len(dir_keys), len(files)),
                track_ids=tuple(tid for _, tid in ordered),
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
    #: KAMP-863: the lookup this plan was decided with (None: local only,
    #: the KAMP-838 plan), the evidence and the decision, and the
    #: MusicBrainz writes. *changes* then holds only the local patches
    #: MusicBrainz does not overwrite, so the two never name one field.
    lookup: RecheckLookup | None = None
    evidence: "ae.AlbumEvidence | None" = None
    decision: "ae.AlbumDecision | None" = None
    mb_changes: tuple[MbChange, ...] = ()

    @property
    def files_changed(self) -> int:
        return len(
            {p.rel_path for p in self.changes} | {c.rel_path for c in self.mb_changes}
        )

    @property
    def outcome(self) -> str | None:
        return self.decision.outcome if self.decision is not None else None

    @property
    def creates_review(self) -> bool:
        """A flagged or held album gets a review row when it is applied,
        whether or not anything is written (KAMP-863 review F1)."""
        return self.outcome in REVIEW_OUTCOMES


@dataclass(frozen=True)
class MbChange:
    """One MusicBrainz value Re-check writes (KAMP-863).

    *field* is the evidence name (``TrackTags``'s, as a local patch's);
    *old* is what the scanner reads now, *new* MusicBrainz's value.
    """

    rel_path: str
    field: str
    old: Any
    new: Any

    @property
    def column(self) -> str:
        """The ``tracks`` column it writes (KAMP-840's provenance name)."""
        return ae.PROVENANCE_FIELD[self.field]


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


def _token(
    root: Path,
    files: Sequence[str],
    changes: Sequence[TagPatch],
    *,
    extra: list[Any] | None = None,
) -> str:
    """sha256 over the files' state and the plan.

    *extra* (KAMP-863: the MusicBrainz writes, the outcome, the reasons and
    the release) is left out of a local-only plan, so its token is the
    KAMP-838 one byte for byte.
    """
    stats = []
    for rel in files:
        st = (root / rel).stat()
        stats.append([rel, st.st_size, st.st_mtime_ns])
    planned = [[p.rel_path, p.field, p.new] for p in changes]
    parts: list[Any] = [stats, planned]
    if extra is not None:
        parts.append(extra)
    blob = json.dumps(parts, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _album_after(tracks: Sequence[TrackTags]) -> tuple[str, str] | None:
    """The album the scanner will file most of these tracks under."""
    keys = Counter((t.album_artist or t.artist, t.album) for t in tracks)
    return min(keys.items(), key=lambda kv: (-kv[1], kv[0]))[0] if keys else None


def plan_unit(unit: RecheckUnit, lookup: RecheckLookup | None = None) -> RecheckPlan:
    """Read the unit's files and plan its repair. Writes nothing.

    With *lookup* (KAMP-863) the plan is decided by evidence and carries
    the MusicBrainz writes; without one it is the KAMP-838 local plan.
    """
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
    if lookup is None:
        return RecheckPlan(
            unit=unit,
            changes=changes,
            unsatisfiable=tuple(sorted(unsatisfiable)),
            refused=refused,
            album_after=_album_after(apply_patches(tracks, changes)),
            token=_token(root, unit.files, changes),
        )

    evidence = ae.build_album_evidence(
        tracks,
        lookup.ranking,
        release=lookup.release,
        source=lookup.source,
        lookup=lookup.lookup,
        pairing=lookup.pairing,
        normalization=result,
    )
    decision = ae.decide(evidence)
    mb_changes, overwritten = _mb_changes(root, decision, lookup)
    # MusicBrainz wins a field it has a value for, even one it finds
    # already right: the local patch would only move the file away from it.
    local = tuple(p for p in changes if (p.rel_path, p.field) not in overwritten)
    after = _with_mb(apply_patches(tracks, local), mb_changes)
    return RecheckPlan(
        unit=unit,
        changes=local,
        unsatisfiable=tuple(sorted(unsatisfiable)),
        refused=refused,
        album_after=_album_after(after),
        token=_token(
            root,
            unit.files,
            local,
            extra=[
                [[c.rel_path, c.field, c.new] for c in mb_changes],
                decision.outcome,
                [r.value for r in decision.reasons],
                lookup.release_mbid,
                lookup.lookup,
            ],
        ),
        lookup=lookup,
        evidence=evidence,
        decision=decision,
        mb_changes=mb_changes,
    )


def _mb_changes(
    root: Path, decision: "ae.AlbumDecision", lookup: RecheckLookup
) -> tuple[tuple[MbChange, ...], set[tuple[str, str]]]:
    """(the MusicBrainz writes, every (rel, field) MusicBrainz has a value for).

    Compared with each file as the scanner reads it (DB form), by the same
    rule the Review API proposes with (``curation_proposal.column_changes``),
    so what a Re-check writes is exactly what an accept would. A hold's
    decision carries no MusicBrainz value (``AlbumDecision`` refuses one), so
    a held album gets no MusicBrainz write.
    """
    release = lookup.release
    if release is None or not decision.mb_values:
        return (), set()
    # The scanner's own read, at call time: library imports this module.
    from .library import read_indexable_track  # noqa: PLC0415

    current: dict[str, Any] = {}
    out: list[MbChange] = []
    claimed: set[tuple[str, str]] = set()
    for (rel, name), value in sorted(decision.mb_values.items()):
        if name not in MB_FIELDS:
            continue
        claimed.add((rel, name))
        if rel not in current:
            current[rel] = read_indexable_track(root / rel)
        track = current[rel]
        if track is None:
            continue
        old = getattr(track, ae.PROVENANCE_FIELD[name])
        if column_changes(release, ae.PROVENANCE_FIELD[name], old, value):
            out.append(MbChange(rel_path=rel, field=name, old=old, new=value))
    return tuple(out), claimed


def _with_mb(
    tracks: Sequence[TrackTags], mb_changes: Sequence[MbChange]
) -> list[TrackTags]:
    """*tracks* with the album-level MusicBrainz writes, for ``album_after``."""
    by_file: dict[str, dict[str, Any]] = defaultdict(dict)
    for c in mb_changes:
        if c.field in ("album", "album_artist", "artist"):
            by_file[c.rel_path][c.field] = c.new
    return [dataclasses.replace(t, **by_file.get(t.rel_path, {})) for t in tracks]


# ---------------------------------------------------------------- apply


@dataclass(frozen=True)
class RecheckResult:
    """What one apply did: per-file writes, failures and files left alone.

    *written* names each file's written fields (local patch names and
    MusicBrainz evidence names alike), *mb_written* the MusicBrainz ones
    among them, both from reading the file back (KAMP-862's rule).
    *baselines* and *rereads* are each written file as the scanner reads
    it, before any write and after (KAMP-863): the review's previous and
    new values, and the rows the caller upserts. Not part of the JSON.
    """

    plan: RecheckPlan
    status: Status
    written: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    failed: Mapping[str, str] = field(default_factory=dict)
    skipped_files: Mapping[str, str] = field(default_factory=dict)
    mb_written: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    baselines: Mapping[str, Any] = field(default_factory=dict)
    rereads: Mapping[str, Any] = field(default_factory=dict)

    @property
    def written_paths(self) -> list[Path]:
        root = Path(self.plan.unit.root)
        return [root / rel for rel in sorted(self.written)]


def apply_unit(
    unit: RecheckUnit,
    *,
    expected_token: str,
    locked_paths: Iterable[str] = (),
    lookup: RecheckLookup | None = None,
) -> RecheckResult:
    """Write the plan the caller previewed, file by file.

    The unit is planned again and written only if the plan still matches
    *expected_token*: a file touched or a rule changed since the preview
    means the user would get writes they never saw (status ``stale``).
    Files in *locked_paths* (playing, queued next) are left alone and
    reported. A file that fails is reported and the rest are still written.

    KAMP-863: *lookup* is the preview's own (the server's cache), so the
    re-plan asks MusicBrainz nothing and decides exactly as the preview did.
    """
    plan = plan_unit(unit, lookup)
    if plan.skip:
        return RecheckResult(plan=plan, status="skipped")
    if plan.token != expected_token:
        return RecheckResult(plan=plan, status="stale")
    root = Path(unit.root)
    locked = {_name_key(str(Path(p))) for p in locked_paths}
    touched = {p.rel_path for p in plan.changes} | {c.rel_path for c in plan.mb_changes}
    skipped = {
        rel: FILE_PLAYING for rel in touched if _name_key(str(root / rel)) in locked
    }
    # Imported at call time: recheck_write reaches the library's writers,
    # and library imports this module.
    from .recheck_write import write_plan  # noqa: PLC0415

    report = write_plan(
        root,
        [p for p in plan.changes if p.rel_path not in skipped],
        [c for c in plan.mb_changes if c.rel_path not in skipped],
    )
    return RecheckResult(
        plan=plan,
        status="applied",
        written=report.written,
        failed=report.failed,
        skipped_files=skipped,
        mb_written=report.mb_written,
        baselines=report.baselines,
        rereads=report.rereads,
    )


#: Local patch fields that undo can't restore, by their review name
#: (``pipeline_impl.NOT_UNDOABLE``'s wording).
_NOT_UNDOABLE_LOCAL: Mapping[str, str] = {
    "track_total": "totals",
    "disc_total": "totals",
}


def review_payload(result: RecheckResult) -> dict[str, Any] | None:
    """The review row an applied flagged or held unit records, or None.

    The same parts an import's pending review carries
    (``pipeline_impl._pending_review``): the decision, the evidence, what
    was written that undo can't restore, and the ranked candidates. The
    changes are the caller's: they need the DB's track ids.
    """
    plan = result.plan
    if result.status != "applied" or not plan.creates_review:
        return None
    assert plan.decision is not None and plan.lookup is not None
    written = {f for fields in result.written.values() for f in fields}
    return {
        "decision": plan.decision.to_json(),
        "evidence": cr.to_jsonable(plan.evidence),
        "not_undoable": sorted(
            {_NOT_UNDOABLE_LOCAL[f] for f in written if f in _NOT_UNDOABLE_LOCAL}
        ),
        "candidates": [dict(c) for c in plan.lookup.candidates],
        "candidate_mbid": (
            plan.lookup.release_mbid if plan.decision.writes_musicbrainz else ""
        ),
    }


# ---------------------------------------------------------------- JSON

#: Where each kind of change comes from, as the JSON names it.
SOURCE_LOCAL = "local"
SOURCE_MUSICBRAINZ = "musicbrainz"


def _plan_json(plan: RecheckPlan) -> dict[str, Any]:
    evidence_based = plan.lookup is not None
    changes: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in plan.changes:
        entry: dict[str, Any] = {"field": p.field, "old": p.old, "new": p.new}
        if evidence_based:
            entry["source"] = SOURCE_LOCAL
        changes[p.rel_path].append(entry)
    for c in plan.mb_changes:
        changes[c.rel_path].append(
            {"field": c.field, "old": c.old, "new": c.new, "source": SOURCE_MUSICBRAINZ}
        )
    not_changed: dict[str, list[dict[str, str]]] = defaultdict(list)
    for rel, name in plan.unsatisfiable:
        not_changed[rel].append(
            {"field": name, "reason": reason_text(FIELD_UNSATISFIABLE)}
        )
    refused: dict[str, dict[str, Any]] = {}
    for code, field_name in plan.refused:
        text = reason_text(code)
        refused.setdefault(text, {"code": code, "field": field_name, "reason": text})
    out: dict[str, Any] = {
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
        "change_count": len(plan.changes) + len(plan.mb_changes),
        "refused": list(refused.values()),
        "album_after": (
            {"album_artist": plan.album_after[0], "album": plan.album_after[1]}
            if plan.album_after
            else None
        ),
        "token": plan.token,
    }
    if plan.lookup is not None:
        # Additive keys (KAMP-863): a client that predates them keeps working.
        out.update(_evidence_json(plan, plan.lookup))
    return out


def _evidence_json(plan: RecheckPlan, lookup: RecheckLookup) -> dict[str, Any]:
    decision = plan.decision
    release = lookup.release
    return {
        "outcome": plan.outcome,
        "reasons": [
            {"code": r.value, "text": ae.REASON_TEXT[r]}
            for r in (decision.reasons if decision is not None else ())
        ],
        "release": (
            {
                "mbid": release.mbid,
                "title": release.title,
                "album_artist": release.album_artist,
                "date": release.date,
                "source": lookup.source,
            }
            if release is not None and lookup.matched
            else None
        ),
        "creates_review": plan.creates_review,
        "musicbrainz": {
            "available": lookup.musicbrainz_available,
            "retry_after": lookup.retry_after,
        },
    }


def to_json(obj: RecheckPlan | RecheckResult) -> dict[str, Any]:
    """The one JSON shape the API and the CLI share."""
    if isinstance(obj, RecheckPlan):
        return _plan_json(obj)
    out = _plan_json(obj.plan)
    out["status"] = obj.status
    out["written"] = [
        {
            "path": rel,
            "fields": list(fields),
            **(
                {"mb_fields": list(obj.mb_written.get(rel, ()))}
                if obj.plan.lookup is not None
                else {}
            ),
        }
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


def mark_user_edits(
    data: dict[str, Any], sources: Mapping[str, Mapping[str, str]]
) -> None:
    """Mark each change to a field the user edited with ``"user": True``.

    *sources* maps a rel path to its track's KAMP-840 sources (tracks
    column -> source). Re-check may overwrite a user edit (the user's
    decision, 2026-12-30), so the preview must show which changes do.
    """
    for f in data.get("files", []):
        mine = sources.get(f["path"], {})
        for change in f["changes"]:
            column = ae.PROVENANCE_FIELD.get(change["field"])
            if column is not None and mine.get(column) == "user":
                change["user"] = True
