"""KAMP-868 harness: a same-song re-import keeps the user's edits.

A real daemon (``IsolatedDaemon``, scratch state) imports synthetic albums,
the user edits them through the real HTTP endpoints that don't rename
(``PATCH /tracks/{id}/artist`` and ``PATCH /albums/meta``), and the same
albums are dropped again. MusicBrainz is the tag-compare stand-in behind a
scratch ``CacheServer``; ``KAMP_HARNESS_MB_HOST`` points every process at
it and netguard's ``mb-connects`` markers prove nothing else was reached.

    python -m scripts.harness.examples.kamp868_same_song_user --tree branch
    python -m scripts.harness.examples.kamp868_same_song_user --controls

Albums: A is in the stand-in. Its first drop has four of the release's five
tracks, so it is held (``incomplete_tracklist``, KAMP-862) and its files carry
the recording MBIDs themselves; the later, complete drops carry none and get
them from the lookup. B, C and D carry a release MBID that isn't in the
catalogue, so they are held too and keep no recording MBID.

Checks (every one is reported; a check that can't run is a FAIL):

- U1 A (4 tracks first, then 5: track 5 is a bonus of the same release):
  track 2's artist and every track's genres (two), label and date (the
  bonus included) are kept in the files and the DB with ``user``; track 1's
  title is ``mb`` (an unedited field takes the import's); one track per
  song, and tracks 1-4 keep their ids. It fails too if the first import has
  no recording MBIDs, because A then no longer tests the match by them.
- U2 B (no recording MBIDs): track 1's artist edited, B re-dropped: one
  track per song, the artist kept with ``user``.
- U3a guard (a): C imported as a plain rip, its label edited, then dropped
  as a KAMP-523 download (a seeded ``pending_ingest``) with a different
  label: the download's label lands (main's result). The download path is
  proved by its sale id stamped in the library file.
- U3b guard (b): D imported, linked to a purchase by ``albums.sale_item_id``
  (a pre-KAMP-523 name link), its label edited, then a plain rip with a
  different label: the rip's label lands (main's result).
- U4 no loop: 30 s with nothing touched, no "Library change detected" and
  no "Pipeline started".
- U5 a rescan changes nothing: ``os.utime`` every library file and scan;
  tracks, albums and tag sources are unchanged.
- U6a release id: A's release id set to X through album meta, A re-dropped:
  the import's release id (A's own, Y) lands with ``mb``.
- U6b kept: after U6, the user's artist, genres, label and date still hold.
- U7 no live traffic: every process that reached the cache carries the
  guard marker, and the cache's only upstream is the stand-in.

The move to the on-disk spelling (``mover.real_name``) has no control here:
an NFD library folder can't be produced through the daemon (the mover
renders NFC, and renaming after the first scan changes the stored uri). It
is pinned by ``tests/test_mover.py::TestRealName`` and
``tests/test_same_song_user_fields.py`` (NFD), where its mutant fails.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import time
import urllib.parse
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from ..controls import Outcome, check_controls, worktree
from ..daemon import IsolatedDaemon
from ..isolation import REPO_ROOT, ScratchLayout
from ..tagcompare.evidence import _LENGTHS_MS, EvidenceControl, _mbid, _release_obj
from ..tagcompare.mbcache import CacheServer, MusicBrainzCache
from ..tagcompare.reader import audio_files, write_mp3_tags, write_silent_mp3
from ..tagcompare.standin import Catalogue, StandInMusicBrainz
from .kamp861_mb_broker import STANDIN_UA, _Daemon, _wait, read_connects
from kamp_core.album_tags import TrackTags
from kamp_core.library import read_indexable_track, write_meta_tags_to_file
from kamp_core.tag_provenance import genre_key

U1 = "U1 edits kept"
U2 = "U2 no duplicate"
U3A = "U3a guard (a)"
U3B = "U3b guard (b)"
U4 = "U4 no loop"
U5 = "U5 rescan unchanged"
U6A = "U6a release id"
U6B = "U6b kept after U6"
U7 = "U7 no live traffic"
CHECKS = [U1, U2, U3A, U3B, U4, U5, U6A, U6B, U7]

MAIN_TREE = "origin/main"

#: label -> [(file, old, new)]; each ``old`` must occur exactly once at HEAD.
#: Several edits make one mutant when one mistake needs two lines.
MUTANTS: dict[str, list[tuple[str, str, str]]] = {
    "mutant-no-overlay": [
        (
            "kamp_daemon/replacement.py",
            "    for src, wanted in _plan(index, replacements, siblings).items():\n",
            "    for src, wanted in {}.items():\n",
        )
    ],
    "mutant-no-ignore": [
        (
            "kamp_daemon/mover.py",
            "                ignore = user_fields(real) if user_fields is not None"
            " else frozenset()\n",
            "                ignore = frozenset()\n",
        )
    ],
    "mutant-no-siblings": [
        (
            "kamp_daemon/replacement.py",
            "        values = _sibling_values(replaced)\n",
            "        values: dict[str, str] = {}\n",
        )
    ],
    "mutant-no-readback": [
        (
            "kamp_daemon/replacement.py",
            '    return genre_key(a) == genre_key(b) if field == "genre" else a == b\n',
            "    return True\n",
        ),
        (
            "kamp_daemon/replacement.py",
            '        path, genres=[g.strip() for g in value.split(";") if g.strip()]\n',
            '        path, genres=[g.strip() for g in value.split(";") if g.strip()][:1]\n',
        ),
    ],
    "mutant-release-id": [
        (
            "kamp_daemon/replacement.py",
            '    "mb_recording_id",\n    *DETAIL_FIELDS,\n)\n',
            '    "mb_recording_id",\n    "mb_release_id",\n    *DETAIL_FIELDS,\n)\n',
        ),
        (
            "kamp_daemon/replacement.py",
            '    "release_date": lambda p, v: write_meta_tags_to_file(p,'
            " release_date=v),\n",
            '    "release_date": lambda p, v: write_meta_tags_to_file(p,'
            ' release_date=v),\n    "mb_release_id": lambda p, v:'
            " write_meta_tags_to_file(p, mb_release_id=v),\n",
        ),
    ],
    "mutant-no-guard-a": [
        (
            "kamp_daemon/pipeline_impl.py",
            "        if provenance is None and index is not None:\n"
            "            from . import replacement",
            "        if index is not None:\n            from . import replacement",
        )
    ],
    "mutant-no-guard-b": [
        (
            "kamp_daemon/replacement.py",
            "    if track is None or index.track_is_bandcamp_owned(track.id):\n",
            "    if track is None:\n",
        )
    ],
    # The watcher ignores file-modified events, so a loop must really make
    # a new watch item: an overlay copies its source into one. Only album B
    # loops: B is tagged (no lookup), so its loop is fast, and A, C and D
    # stay calm enough for their own checks. The first version looped every
    # album, and A's re-drops collided with its loop items.
    "mutant-loop": [
        (
            "kamp_daemon/replacement.py",
            "    for src, wanted in _plan(index, replacements, siblings).items():\n",
            "    for src, wanted in _plan(index, replacements, siblings).items():\n"
            "        import shutil, time as _t\n"
            '        if "Bravo" in src.name:\n'
            '            _loop = src.parent.parent / f"loop-{_t.time_ns()}"\n'
            "            _loop.mkdir()\n"
            "            shutil.copy2(src, _loop / src.name)\n",
        )
    ],
}

#: Written before the first run.
#: - origin/main has KAMP-868 since it merged, so it fails nothing: a
#:   regression guard now (KAMP-874). Before the merge it replaced every
#:   edit (U1, U6b) and made a " (2)" for B (U2).
#: - no overlay: the import's values land (U1, U6b) and B's artist is lost
#:   though the ignore rule still prevents the duplicate (U2).
#: - no ignore: B's edited artist differs from the drop's, so " (2)" (U2).
#:   A's library files and its re-drops carry the same recording MBIDs,
#:   which decide before the artist is compared, so U1 and U6 hold. Until
#:   KAMP-862 the lookup wrote them on A's first drop. That drop is
#:   incomplete, so it is now held and nothing is written: A lost them and
#:   failed here too. The first drop now carries them itself, and U1
#:   checks that it does.
#: - no siblings: the bonus track gets the import's genre, label, date (U1).
#:   Corrected after the first controls run: U6b fails too, because it
#:   checks all five tracks and the bonus never got the set. The written
#:   prediction ({U1}) missed that.
#: - no read-back + a first-genre-only writer: the file holds one genre and
#:   the record claims user, so the scan stores one genre (U1, U6b).
#: - release id overlaid: X lands instead of Y (U6a).
#: - no guard (a): C's user label is overlaid on the download (U3a). C is
#:   not Bandcamp-owned (no ledger row links it), so guard (b) can't mask.
#: - no guard (b): D's user label is kept (U3b); the drop is a plain rip, so
#:   guard (a) can't mask it.
#: - loop: every import starts another (U4).
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    MAIN_TREE: set(),
    "mutant-no-overlay": {U1, U2, U6B},
    "mutant-no-ignore": {U2},
    "mutant-no-siblings": {U1, U6B},
    "mutant-no-readback": {U1, U6B},
    "mutant-release-id": {U6A},
    "mutant-no-guard-a": {U3A},
    "mutant-no-guard-b": {U3B},
    "mutant-loop": {U4},
}

BAND = "Keep Check Band"
#: The user's edits, and what a later drop must still show.
EDIT_ARTIST = "Edited Artist"
EDIT_GENRES = ["Edited Rock", "Edited Jazz"]
EDIT_LABEL = "Edited Label"
EDIT_DATE = "1999-05-01"
RELEASE_X = _mbid(868999)
SALE_C = "868003"
SALE_D = "868004"

#: A is in the stand-in catalogue: five tracks; the first drop has four.
SPEC_A = EvidenceControl("K868A", 86, "Keep Check Alpha", "auto_fix", tracks=5)
RELEASE_Y = _mbid(SPEC_A.release)
#: B, C and D: release MBIDs the stand-in doesn't know, so the lookup by
#: MBID finds nothing and the album is held.
TAGGED_RELEASES = {
    "Keep Check Bravo": 868002,
    "Keep Check Charlie": 868003,
    "Keep Check Delta": 868004,
}


def catalogue() -> Catalogue:
    return Catalogue.of([_release_obj(SPEC_A, SPEC_A.release)])


def recording_id(i: int) -> str:
    """The recording MBID the catalogue gives track *i* of A."""
    return _mbid(SPEC_A.release * 100 + i)


def write_lookup_album(dest: Path, tracks: int, *, recordings: bool = False) -> None:
    """Album A's first *tracks* files, titled as the release, no release MBID.

    *recordings* gives them their recording MBIDs, as a library file written
    from an earlier match has.
    """
    for i in range(1, tracks + 1):
        path = dest / f"{i:02d} - {SPEC_A.title(i)}.mp3"
        write_silent_mp3(path, _LENGTHS_MS[i - 1])
        write_mp3_tags(
            path,
            TrackTags(
                rel_path="",
                album=SPEC_A.album,
                album_artist=SPEC_A.release_artist,
                artist=SPEC_A.release_artist,
                title=SPEC_A.title(i),
                track_number=i,
                track_total=SPEC_A.tracks,
                date="2010-06-01",
                recording_mbid=recording_id(i) if recordings else "",
            ),
        )


def write_tagged_album(
    dest: Path, album: str, *, tracks: int = 2, label: str = "Rip Label"
) -> None:
    """A rip whose release MBID isn't in the catalogue: no match, and no
    recording MBIDs, so the same-song check compares names and lengths."""
    for i in range(1, tracks + 1):
        path = dest / f"{i:02d} - {album} Song {i}.mp3"
        write_silent_mp3(path, _LENGTHS_MS[i - 1])
        write_mp3_tags(
            path,
            TrackTags(
                rel_path="",
                album=album,
                album_artist=BAND,
                artist=BAND,
                title=f"{album} Song {i}",
                track_number=i,
                track_total=tracks,
                date="2010-06-01",
                release_mbid=_mbid(TAGGED_RELEASES[album]),
            ),
        )
        write_meta_tags_to_file(path, label=label)


# ---------------------------------------------------------------- the checks

#: One track as the checks see it: the API's fields plus ``sources``.
Track = dict[str, Any]


def _by_title(tracks: Sequence[Track]) -> dict[str, list[Track]]:
    out: dict[str, list[Track]] = {}
    for t in tracks:
        out.setdefault(str(t["title"]).split(" (")[0], []).append(t)
    return out


def _kept(t: Track, field: str, value: Any) -> str | None:
    """Why *t*'s *field* isn't the user's *value* recorded ``user``, or None."""
    got = t.get(field, "")
    same = genre_key(got) == genre_key(value) if field == "genre" else got == value
    if not same or t["sources"].get(field) != "user":
        return f"{t['title']}: {field}={got!r} ({t['sources'].get(field)})"
    return None


