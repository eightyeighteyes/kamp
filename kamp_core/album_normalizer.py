"""One album, one set of album-level tags (KAMP-835).

:func:`assess_album` takes every track of one album (one watch item or album
folder, as :class:`~kamp_core.album_tags.TrackTags`) and proposes
:class:`TagPatch` es that make the album-level fields agree, so a player
shows one album instead of several. It also reports what it refused to
guess (:class:`Undecidable`): a wrong tag is worse than a missing one, so
every rule has a refusal path.

Pure: no file, network, clock or mutagen. Deterministic (input order does
not matter) and idempotent: applying the patches and assessing again gives
no patches. KAMP-836 relies on that as its loop guard.

Rules, evaluated in this order on a virtual patched view, so a later rule
sees what an earlier one decided:

1. **Exemption.** A Bandcamp-provenance album is left alone (KAMP-523): a
   track carrying ``sale_item_id``, or a caller-supplied ``exempt`` reason.
   The caller must pass ``exempt`` for provenance tags cannot show (a fresh
   ``pending_ingest`` ZIP is stamped later; pre-KAMP-523 downloads are
   linked by name). Unreadable tracks (``read_ok=False``) are never counted
   or patched.
1a. **Disc folders** (KAMP-837): a track with no disc tag takes its disc
   from its folder ("Disc 2", "CD1", "Disk One"), only when every track's
   folder (leaf name; ``__MACOSX`` and dot paths ignored) names a distinct
   disc and none sits at the item root. A disc tag that contradicts its
   folder refuses the whole rule. The disc total is the folder count only
   when the folders are exactly 1..N (N >= 2) and no track carries one.
1b. **Disc markers in album titles** (KAMP-837): "Druqs [CD1]", "Album
   (Disc 2)", "Album - Disc Three" lose the marker, and a track with no
   disc tag takes its number. A number must follow the word ("Disc Wars"
   is a title), and a title that is only a marker is kept. A marker that
   contradicts a disc tag refuses the whole rule. The disc total is set as
   for folders: every track marked, discs exactly 1..N.
2. **Track numbers** from file names, only where the tag is missing (0 is
   missing), and only when every missing track on the disc yields a number,
   nothing collides, every number fits the disc, and every track that has
   both a tag and a numbered name agrees. Runs before the album rule so the
   merge guard sees the same positions on every pass.
3. **Album**: the dominant value wins when its class covers at least
   :data:`DOMINANT_MIN_SHARE` of all known tracks (blanks included) and
   strictly beats the runner-up. Never across a disc marker, and never when
   it would put two tracks of different classes on one (disc, track)
   position or rename a minority class that has no position at all.
4. **Album artist**: the same rule; when most tracks have none, it is
   derived from the primary track artists (a majority artist, else
   "Various Artists"). Album artists that each mirror their own track's
   artist are left alone: that is a compilation tagged per track, and the
   rule cannot tell it from a split release.
5. **Date**: one year by the dominant rule, then the finest date of that
   year; a full date is never shortened to its own year (KAMP-759), and a
   minority year's finer date never replaces the winning year.
6. **Totals** per disc: the dominant carried total if it covers the highest
   number, else the file count when the files can be trusted. Disc total:
   the dominant carried value only.
7. **Compilation** flag on a "Various Artists" album, where absent.

Release and release-group MBIDs are not reconciled (deferred). The
original date is written by the MusicBrainz step only (KAMP-837): there is
no local evidence for it.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Literal, Mapping, Sequence

from .album_tags import TrackTags, normalize_text

PatchField = Literal[
    "album",
    "album_artist",
    "date",
    "track_number",
    "track_total",
    "disc_number",
    "disc_total",
    "compilation",
]
#: Patch order within one file.
PATCH_FIELDS: tuple[PatchField, ...] = (
    "album",
    "album_artist",
    "date",
    "track_number",
    "track_total",
    "disc_number",
    "disc_total",
    "compilation",
)
#: ``heuristic`` marks a guess (file-name numbers, file-count totals, an
#: album artist inferred from track artists, the compilation flag) that
#: KAMP-839 may fix and flag rather than fix silently.
Basis = Literal["consensus", "heuristic"]
FilenameNumbering = Literal["matches", "conflicts", "partial", "absent"]
PatchValue = str | int | bool | None

#: The winning class must cover at least this share of the album's known
#: tracks (blanks included), so one tagged track never names eleven blank
#: ones. Kept at 0.5 after the KAMP-834 fixture run (132 albums): no album
#: came within reach of it either way; the only no_dominant_value cases were
#: disc-marker titles.
DOMINANT_MIN_SHARE = 0.5
#: A derived album artist must be the primary artist of more than this share
#: of the tracks that name one; below it the album is "Various Artists".
ALBUM_ARTIST_MAJORITY = 0.5
#: The exact literal Kamp special-cases (``library.py``).
VARIOUS_ARTISTS = "Various Artists"

#: Undecidable codes: internal identifiers, not user strings.
NO_TRACK_NUMBERS = "no_track_numbers"
FILENAME_NUMBERS_AMBIGUOUS = "filename_numbers_ambiguous"
YEAR_CONFLICT = "year_conflict"
NO_DOMINANT_VALUE = "no_dominant_value"
WOULD_MERGE_TWO_ALBUMS = "would_merge_two_albums"
DUPLICATE_TRACK_NUMBERS = "duplicate_track_numbers"
DUPLICATE_AUDIO_COPIES = "duplicate_audio_copies"
MISSING_ARTIST_OR_ALBUM = "missing_artist_or_album"
DISC_ASSIGNMENT_UNKNOWN = "disc_assignment_unknown"
TRACK_TOTAL_CONTRADICTS_NUMBERS = "track_total_contradicts_numbers"
UNKNOWN_TRACKS_PRESENT = "unknown_tracks_present"
ALBUM_ARTIST_MIRRORS_TRACK_ARTIST = "album_artist_mirrors_track_artist"

BANDCAMP_PROVENANCE = "bandcamp_provenance"


@dataclass(frozen=True)
class TagPatch:
    """Set *field* of the file at *rel_path* from *old* to *new*."""

    rel_path: str
    field: PatchField
    old: PatchValue
    new: PatchValue
    rule: str
    basis: Basis


@dataclass(frozen=True)
class Undecidable:
    """Something the normaliser would not guess; *field* None = album-wide."""

    code: str
    field: str | None
    detail: str


@dataclass(frozen=True)
class FieldStat:
    """How one album-level field looked before patching."""

    dominant: str
    support: int
    known: int
    deviating: int


@dataclass(frozen=True)
class AlbumNormalization:
    patches: tuple[TagPatch, ...] = ()
    undecidable: tuple[Undecidable, ...] = ()
    exempt: str | None = None
    field_stats: Mapping[str, FieldStat] = field(default_factory=dict)
    filename_numbering: FilenameNumbering = "absent"


# ---------------------------------------------------------------- text keys

_WS = re.compile(r"\s+")
# A feat. token only counts with a name after it: "Little Feat" is a band.
_FEAT_TOKEN = re.compile(r"(?<!\w)(?:featuring|feat\.?|ft\.?)(?=\s+\S)", re.IGNORECASE)
_BRACKETED_FEAT = re.compile(r"[\(\[]\s*(feat\.\s[^\)\]]*?)\s*[\)\]]")
_FEAT_CLAUSE = re.compile(
    r"\s*(?:[\(\[]\s*)?(?<!\w)(?:featuring|feat\.?|ft\.?)\s+\S.*$",
    re.IGNORECASE | re.DOTALL,
)
_VARIOUS_KEYS = frozenset(
    {"various artists", "various", "va", "v.a.", "v/a", "various artist"}
)
_DISC_MARKER = re.compile(r"\s*[\(\[]\s*(?:disc|cd)\s*\d+\s*[\)\]]\s*$")


def _clean(value: str) -> str:
    """The spelling a patch writes: NFC, whitespace collapsed, trimmed."""
    return _WS.sub(" ", unicodedata.normalize("NFC", value)).strip()


def _text_key(value: str) -> str:
    """Equivalence class of a title: case, whitespace, NFC, feat. style.

    Accents are not folded: "Cafe" and "Café" may be different releases.
    """
    key = _FEAT_TOKEN.sub("feat.", normalize_text(value))
    return _WS.sub(" ", _BRACKETED_FEAT.sub(r"\1", key)).strip()


def _artist_key(value: str) -> str:
    """Like :func:`_text_key`, with every Various Artists spelling as one."""
    key = _text_key(value)
    return "various artists" if key in _VARIOUS_KEYS else key


def _primary_artist(artist: str) -> str:
    """The artist without a featured-guest clause."""
    return _FEAT_CLAUSE.sub("", _clean(artist)).strip()


def _representative(spellings: Sequence[str]) -> str:
    """The spelling a class is written as.

    Most frequent; then more non-ASCII letters (an accent kept beats one
    lost); then not all-lower or all-upper; then lexicographic, so the
    result never depends on input order.
    """
    counts = Counter(_clean(s) for s in spellings)

    def rank(s: str) -> tuple[int, int, int, str]:
        non_ascii = sum(1 for c in s if ord(c) > 127 and c.isalpha())
        flat = int(s == s.lower() or s == s.upper())
        return (-counts[s], -non_ascii, flat, s)

    return min(counts, key=rank)


# ---------------------------------------------------------------- dates

_DATE = re.compile(r"^(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?")


def _date_value(raw: str) -> str:
    """The comparable date prefix ("2001", "2001-05", "2001-05-14") or ""."""
    match = _DATE.match(raw.strip())
    if not match or match.group(1) == "0000":
        return ""
    return match.group(0)


def date_refines(fine: str, coarse: str) -> bool:
    """True when *fine* is *coarse* or a more precise date within it.

    Timestamps compare by their date part. Undated or junk values never
    refine and are never refined.
    """
    f, c = _date_value(fine), _date_value(coarse)
    return bool(f and c) and f.startswith(c)


def effective_release_date(file_date: str, known_date: str) -> str:
    """The release date to keep when a file's date meets a known one (KAMP-759).

    The known date wins, including a user edit with a different year (there
    is no "edited" flag to tell an edit from a synced value). The file's
    date is kept only when nothing is known, or when it extends the known
    date (the same date at a finer precision), so a full date is never
    flattened to its year. Moved here from the pipeline by KAMP-836 so the
    rule sits beside :func:`date_refines`.
    """
    if not known_date:
        return file_date
    if file_date.startswith(known_date) and len(file_date) > len(known_date):
        return file_date
    return known_date


# ---------------------------------------------------------------- file names

# "1-03 Title" (disc-track) is tried before the plain number, which would
# otherwise read the disc as the track.
_DISC_TRACK_NAME = re.compile(r"^\s*(\d{1,2})-(\d{1,3})(?=[\s._)\]-]|$)")
_TRACK_NAME = re.compile(r"^\s*(\d{1,3})(?=[\s._)\]-]|$)")
#: A disc-track name on another disc: a number, but not this track's.
_REJECTED = -1


def _filename_number(stem: str, disc: int | None) -> int | None:
    """The track number a file name gives, None, or :data:`_REJECTED`.

    Only a leading number counts: "Artist - 01 - Title", "[01] Title" and
    vinyl sides ("A1") give None, so the disc stays undecidable rather than
    guessed.
    """
    match = _DISC_TRACK_NAME.match(stem)
    if match:
        return int(match.group(2)) if int(match.group(1)) == (disc or 1) else _REJECTED
    match = _TRACK_NAME.match(stem)
    return int(match.group(1)) if match else None


def name_has_number(stem: str) -> bool:
    """Whether a file name starts with a track number ("01 Title", "1-03 X").

    Public for KAMP-839: a title equal to such a name was copied from it,
    by the rule this module derives numbers with.
    """
    return _filename_number(stem, None) is not None


def _folder(rel_path: str) -> str:
    path = rel_path.replace("\\", "/")
    return path.rsplit("/", 1)[0] if "/" in path else ""


_NUMBER_WORDS = {
    w: i
    for i, w in enumerate(
        ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"),
        start=1,
    )
}
# "Disc 2", "CD1", "cd 01", "Disk One", "Disc 2 - Live". Not "CD1&2",
# "CD 1-2" or "Disc 1 + 2" (one folder holding two discs), not bare "1",
# and never the word alone ("Disc Wars"): a number must follow.
_DISC_MARK = (
    r"(?:cd|dis[ck])[\s._-]*(?P<n>\d{1,2}|" + "|".join(_NUMBER_WORDS) + r")\b"
    r"(?!\s*(?:[&+,/]|-\s*\d|and\b))"
)
_DISC_FOLDER = re.compile(r"^\s*" + _DISC_MARK, re.IGNORECASE)
# The same marker at the end of an album title: "Druqs [CD1]", "Album
# (Disc 2)", "Album - Disc 3", "Album, Disc Two", "Album Disc 2".
_TITLE_DISC_FORMS = tuple(
    re.compile(r"^(?P<base>.*?)" + form + r"\s*$", re.IGNORECASE | re.DOTALL)
    for form in (
        r"\s*[\(\[]\s*" + _DISC_MARK + r"\s*[\)\]]",
        r"\s*[-\u2013\u2014:,]\s*" + _DISC_MARK,
        r"\s+" + _DISC_MARK,
    )
)
_TRAILING_PUNCT = re.compile(r"[\s\-\u2013\u2014:,]+$")


def _disc_token(token: str) -> int | None:
    token = token.lower()
    disc = _NUMBER_WORDS[token] if token in _NUMBER_WORDS else int(token)
    return disc or None


def title_disc_marker(album: str) -> tuple[str, int] | None:
    """``(album without its disc marker, disc)`` or None (KAMP-837).

    None when there is no trailing marker, when the marker has no number
    ("Disc Wars"), or when stripping it would leave nothing ("CD 2").
    """
    for form in _TITLE_DISC_FORMS:
        match = form.match(album)
        if not match:
            continue
        disc = _disc_token(match.group("n"))
        base = _TRAILING_PUNCT.sub("", _clean(match.group("base")))
        if disc is None or not base:
            return None
        return base, disc
    return None


def folder_disc(folder: str) -> int | None:
    """The disc a folder's own (leaf) name gives, or None.

    Public since KAMP-838: Re-check folds a library album's "Disc N" folders
    into one album folder by the same rule the normaliser uses.
    """
    match = _DISC_FOLDER.match(folder.rsplit("/", 1)[-1])
    return _disc_token(match.group("n")) if match else None


def junk_path(rel_path: str) -> bool:
    """macOS zip debris (``__MACOSX/``, ``._01.mp3``) and hidden folders.

    Public since KAMP-838, which ignores the same debris in library folders.
    """
    parts = rel_path.replace("\\", "/").split("/")
    return any(p == "__MACOSX" or p.startswith(".") for p in parts)


def copy_key(rel_path: str) -> str:
    """The path without its extension: FLAC and MP3 copies share it.

    Public since KAMP-837: the MusicBrainz matcher uses the same key to tell
    one track in two formats from two tracks on one position.
    """
    path = rel_path.replace("\\", "/").lower()
    stem, dot, _ = path.rpartition(".")
    return stem if dot else path


# ---------------------------------------------------------------- the pass


def _dominant_int(values: Sequence[int | None]) -> tuple[int | None, bool]:
    """``(dominant, conflicting)`` among the values carried (0 is none)."""
    carried = [v for v in values if v]
    if not carried:
        return None, False
    ranked = sorted(Counter(carried).items(), key=lambda kv: (-kv[1], kv[0]))
    top, top_n = ranked[0]
    runner = ranked[1][1] if len(ranked) > 1 else 0
    if top_n >= DOMINANT_MIN_SHARE * len(carried) and top_n > runner:
        return top, False
    return None, True


class _Pass:
    """One assessment: the virtual view, the patches and the refusals."""

    def __init__(self, known: list[TrackTags], unknown: int) -> None:
        self.original = {t.rel_path: t for t in known}
        self.view = dict(self.original)
        self.order = sorted(self.original)
        self.unknown = unknown
        self.rules: dict[tuple[str, PatchField], tuple[str, Basis]] = {}
        self.undecidable: dict[tuple[str, str], Undecidable] = {}
        # Set by layout(), after the disc-folder rule has patched the view.
        self.discs: dict[str, int] | None = None

    # -------------------------------------------------- bookkeeping

    @property
    def tracks(self) -> list[TrackTags]:
        return [self.view[r] for r in self.order]

    def set(
        self, rel: str, name: PatchField, value: PatchValue, rule: str, basis: Basis
    ) -> None:
        change: dict[str, Any] = {name: value}
        self.view[rel] = replace(self.view[rel], **change)
        self.rules[(rel, name)] = (rule, basis)

    def refuse(self, code: str, name: str | None, detail: str = "") -> None:
        self.undecidable.setdefault((code, name or ""), Undecidable(code, name, detail))

    def patches(self) -> tuple[TagPatch, ...]:
        out = []
        for (rel, name), (rule, basis) in self.rules.items():
            old, new = getattr(self.original[rel], name), getattr(self.view[rel], name)
            if old != new:
                out.append(TagPatch(rel, name, old, new, rule, basis))
        order = {f: i for i, f in enumerate(PATCH_FIELDS)}
        return tuple(sorted(out, key=lambda p: (p.rel_path, order[p.field])))

    # -------------------------------------------------- discs and positions

    def disc_folders(self) -> None:
        """Rule 1a: discs from "Disc N" folders, for untagged tracks only."""
        census = [t for t in self.tracks if not junk_path(t.rel_path)]
        folders = {_folder(t.rel_path) for t in census}
        if not census or "" in folders:
            return  # audio at the item root: not a disc-folder layout
        discs = {f: folder_disc(f) for f in folders}
        numbers = set(discs.values())
        if None in numbers or len(numbers) != len(folders):
            return  # "Bonus", "Part A", two "CD1" folders: no guess
        if any(
            t.disc_number and t.disc_number != discs[_folder(t.rel_path)]
            for t in census
        ):
            self.refuse(DISC_ASSIGNMENT_UNKNOWN, "disc_number", "folder contradicts")
            return
        count = len(numbers)
        # {1, 3} could be a set missing disc 2; only 1..N says "N discs".
        total = (
            count
            if count >= 2
            and numbers == set(range(1, count + 1))
            and not any(t.disc_total for t in census)
            else None
        )
        for t in census:
            disc = discs[_folder(t.rel_path)]
            assert disc is not None
            if not t.disc_number:
                self.set(t.rel_path, "disc_number", disc, "disc.folder", "heuristic")
            if total:
                self.set(t.rel_path, "disc_total", total, "disc.folder", "heuristic")

    def disc_titles(self) -> None:
        """Rule 1b: strip a trailing disc marker from the album (KAMP-837).

        "Druqs [CD1]" / "Druqs [CD2]" become one "Druqs", and the marker is
        the disc of a track with no disc tag. A marker that contradicts a
        disc tag (or a folder disc from rule 1a) refuses the whole rule: the
        titles stay as they are, and the album rule's own disc-marker guard
        keeps them apart.
        """
        census = [t for t in self.tracks if not junk_path(t.rel_path)]
        marked = {
            t.rel_path: m for t in census for m in [title_disc_marker(t.album)] if m
        }
        if not marked:
            return
        if any(
            t.disc_number and t.disc_number != marked[t.rel_path][1]
            for t in census
            if t.rel_path in marked
        ):
            self.refuse(DISC_ASSIGNMENT_UNKNOWN, "disc_number", "title contradicts")
            return
        numbers = {disc for _, disc in marked.values()}
        count = len(numbers)
        # As for folders: only every track marked, and discs exactly 1..N.
        total = (
            count
            if count >= 2
            and len(marked) == len(census)
            and numbers == set(range(1, count + 1))
            and not any(t.disc_total for t in census)
            else None
        )
        for t in census:
            if t.rel_path not in marked:
                continue
            base, disc = marked[t.rel_path]
            self.set(t.rel_path, "album", base, "album.disc_marker", "heuristic")
            if not t.disc_number:
                self.set(t.rel_path, "disc_number", disc, "disc.title", "heuristic")
            if total:
                self.set(t.rel_path, "disc_total", total, "disc.title", "heuristic")

    def layout(self) -> None:
        self.discs = self._disc_layout()

    def _disc_layout(self) -> dict[str, int] | None:
        """Each track's disc, or None when it can't be told.

        A track without a disc number is on disc 1 only when no track says
        disc 2+ and the files are not spread over several folders. Reads the
        patched view, so discs from the disc-folder rule count (KAMP-837).
        """
        tracks = self.tracks
        untagged = [t for t in tracks if not t.disc_number]
        if untagged and (
            any((t.disc_number or 0) > 1 for t in tracks)
            or len({_folder(t.rel_path) for t in tracks}) > 1
        ):
            self.refuse(DISC_ASSIGNMENT_UNKNOWN, "disc_number")
            return None
        return {t.rel_path: t.disc_number or 1 for t in tracks}

    def position(self, t: TrackTags) -> tuple[int, int] | None:
        if self.discs is None or not t.track_number:
            return None
        return (self.discs[t.rel_path], t.track_number)

    def by_disc(self) -> dict[int, list[TrackTags]]:
        assert self.discs is not None
        out: dict[int, list[TrackTags]] = defaultdict(list)
        for t in self.tracks:
            out[self.discs[t.rel_path]].append(t)
        return dict(sorted(out.items()))

    def would_merge(self, keys: Mapping[str, str], winner: str) -> bool:
        """Adopting *winner* would join tracks that look like two albums.

        Two tracks of different classes (blank is a class here) on one
        position, or a deviating class with a track that has no position
        to check. Duplicates inside one class were already there.
        """
        seen: dict[tuple[int, int], set[str]] = defaultdict(set)
        for t in self.tracks:
            key = keys[t.rel_path]
            pos = self.position(t)
            if pos is None:
                if key not in (winner, ""):
                    return True
                continue
            seen[pos].add(key)
        return any(len(k) > 1 for k in seen.values())

    # -------------------------------------------------- rules

    def track_numbers(self) -> None:
        if self.discs is None:
            return
        for disc, members in self.by_disc().items():
            tagged = [t for t in members if t.track_number]
            dupes = [
                n for n, c in Counter(t.track_number for t in tagged).items() if c > 1
            ]
            if dupes:
                self.refuse(DUPLICATE_TRACK_NUMBERS, "track_number", f"disc {disc}")
            missing = [t for t in members if not t.track_number]
            if not missing:
                continue
            if self.unknown:
                self.refuse(UNKNOWN_TRACKS_PRESENT, None)
                continue
            derived = {
                t.rel_path: _filename_number(t.filename_stem, disc) for t in missing
            }
            if all(n is None for n in derived.values()):
                self.refuse(NO_TRACK_NUMBERS, "track_number", f"disc {disc}")
                continue
            limit = max(
                _dominant_int([t.track_total for t in members])[0] or 0, len(members)
            )
            numbers = [t.track_number for t in tagged] + list(derived.values())
            agree = all(
                n in (None, t.track_number)
                for t in tagged
                for n in [_filename_number(t.filename_stem, disc)]
            )
            if (
                not agree
                or any(n is None or n < 1 or n > limit for n in derived.values())
                or len(set(numbers)) != len(numbers)
            ):
                self.refuse(FILENAME_NUMBERS_AMBIGUOUS, "track_number", f"disc {disc}")
                continue
            for rel, n in derived.items():
                self.set(rel, "track_number", n, "track_number.filename", "heuristic")

    def dominant_text(self, name: Literal["album", "album_artist"]) -> bool:
        """Album or album artist by the dominant rule; False when refused."""
        key_of = _artist_key if name == "album_artist" else _text_key
        raw = {t.rel_path: getattr(t, name) for t in self.tracks}
        keys = {r: (key_of(v) if _clean(v) else "") for r, v in raw.items()}
        classes: dict[str, list[str]] = defaultdict(list)
        for rel in self.order:
            if keys[rel]:
                classes[keys[rel]].append(rel)
        if not classes:
            # Only the album gets here: an album artist blank on most tracks
            # is derived instead (album_artist()).
            self.refuse(MISSING_ARTIST_OR_ALBUM, name)
            return False
        ranked = sorted(classes.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        winner, members = ranked[0]
        runner = len(ranked[1][1]) if len(ranked) > 1 else 0
        if (
            len(members) < DOMINANT_MIN_SHARE * len(self.order)
            or len(members) == runner
        ):
            if name == "album_artist" and self._mirrors(classes):
                self.refuse(ALBUM_ARTIST_MIRRORS_TRACK_ARTIST, name)
            else:
                self.refuse(
                    NO_DOMINANT_VALUE, name, f"{len(members)} of {len(self.order)}"
                )
            return False
        if len({_DISC_MARKER.sub("", k) for k in classes}) < len(classes):
            self.refuse(NO_DOMINANT_VALUE, name, "titles differ by a disc marker")
            return False
        if self.would_merge(keys, winner):
            self.refuse(WOULD_MERGE_TWO_ALBUMS, name)
            return False
        value = (
            VARIOUS_ARTISTS
            if winner == "various artists"
            else _representative([raw[r] for r in members])
        )
        for rel in self.order:
            if raw[rel] != value:
                self.set(rel, name, value, f"{name}.dominant", "consensus")
        return True

    def _mirrors(self, classes: Mapping[str, list[str]]) -> bool:
        mirroring = [
            k
            for k, rels in classes.items()
            if all(_artist_key(_primary_artist(self.view[r].artist)) == k for r in rels)
        ]
        return len(mirroring) >= 2

    def album_artist(self) -> None:
        blank = [t for t in self.tracks if not _clean(t.album_artist)]
        if len(blank) <= DOMINANT_MIN_SHARE * len(self.order):
            self.dominant_text("album_artist")
            return
        # Most tracks have none: derive it, rather than let a stray tagged
        # track name the rest (a compilation with one TPE2 set).
        primaries = {
            t.rel_path: _primary_artist(t.artist)
            for t in self.tracks
            if _primary_artist(t.artist)
        }
        if not primaries:
            self.refuse(MISSING_ARTIST_OR_ALBUM, "album_artist")
            return
        classes: dict[str, list[str]] = defaultdict(list)
        for rel, artist in sorted(primaries.items()):
            classes[_artist_key(artist)].append(artist)
        top_key, top = min(classes.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        if len(top) > ALBUM_ARTIST_MAJORITY * len(primaries):
            rule = "album_artist.from_track_artists"
            value = (
                VARIOUS_ARTISTS
                if top_key == "various artists"
                else _representative(top)
            )
        else:
            rule, value = "album_artist.various_artists", VARIOUS_ARTISTS
        for t in self.tracks:
            if t.album_artist != value:
                self.set(t.rel_path, "album_artist", value, rule, "heuristic")

    def date(self) -> None:
        values = {t.rel_path: _date_value(t.date) for t in self.tracks}
        dated = [v for v in values.values() if v]
        if not dated:
            return
        years = sorted(
            Counter(v[:4] for v in dated).items(), key=lambda kv: (-kv[1], kv[0])
        )
        year, top_n = years[0]
        runner = years[1][1] if len(years) > 1 else 0
        fill = top_n >= DOMINANT_MIN_SHARE * len(self.order) and top_n > runner
        if not fill and len(years) > 1:
            self.refuse(YEAR_CONFLICT, "date", ", ".join(y for y, _ in years))
            return
        finer = {v for v in dated if v[:4] == year and len(v) > 4}
        maximal = sorted(
            v for v in finer if not any(o != v and o.startswith(v) for o in finer)
        )
        target = year
        if len(maximal) == 1:
            target = maximal[0]
        elif maximal:
            support = sorted(
                (
                    (m, sum(1 for v in dated if len(v) > 4 and m.startswith(v)))
                    for m in maximal
                ),
                key=lambda kv: (-kv[1], kv[0]),
            )
            if support[0][1] == support[1][1]:
                self.refuse(YEAR_CONFLICT, "date", f"two dates in {year}")
                return
            target = support[0][0]
        for t in self.tracks:
            v = values[t.rel_path]
            # Blank or junk only from a majority; every other value (another
            # year, a coarser or a losing finer date of this year) moves to
            # the target, which is never coarser than a same-year value.
            if v != target and (v or fill):
                self.set(t.rel_path, "date", target, "date.dominant", "consensus")

    def totals(self) -> None:
        if self.discs is None:
            return
        for disc, members in self.by_disc().items():
            numbers = [t.track_number for t in members if t.track_number]
            highest = max(numbers, default=0)
            dominant, conflicting = _dominant_int([t.track_total for t in members])
            target, rule = 0, "track_total.dominant"
            basis: Basis = "consensus"
            if dominant is not None and dominant >= highest:
                target = dominant
            elif conflicting:
                self.refuse(NO_DOMINANT_VALUE, "track_total", f"disc {disc}")
                continue
            else:
                refusal = self._file_count_refusal(members, numbers)
                if refusal:
                    self.refuse(
                        refusal,
                        None if refusal == UNKNOWN_TRACKS_PRESENT else "track_total",
                        f"disc {disc}",
                    )
                    continue
                if len(members) < highest:
                    self.refuse(
                        TRACK_TOTAL_CONTRADICTS_NUMBERS, "track_total", f"disc {disc}"
                    )
                    continue
                target, rule = len(members), "track_total.file_count"
                basis = "heuristic"
            for t in members:
                if t.track_total != target:
                    self.set(t.rel_path, "track_total", target, rule, basis)

    def _file_count_refusal(self, members: list[TrackTags], numbers: list[int]) -> str:
        """Why the files on a disc can't be counted as its tracks, or ""."""
        if self.unknown:
            return UNKNOWN_TRACKS_PRESENT
        if len({copy_key(t.rel_path) for t in members}) < len(members):
            return DUPLICATE_AUDIO_COPIES
        if len(set(numbers)) < len(numbers):
            return DUPLICATE_TRACK_NUMBERS
        return ""

    def disc_total(self) -> None:
        dominant, conflicting = _dominant_int([t.disc_total for t in self.tracks])
        if dominant is None:
            if conflicting:
                self.refuse(NO_DOMINANT_VALUE, "disc_total")
            return
        highest = max((t.disc_number or 1 for t in self.tracks), default=1)
        if dominant < highest:
            self.refuse(NO_DOMINANT_VALUE, "disc_total", f"below disc {highest}")
            return
        for t in self.tracks:
            if t.disc_total != dominant:
                self.set(
                    t.rel_path,
                    "disc_total",
                    dominant,
                    "disc_total.dominant",
                    "consensus",
                )

    def compilation(self) -> None:
        # Advisory until KAMP-836 writes and re-reads the flag; an explicit
        # False is the file's own say and is left alone.
        if all(t.album_artist == VARIOUS_ARTISTS for t in self.tracks):
            for t in self.tracks:
                if t.compilation is None:
                    self.set(
                        t.rel_path,
                        "compilation",
                        True,
                        "compilation.various_artists",
                        "heuristic",
                    )