def check_u1(
    tracks: Sequence[Track],
    files: Mapping[str, Mapping[str, Any]],
    ids_before: Mapping[str, int],
    recordings_before: Mapping[str, str],
) -> Outcome:
    """A after its re-drop; *files* is {title: the scanner's read of the file}.

    *ids_before* and *recordings_before* are the first import's, by title.
    """
    problems: list[str] = []
    by = _by_title(tracks)
    titles = [SPEC_A.title(i) for i in range(1, SPEC_A.tracks + 1)]
    if sorted(by) != sorted(titles) or any(len(v) != 1 for v in by.values()):
        problems.append(f"tracks {sorted(t['title'] for t in tracks)}")
    for title in titles:
        rows = by.get(title) or []
        if not rows:
            continue
        t = rows[0]
        want = {"genre": "; ".join(EDIT_GENRES), "label": EDIT_LABEL}
        want["release_date"] = EDIT_DATE
        if title == SPEC_A.title(2):
            want["artist"] = EDIT_ARTIST
        problems += [p for f, v in want.items() for p in [_kept(t, f, v)] if p]
        disk = files.get(title, {})
        if not disk:
            problems.append(f"{title}: no library file")
        elif (
            disk.get("label") != EDIT_LABEL
            or disk.get("release_date") != EDIT_DATE
            or genre_key("; ".join(disk.get("genres", []))) != genre_key(want["genre"])
            or ("artist" in want and disk.get("artist") != EDIT_ARTIST)
        ):
            problems.append(f"{title}: on disk {dict(disk)}")
        if title in ids_before and t["id"] != ids_before[title]:
            problems.append(f"{title}: id {ids_before[title]} -> {t['id']}")
    # No "an unedited field is mb" sub-check here: a re-drop leaves an
    # unchanged title's record as the first import left it, so it measured
    # the first import's provenance, which the view-rebuild race could lose
    # (controls run 2, KAMP-873, since fixed). U6a proves an unedited field
    # takes the import's value and source.
    if len(ids_before) != 4:
        problems.append(f"first import had {len(ids_before)} tracks, not 4")
    for i in range(1, 5):
        if recordings_before.get(SPEC_A.title(i), "") != recording_id(i):
            problems.append(f"first import: {SPEC_A.title(i)} has no recording id")
    return Outcome(U1, "FAIL" if problems else "PASS", "; ".join(problems[:6]) or "ok")


def check_u2(tracks: Sequence[Track], title: str) -> Outcome:
    rows = _by_title(tracks).get(title, [])
    if len(rows) != 1:
        return Outcome(U2, "FAIL", f"{len(rows)} tracks titled {title!r}")
    why = _kept(rows[0], "artist", EDIT_ARTIST)
    return Outcome(U2, "FAIL" if why else "PASS", why or "one track, artist kept")


def check_label(
    name: str, labels: Sequence[str], expected: str, proof: str | None
) -> Outcome:
    """U3a/U3b: every track of the album shows *expected* as its label.

    *proof* is why the setup didn't hold (not measured), or None.
    """
    if proof:
        return Outcome(name, "FAIL", f"not measured: {proof}")
    if not labels:
        return Outcome(name, "FAIL", "no tracks")
    bad = [x for x in labels if x != expected]
    return Outcome(
        name, "FAIL" if bad else "PASS", f"labels {list(labels)}, want {expected!r}"
    )


def check_quiet(lines: Sequence[str], seconds: float) -> Outcome:
    noisy = [
        x for x in lines if "Library change detected" in x or "Pipeline started" in x
    ]
    return Outcome(
        U4,
        "FAIL" if noisy else "PASS",
        f"{len(noisy)} scan/pipeline line(s) in {seconds:.0f} s"
        + (f": {noisy[0][:120]}" if noisy else ""),
    )