# ---------------------------------------------------------------- stats


def _field_stats(known: Sequence[TrackTags]) -> dict[str, FieldStat]:
    stats: dict[str, FieldStat] = {}
    specs: dict[str, tuple[Callable[[TrackTags], str], Callable[[str], str]]] = {
        "album": (lambda t: t.album, _text_key),
        "album_artist": (lambda t: t.album_artist, _artist_key),
        "date": (lambda t: _date_value(t.date), lambda v: v[:4]),
    }
    for name, (get, key_of) in specs.items():
        classes: dict[str, list[str]] = defaultdict(list)
        for t in known:
            value = get(t)
            if _clean(value):
                classes[key_of(value)].append(value)
        if not classes:
            stats[name] = FieldStat("", 0, len(known), len(known))
            continue
        key, values = min(classes.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        dominant = key if name == "date" else _representative(values)
        stats[name] = FieldStat(
            dominant, len(values), len(known), len(known) - len(values)
        )
    return stats


def _filename_numbering(known: Sequence[TrackTags]) -> FilenameNumbering:
    """How file-name numbers relate to the tags, album-wide.

    ``absent``: no name is numbered. ``conflicts``: a tagged track's name
    says another number. ``matches``: every name is numbered and every tag
    agrees. ``partial``: anything else (some names unnumbered, or nothing
    tagged to check them against).
    """
    found = [(t, _filename_number(t.filename_stem, t.disc_number)) for t in known]
    if all(n is None for _, n in found):
        return "absent"
    if any(t.track_number and n is not None and n != t.track_number for t, n in found):
        return "conflicts"
    if all(n is not None for _, n in found) and any(t.track_number for t, _ in found):
        return "matches"
    return "partial"


# ---------------------------------------------------------------- API


def assess_album(
    tracks: Sequence[TrackTags], *, exempt: str | None = None
) -> AlbumNormalization:
    """Patches that make one album's tags agree, and what was not guessed.

    *exempt* is a caller-supplied reason to leave the album alone (KAMP-836
    and KAMP-838 pass it for provenance tags can't show: a pending Bandcamp
    ingest, an album row with a ``sale_item_id``). A readable track carrying
    ``sale_item_id`` exempts the album on its own.
    """
    known = sorted((t for t in tracks if t.read_ok), key=lambda t: t.rel_path)
    unknown = len(tracks) - len(known)
    stats = _field_stats(known)
    numbering = _filename_numbering(known)
    reason = exempt or (
        BANDCAMP_PROVENANCE if any(t.sale_item_id for t in known) else None
    )
    if reason or not known:
        return AlbumNormalization(
            exempt=reason, field_stats=stats, filename_numbering=numbering
        )
    p = _Pass(known, unknown)
    p.disc_folders()
    p.disc_titles()
    p.layout()
    p.track_numbers()
    p.dominant_text("album")
    # A folder that holds two albums gets no common album artist either.
    if (WOULD_MERGE_TWO_ALBUMS, "album") not in p.undecidable:
        p.album_artist()
    p.date()
    p.totals()
    p.disc_total()
    p.compilation()
    return AlbumNormalization(
        patches=p.patches(),
        undecidable=tuple(
            sorted(p.undecidable.values(), key=lambda u: (u.code, u.field or ""))
        ),
        field_stats=stats,
        filename_numbering=numbering,
    )


def normalize_album(
    tracks: Sequence[TrackTags], *, exempt: str | None = None
) -> list[TagPatch]:
    """Just the patches of :func:`assess_album`."""
    return list(assess_album(tracks, exempt=exempt).patches)


#: Refusals that say a watch item may hold more than one album (KAMP-836).
_SEVERAL_ALBUMS_SIGNS = frozenset(
    {NO_DOMINANT_VALUE, WOULD_MERGE_TWO_ALBUMS, ALBUM_ARTIST_MIRRORS_TRACK_ARTIST}
)


def patches_for_import(
    result: AlbumNormalization, *, file_count: int
) -> tuple[TagPatch, ...]:
    """The patches the import pipeline may write for one watch item (KAMP-836).

    The pipeline treats a watch item as one album, but a user may drop a
    folder holding several. The year rule has no merge guard of its own, so
    when the assessment shows any sign of more than one album, no date patch
    is written: flattening every album's year to the largest album's would
    be a wrong tag, which is worse than a missing one. A file-count track
    total is dropped for a single-file item too: one dropped "01 ..." file is
    far more often part of an album than a one-track release.
    """
    several = any(u.code in _SEVERAL_ALBUMS_SIGNS for u in result.undecidable)
    return tuple(
        p
        for p in result.patches
        if not (several and p.field == "date")
        and not (file_count < 2 and p.rule == "track_total.file_count")
    )


def apply_patches(
    tracks: Sequence[TrackTags], patches: Sequence[TagPatch]
) -> tuple[TrackTags, ...]:
    """*tracks* with *patches* applied, in input order (pure)."""
    # Any: each field has its own type; TagPatch.field is a Literal of them.
    changes: dict[str, dict[str, Any]] = defaultdict(dict)
    for patch in patches:
        changes[patch.rel_path][patch.field] = patch.new
    return tuple(
        replace(t, **changes[t.rel_path]) if t.rel_path in changes else t
        for t in tracks
    )


def harness_transform(
    tracks: Sequence[TrackTags],
) -> tuple[tuple[TrackTags, ...], tuple[str, ...], tuple[str, ...], str]:
    """The tag-compare harness's ``--transform`` hook (KAMP-834/835).

    Returns ``(patched tracks, undecidable codes as "code:field", patch
    labels as "field/basis", exemption or "")``: plain values, so
    ``kamp_core`` does not depend on harness types.
    """
    result = assess_album(tracks)
    codes = tuple(
        f"{u.code}:{u.field}" if u.field else u.code for u in result.undecidable
    )
    labels = tuple(f"{p.field}/{p.basis}" for p in result.patches)
    return apply_patches(tracks, result.patches), codes, labels, result.exempt or ""