def _diff(before: Any, after: Any, at: str = "") -> list[str]:
    """Where two JSON-shaped values differ, as paths (first few only)."""
    if isinstance(before, dict) and isinstance(after, dict):
        return [
            p
            for k in sorted(set(before) | set(after), key=str)
            for p in _diff(before.get(k), after.get(k), f"{at}.{k}")
        ]
    if isinstance(before, list) and isinstance(after, list):
        if len(before) != len(after):
            return [f"{at}: {len(before)} -> {len(after)} items"]
        return [
            p
            for i, (b, a) in enumerate(zip(before, after))
            for p in _diff(b, a, f"{at}[{i}]")
        ]
    return [] if before == after else [f"{at}: {before!r} -> {after!r}"]


#: The art cache-buster: an album's newest file mtime, by design, so the
#: ``os.utime`` that U5 does moves it. Not a tag and not provenance.
MTIME_KEYS = ("art_version", "album_art_version")


def _without_mtime(row: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in MTIME_KEYS}


def check_unchanged(name: str, before: Any, after: Any) -> Outcome:
    if not before:
        return Outcome(name, "FAIL", "not measured: nothing to compare")
    changed = _diff(before, after)
    if changed:
        return Outcome(name, "FAIL", f"the rescan changed {'; '.join(changed[:4])}")
    return Outcome(name, "PASS", "unchanged")


def check_release(tracks: Sequence[Track]) -> Outcome:
    bad = [
        f"{t['title']}: {t['mb_release_id']} ({t['sources'].get('mb_release_id')})"
        for t in tracks
        if t["mb_release_id"] != RELEASE_Y or t["sources"].get("mb_release_id") != "mb"
    ]
    if not tracks:
        return Outcome(U6A, "FAIL", "no tracks")
    return Outcome(U6A, "FAIL" if bad else "PASS", "; ".join(bad[:3]) or "Y, mb")


def check_kept_after_u6(tracks: Sequence[Track]) -> Outcome:
    problems: list[str] = []
    for t in tracks:
        for f, v in (
            ("genre", "; ".join(EDIT_GENRES)),
            ("label", EDIT_LABEL),
            ("release_date", EDIT_DATE),
        ):
            why = _kept(t, f, v)
            if why:
                problems.append(why)
        if t["title"] == SPEC_A.title(2):
            why = _kept(t, "artist", EDIT_ARTIST)
            if why:
                problems.append(why)
    if len(tracks) != SPEC_A.tracks:
        problems.append(f"{len(tracks)} tracks")
    return Outcome(U6B, "FAIL" if problems else "PASS", "; ".join(problems[:4]) or "ok")


# ---------------------------------------------------------------- the run


def _sources(db: Path, ids: Sequence[int]) -> dict[int, dict[str, str]]:
    """track id -> {field: source}; read-only, from the scratch DB."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        out: dict[int, dict[str, str]] = {i: {} for i in ids}
        for tid, field, source in con.execute(
            "SELECT track_id, field, source FROM track_tag_sources"
        ):
            if tid in out:
                out[tid][field] = source
        return out
    finally:
        con.close()


def _db_write(db: Path, sql: str, params: Sequence[Any]) -> None:
    """One statement against the scratch DB (the daemon holds it in WAL)."""
    con = sqlite3.connect(str(db), timeout=30)
    try:
        con.execute(sql, params)
        con.commit()
    finally:
        con.close()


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


class TreeRun:
    def __init__(self, label: str, code_dir: Path, scratch: Path) -> None:
        self.label = label
        self.code_dir = code_dir
        self.scratch = scratch
        self.layout = ScratchLayout(scratch / "run")
        self.db = self.layout.state / "library.db"
        self._n = 0
        self.results: dict[str, Outcome] = {}

    # -------------------------------------------------------------- helpers

    def _stage(self, name: str) -> Path:
        self._n += 1
        return self.scratch / "staged" / f"{self._n:02d}" / name

    def _drop(self, staged: Sequence[Path]) -> None:
        for item in staged:  # rename: the watcher never sees a half-written album
            item.rename(self.layout.watch / item.name)

    def _await(self, daemon: IsolatedDaemon, staged: Sequence[Path]) -> None:
        """Until every dropped item has left the watch folder, then a scan.

        The mover removes an item once its files are moved, and a failed one
        goes to errors/. Counting "Pipeline complete" lines instead let the
        loop mutant's extra imports stand in for the real ones.
        """
        errors = self.layout.watch / "errors"
        _wait(
            lambda: not any((self.layout.watch / s.name).exists() for s in staged)
            or any((errors / s.name).exists() for s in staged),
            300,
            f"{[s.name for s in staged]} to import",
        )
        # The daemon scans by itself once a pipeline completes (no log line).
        # Let that scan finish first. Overlapping scans were blamed for a lost
        # first import in controls run 2, but that was the view-rebuild race
        # (KAMP-873, fixed); the wait is kept so the run stays comparable.
        time.sleep(4.0)
        daemon.api.post("/api/v1/library/scan")

    def tracks(self, daemon: IsolatedDaemon, album: str) -> list[Track]:
        query = urllib.parse.urlencode({"album_artist": BAND, "album": album})
        if album == SPEC_A.album:
            query = urllib.parse.urlencode(
                {"album_artist": SPEC_A.release_artist, "album": album}
            )
        rows = list(daemon.api.get(f"/api/v1/tracks?{query}"))
        sources = _sources(self.db, [int(r["id"]) for r in rows])
        return [dict(r, sources=sources[int(r["id"])]) for r in rows]

    def _meta(self, daemon: IsolatedDaemon, artist: str, album: str, body: Any) -> None:
        query = urllib.parse.urlencode({"album_artist": artist, "album": album})
        daemon.api.call("PATCH", f"/api/v1/albums/meta?{query}", body)

    def _artist(self, daemon: IsolatedDaemon, track: Track) -> None:
        daemon.api.call(
            "PATCH", f"/api/v1/tracks/{track['id']}/artist", {"artist": EDIT_ARTIST}
        )

    def _files(self, root: Path) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for p in audio_files(root):
            t = read_indexable_track(p)
            if t is not None:
                out[t.title] = {
                    "artist": t.artist,
                    "genres": list(t.genres),
                    "label": t.label,
                    "release_date": t.release_date,
                    "sale_item_id": t.sale_item_id,
                }
        return out

    def _snapshot(self, daemon: IsolatedDaemon) -> Any:
        # /api/v1/tracks needs an album; these are every album the run made.
        tracks = [
            t
            for album in (SPEC_A.album, *TAGGED_RELEASES)
            for t in self.tracks(daemon, album)
        ]
        albums = list(daemon.api.get("/api/v1/albums"))
        sources = _sources(self.db, [int(t["id"]) for t in tracks])
        return {
            "tracks": {str(t["id"]): _without_mtime(t) for t in tracks},
            "albums": [_without_mtime(a) for a in albums],
            "sources": {str(k): v for k, v in sources.items()},
        }

    # -------------------------------------------------------------- phases

    def run(self) -> list[Outcome]:
        # On self, so a crash in a later phase keeps the checks already made.
        r = self.results = {}
        with ExitStack() as stack:
            standin = stack.enter_context(StandInMusicBrainz(catalogue()))
            cache = stack.enter_context(
                MusicBrainzCache(
                    self.scratch / "cache",
                    offline=False,
                    upstream=standin.url,
                    user_agent=STANDIN_UA,
                    min_interval=0.0,
                )
            )
            server = stack.enter_context(CacheServer(cache))
            daemon = stack.enter_context(
                _Daemon(
                    self.layout,
                    code_dir=self.code_dir,
                    mb_host=f"127.0.0.1:{server.port}",
                )
            )
            log = daemon.log
            lib = daemon.library_root

            # Phase 1: the first imports.
            staged = [self._stage(SPEC_A.album)]
            write_lookup_album(staged[0], 4, recordings=True)
            for album in ("Keep Check Bravo", "Keep Check Charlie", "Keep Check Delta"):
                staged.append(self._stage(album))
                write_tagged_album(
                    staged[-1], album, tracks=3 if "Bravo" in album else 2
                )
            self._drop(staged)
            self._await(daemon, staged)
            a1 = self.tracks(daemon, SPEC_A.album)
            ids_a = {str(t["title"]): int(t["id"]) for t in a1}
            recordings_a = {str(t["title"]): t["mb_recording_id"] for t in a1}

            # Phase 2: the user's edits, through the real endpoints.
            for t in a1:
                if t["title"] == SPEC_A.title(2):
                    self._artist(daemon, t)
            self._meta(
                daemon,
                SPEC_A.release_artist,
                SPEC_A.album,
                {"genres": EDIT_GENRES, "label": EDIT_LABEL, "release_date": EDIT_DATE},
            )
            b1 = self.tracks(daemon, "Keep Check Bravo")
            for t in b1:
                if t["title"] == "Keep Check Bravo Song 1":
                    self._artist(daemon, t)
            for album in ("Keep Check Charlie", "Keep Check Delta"):
                self._meta(daemon, BAND, album, {"label": EDIT_LABEL})
            # Guard (b)'s setup: D linked to a purchase by its album row.
            _db_write(
                self.db,
                "INSERT OR IGNORE INTO bandcamp_collection (sale_item_id, item_type,"
                " band_name, item_title, mode, added_at) VALUES (?, 'p', ?, ?,"
                " 'local', 0)",
                (SALE_D, BAND, "Keep Check Delta"),
            )
            _db_write(
                self.db,
                "UPDATE albums SET sale_item_id = ? WHERE album = ?",
                (SALE_D, "Keep Check Delta"),
            )

            # Phase 3: the re-drops.
            staged = [self._stage(SPEC_A.album)]
            write_lookup_album(staged[0], 5)
            staged.append(self._stage("Keep Check Bravo"))
            write_tagged_album(staged[-1], "Keep Check Bravo", tracks=3)
            staged.append(self._stage("Keep Check Charlie"))
            write_tagged_album(staged[-1], "Keep Check Charlie", label="Download Label")
            staged.append(self._stage("Keep Check Delta"))
            write_tagged_album(staged[-1], "Keep Check Delta", label="Second Rip Label")
            c_item = self.layout.watch / "Keep Check Charlie"
            for path in {str(c_item), os.path.realpath(c_item)}:
                _db_write(
                    self.db,
                    "INSERT OR REPLACE INTO pending_ingest (artifact_path,"
                    " sale_item_id, tralbum_id, created_at) VALUES (?, ?, '', ?)",
                    (path, SALE_C, time.time()),
                )
            d_linked = self._album_sale(SALE_D)
            self._drop(staged)
            self._await(daemon, staged)
            files = self._files(lib)
            a2 = self.tracks(daemon, SPEC_A.album)
            r[U1] = check_u1(a2, files, ids_a, recordings_a)
            r[U2] = check_u2(
                self.tracks(daemon, "Keep Check Bravo"), "Keep Check Bravo Song 1"
            )
            c_stamped = all(
                files.get(f"Keep Check Charlie Song {i}", {}).get("sale_item_id")
                == SALE_C
                for i in (1, 2)
            )
            r[U3A] = check_label(
                U3A,
                [t["label"] for t in self.tracks(daemon, "Keep Check Charlie")],
                "Download Label",
                None if c_stamped else "the download path never ran (no sale id)",
            )
            r[U3B] = check_label(
                U3B,
                [t["label"] for t in self.tracks(daemon, "Keep Check Delta")],
                "Second Rip Label",
                None if d_linked else "D was not linked to a purchase",
            )

            # Phase 4 (U6): the user's release id X, then a re-drop finds Y.
            self._meta(
                daemon,
                SPEC_A.release_artist,
                SPEC_A.album,
                {"mb_release_id": RELEASE_X},
            )
            staged = [self._stage(SPEC_A.album)]
            write_lookup_album(staged[0], 5)
            self._drop(staged)
            self._await(daemon, staged)
            a3 = self.tracks(daemon, SPEC_A.album)
            r[U6A] = check_release(a3)
            r[U6B] = check_kept_after_u6(a3)

            # Phase 5 (U4): quiet. Let the last import's debounced scan land.
            time.sleep(10.0)
            mark = log.mark()
            time.sleep(30.0)
            r[U4] = check_quiet(log.lines_since(mark), 30.0)

            # Phase 6 (U5): bump every mtime and rescan.
            before = self._snapshot(daemon)
            for p in audio_files(lib):
                st = p.stat()
                os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
            daemon.api.post("/api/v1/library/scan")
            r[U5] = check_unchanged(U5, before, self._snapshot(daemon))

            connects = read_connects(self.layout.markers)
            guarded = {
                int(p.name.rsplit(".", 1)[1])
                for p in self.layout.markers.glob("harness-loaded.*")
            }
        reached = {int(c["pid"]) for c in connects}
        unguarded = sorted(reached - guarded)
        upstream_ok = cache.upstream == standin.url and all(
            ua == STANDIN_UA for ua in standin.user_agents
        )
        r[U7] = Outcome(
            U7,
            "PASS" if reached and not unguarded and upstream_ok else "FAIL",
            f"{len(reached)} pids reached the cache, unguarded {unguarded},"
            f" stand-in upstream only: {upstream_ok}",
        )
        return [r[name] for name in CHECKS]

    def _album_sale(self, sale: str) -> bool:
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=30)
        try:
            row = con.execute(
                "SELECT COUNT(*) FROM albums WHERE sale_item_id = ?", (sale,)
            ).fetchone()
            return bool(row and row[0])
        finally:
            con.close()


def run_label(label: str, scratch: Path) -> list[Outcome]:
    print(f"[{label}] starting", flush=True)
    with _tree(label, scratch) as code:
        run = TreeRun(label, code, scratch / label.replace("/", "-"))
        try:
            outcomes = run.run()
        except Exception as exc:  # noqa: BLE001 - a crash fails what's left
            crashed = f"run crashed: {type(exc).__name__}: {exc}"
            outcomes = [
                run.results.get(n) or Outcome(n, "FAIL", crashed) for n in CHECKS
            ]
    for o in outcomes:
        print(f"  [{label}] {o.result:4}  {o.name}: {o.detail}", flush=True)
    return outcomes


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--tree", choices=sorted(EXPECTED_FAILURES))
    group.add_argument("--controls", action="store_true")
    ap.add_argument("--scratch", type=Path, default=None)
    args = ap.parse_args(argv)
    scratch = (
        args.scratch or Path(tempfile.mkdtemp(prefix="kamp-868-keep-"))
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
        failed = [o.name for o in results[args.tree] if not o.passed]
        expected = EXPECTED_FAILURES[args.tree]
        print(f"[{args.tree}] failed {failed}, expected {sorted(expected)}")
        return 0 if set(failed) == expected else 1
    check_controls(results, EXPECTED_FAILURES, expected_names=CHECKS)
    print("KAMP-868 harness: every tree failed exactly what it must")
    return 0


if __name__ == "__main__":
    sys.exit(main())
