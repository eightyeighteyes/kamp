"""KAMP-863 harness: Re-check decides by evidence, over a real daemon.

A real daemon (``IsolatedDaemon``, scratch state, refuses a taken 47483)
with every process pointed at the tag-compare stand-in MusicBrainz behind a
scratch ``CacheServer`` (counts every request, can force a status), netguard,
and ``KAMP_HARNESS_MB_INNER_RETRIES=1`` (the KAMP-862 setup). The albums are
written straight into the scratch library and scanned, never imported, as a
library an older release left would be. The harness drives
``/api/v1/albums/recheck`` and ``/api/v1/reviews`` over HTTP and runs the
real ``kamp recheck`` against the daemon, then reads files and the DB back.
The musicbrainzngs rate limit stays on (1 request/s), so the latency rows
are real-rate numbers.

    python -m scripts.harness.examples.kamp863_recheck_evidence --tree branch
    python -m scripts.harness.examples.kamp863_recheck_evidence --controls

Albums (folder order is the CLI's unit order):

- C1 catalogued, no MusicBrainz ids: auto-fix by search.
- C2 catalogued, track 2 dated 1987: fix and flag ``year_conflict``.
- C3 not catalogued, track 2 dated 1987: hold ``no_match_found``, local repair.
- C4 every file claims its release MBID, lower-case titles: auto-fix by MBID.
- C5 catalogued; track 1's artist set by the user (the PATCH endpoint).
- C6 owned on Bandcamp (``albums.sale_item_id``): skipped before any lookup.
- C7 claims its MBID; its lookup is forced to 503 in E7 only.
- C8 catalogued, every length 40 s off: hold ``low_confidence_match`` with a
  ranked release (a hold that has MusicBrainz values it must not write).

Checks (a check that can't run is a FAIL, never a skip):

- E1 previews: outcome and reasons per album, C6 skipped with no request;
  no file's mtime moved and no review row exists afterwards.
- E2 apply C1, C2, C3, C4, C8: zero MusicBrainz requests, and each file
  holds every previewed value.
- E3 C2 and C3 have open reviews with their reasons, C2's with candidates,
  C1 none; undo of C2 through the Review API restores the pre-Re-check tags.
- E4 C8 (and C3) carry no MusicBrainz ids after apply; C3's local repair
  landed.
- E5 C5's artist change is ``user: true``; apply overwrites it; provenance
  reads ``mb``.
- E6 a UI preview, then ``kamp recheck --all --apply`` finishes (exit 0, no
  expired preview); the pre-CLI UI token still applies (200); a UI preview
  of C4 during the run answers within C4's single-preview time + 2 s.
- E7 C7 with its lookup forced to 503: the preview says
  ``musicbrainz.available=false`` with ``retry_after``; a second preview in
  the cooldown sends nothing; apply writes the local repair and a hold
  review ``lookup_failed``.
- E8 latency: wall time and requests per preview path (C1 search, C4 by
  MBID, C3 no match, C7 in the cooldown), with the production estimate
  (requests x 1 s); a looked-up album with 0 requests, or a cooldown
  preview with any, is a FAIL.
- E9 at most one "Library change detected" per apply; ``tracks`` agrees
  with the files; after ``os.utime`` + rescan C2's review is still open.

Positive controls (``--controls``; mutants in a worktree of HEAD, each edit
matching exactly once, plus origin/main): see MUTANTS and
EXPECTED_FAILURES, written before the first run.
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
from typing import Any, Iterator, Sequence

from ..api import ApiError
from ..controls import Outcome, check_controls, worktree
from ..daemon import IsolatedDaemon
from ..isolation import REPO_ROOT, ScratchLayout
from ..process import ProcessTree
from ..tagcompare.evidence import _LENGTHS_MS, EvidenceControl, _mbid, _release_obj
from ..tagcompare.mbcache import CacheServer, MusicBrainzCache
from ..tagcompare.reader import audio_files, read_tags, write_mp3_tags, write_silent_mp3
from ..tagcompare.standin import Catalogue, StandInMusicBrainz
from . import kamp862_pipeline_decides as k862
from .kamp861_mb_broker import STANDIN_UA, _wait
from kamp_core.album_tags import TrackTags


def _spec(name: str, n: int, album: str) -> EvidenceControl:
    return EvidenceControl(name, n, album, "")


C1 = _spec("C1", 71, "Recheck 1 Clean Sweep")
C2 = _spec("C2", 72, "Recheck 2 Year Apart")
C3 = _spec("C3", 73, "Recheck 3 Nowhere Found")
C4 = _spec("C4", 74, "Recheck 4 Picard Five")
C5 = _spec("C5", 75, "Recheck 5 User Edit")
C6 = _spec("C6", 76, "Recheck 6 Bought Copy")
C7 = _spec("C7", 77, "Recheck 7 Unreachable")
C8 = _spec("C8", 78, "Recheck 8 Long Takes")
ALBUMS = (C1, C2, C3, C4, C5, C6, C7, C8)
CATALOGUED = (C1, C2, C4, C5, C6, C7, C8)
CLAIMED = (C4, C7)
DATED_1987 = (C2, C3)
#: The artist the user sets on C5's first track.
USER_ARTIST = "Recheck Own Artist"
SALE_C6 = "863006"
#: Seconds per MusicBrainz request in production (the 1/s limit).
PER_REQUEST_S = 1.0


class Forcing:
    """The cache's forced status: C7's lookup answers 503 once armed (E7)."""

    armed = False

    def __call__(self, key: str) -> int:
        if self.armed and key.startswith(f"/ws/2/release/{_mbid(C7.release)}"):
            return 503
        return 0


def catalogue() -> Catalogue:
    return Catalogue.of([_release_obj(s, s.release) for s in CATALOGUED])


def write_files(
    spec: EvidenceControl,
    dest: Path,
    *,
    album: str | None = None,
    lower_titles: bool = False,
    longer_ms: int = 0,
    dated_1987: bool = False,
    claimed: bool = False,
) -> None:
    """*spec*'s silent MP3s, agreeing with its release except where told; no
    recording ids anywhere. *dated_1987* is track 2's date; *claimed* gives
    every file the release's MBID. KAMP-884 writes its albums with it too."""
    for i in range(1, spec.tracks + 1):
        path = dest / f"{i:02d} - {spec.title(i)}.mp3"
        write_silent_mp3(path, _LENGTHS_MS[i - 1] + longer_ms)
        write_mp3_tags(
            path,
            TrackTags(
                rel_path="",
                album=album or spec.album,
                album_artist=spec.release_artist,
                artist=spec.release_artist,
                title=spec.title(i).lower() if lower_titles else spec.title(i),
                track_number=i,
                track_total=spec.tracks,
                date="1987" if dated_1987 and i == 2 else "2010-06-01",
                release_mbid=_mbid(spec.release) if claimed else "",
            ),
        )


def write_album(spec: EvidenceControl, dest: Path) -> None:
    write_files(
        spec,
        dest,
        lower_titles=spec is C4,
        longer_ms=40_000 if spec is C8 else 0,
        dated_1987=spec in DATED_1987,
        claimed=spec in CLAIMED,
    )


CHECKS = ["E1", "E2", "E3", "E4", "E5", "E6", "E7", "E8", "E9"]

MAIN_TREE = "origin/main"

#: label -> [(file, old, new)]; each ``old`` must occur exactly once at HEAD.
MUTANTS: dict[str, list[tuple[str, str, str]]] = {
    # The apply child looks the album up again (its own client, through the
    # harness cache) instead of using the preview's.
    "mutant-apply-relooks": [
        (
            "kamp_daemon/recheck_worker.py",
            "    result = apply_unit(unit, expected_token=token, locked_paths=locked,"
            " lookup=lookup)\n",
            "    from kamp_core.recheck import plan_unit as _p\n"
            "\n"
            "    lookup = _look_up(unit, _p(unit), mb_endpoint=None, priority='batch')\n"
            "    result = apply_unit(unit, expected_token=token, locked_paths=locked,"
            " lookup=lookup)\n",
        )
    ],
    "mutant-no-review": [
        (
            "kamp_core/recheck_apply.py",
            '        review = out.get("review")\n',
            "        review = None\n",
        )
    ],
    # A hold plans MusicBrainz's values as if it were a fix.
    "mutant-hold-writes-release": [
        (
            "kamp_core/recheck.py",
            "    mb_changes, overwritten = _mb_changes(root, decision, lookup)\n",
            "    mb_changes, overwritten = _mb_changes(\n"
            '        root, type("D", (), {"mb_values": ae._mb_values(evidence)[0]})(),'
            " lookup\n"
            "    )\n",
        )
    ],
    "mutant-no-user-flag": [
        (
            "kamp_core/server.py",
            "        mark_user_edits(data, {rel: sources.get(tid, {}) for rel, tid in"
            " ids.items()})\n",
            "        pass\n",
        )
    ],
    # Origin ignored: a UI preview lands in the CLI's small pool.
    "mutant-shared-pool": [
        (
            "kamp_core/server.py",
            '                data["token"], unit=unit, lookup=lookup, plan=data,'
            " origin=origin\n",
            '                data["token"], unit=unit, lookup=lookup, plan=data,'
            ' origin="cli"\n',
        )
    ],
    "mutant-no-cooldown": [
        (
            "kamp_core/server.py",
            "        left = mb_gate.retry_after()\n",
            "        left = 0.0\n",
        )
    ],
}

#: Written before the first run, each tree walked through the checks:
#: - origin/main: no outcome, no lookup, no review, no cooldown, no user
#:   mark, no musicbrainz key: E1, E2 (no MusicBrainz value previewed),
#:   E3, E5, E7, E8, E9 (no review to stay open). E4 passes (main writes no
#:   MusicBrainz data and repairs locally); E6 passes (local plans).
#: - apply relooks: E2's applies send requests. (First controls run: E7
#:   too, which the walk-through missed. Its offline apply re-asks the
#:   forced-503 lookup in the apply child, whose own client retries past the
#:   harness client's timeout: the same mistake, seen from the cooldown row.)
#: - no review: E3 (no rows), E7 (no hold review), E9 (C2's review).
#: - hold writes release: E4 (C8 gets ids).
#: - no user flag: E5.
#: - shared pool: E6 (the UI token is evicted by the CLI run). (First
#:   controls run: E1's seven UI previews already overflow a pool of two, so
#:   E2's applies meet preview_expired and E3, E4 and E9, which read what
#:   E2 applied, fail with it. E6 still fails on its own reason.)
#: - no cooldown: E7 (the second preview asks), E8 (the cooldown row asks).
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    MAIN_TREE: {"E1", "E2", "E3", "E5", "E7", "E8", "E9"},
    "mutant-apply-relooks": {"E2", "E7"},
    "mutant-no-review": {"E3", "E7", "E9"},
    "mutant-hold-writes-release": {"E4"},
    "mutant-no-user-flag": {"E5"},
    "mutant-shared-pool": {"E2", "E3", "E4", "E6", "E9"},
    "mutant-no-cooldown": {"E7", "E8"},
}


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


def _outcome(name: str, problems: Sequence[str], ok: str = "ok") -> Outcome:
    return Outcome(name, "FAIL" if problems else "PASS", "; ".join(problems) or ok)


def _call(daemon: IsolatedDaemon, method: str, path: str, body: Any = None) -> Any:
    """(status, body) for any answer, so a refusal is a value, not a crash."""
    try:
        return 200, daemon.api.call(
            method, path, body if body is not None or method == "GET" else {}
        )
    except ApiError as exc:
        try:
            return exc.status, json.loads(exc.body)
        except ValueError:
            return exc.status, {"raw": exc.body}


def _q(spec: EvidenceControl, **extra: str) -> str:
    return urllib.parse.urlencode(
        {"album_artist": spec.release_artist, "album": spec.album, **extra}
    )


class RecheckRun:
    """One daemon run: write and scan the albums, then every check."""

    def __init__(self, label: str, code_dir: Path, scratch: Path) -> None:
        self.label = label
        self.code_dir = code_dir
        self.scratch = scratch
        self.layout = ScratchLayout(scratch / "run")
        self.db = k862.Db(self.layout.state / "library.db")
        self.results: dict[str, Outcome] = {}
        self.previews: dict[str, Any] = {}
        self.timing: dict[str, tuple[float, int]] = {}
        self.forcing = Forcing()

    # ------------------------------------------------------------ helpers

    def _files(self, spec: EvidenceControl) -> list[Path]:
        return sorted(p for p in audio_files(self.lib) if spec.album in str(p))

    def _tags(self, spec: EvidenceControl) -> list[TrackTags]:
        return [read_tags(p, p.name) for p in self._files(spec)]

    def _preview(
        self, daemon: IsolatedDaemon, spec: EvidenceControl, origin: str = "ui"
    ) -> tuple[int, Any, float, int]:
        before = len(self.server.requests)
        start = time.monotonic()
        status, body = _call(
            daemon, "POST", f"/api/v1/albums/recheck/preview?{_q(spec, origin=origin)}"
        )
        return (
            status,
            body,
            time.monotonic() - start,
            len(self.server.requests) - before,
        )

    def _apply(self, daemon: IsolatedDaemon, spec: EvidenceControl, token: str) -> Any:
        return _call(
            daemon,
            "POST",
            "/api/v1/albums/recheck/apply",
            {"album_artist": spec.release_artist, "album": spec.album, "token": token},
        )

    def _reviews(self, spec: EvidenceControl) -> list[dict[str, Any]]:
        try:
            return self.db.reviews(spec.album)
        except LookupError:
            return []

    def _open(self, spec: EvidenceControl) -> list[dict[str, Any]]:
        return [r for r in self._reviews(spec) if r["status"] == "open"]

    def _write_db(self, sql: str, params: Sequence[Any]) -> None:
        con = sqlite3.connect(str(self.db.path), timeout=30)
        try:
            con.execute(sql, params)
            con.commit()
        finally:
            con.close()

    def _scan(self, daemon: IsolatedDaemon) -> None:
        daemon.api.post("/api/v1/library/scan")
        time.sleep(2.0)

    # ------------------------------------------------------------ the run

    def run(self) -> list[Outcome]:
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
                    force=self.forcing,
                )
            )
            self.server = stack.enter_context(CacheServer(cache))
            daemon = stack.enter_context(
                k862._Daemon(
                    self.layout,
                    code_dir=self.code_dir,
                    mb_host=f"127.0.0.1:{self.server.port}",
                    retries="1",
                )
            )
            self.lib = daemon.library_root
            for spec in ALBUMS:
                write_album(spec, self.lib / spec.release_artist / spec.album)
            self._scan(daemon)
            _wait(
                lambda: all(len(self.db.tracks(s.album)) == s.tracks for s in ALBUMS),
                60,
                "the scan",
            )
            self._write_db(
                "UPDATE albums SET sale_item_id = ? WHERE album = ?",
                (SALE_C6, C6.album),
            )
            self._set_user_artist(daemon)
            for name, check in (
                ("E1", self._e1),
                ("E2", self._e2),
                ("E3", self._e3),
                ("E4", self._e4),
                ("E5", self._e5),
                ("E6", self._e6),
                ("E7", self._e7),
                ("E8", self._e8),
                ("E9", self._e9),
            ):
                try:
                    r[name] = check(daemon)
                except Exception as exc:  # noqa: BLE001 - a crash fails the row
                    r[name] = Outcome(name, "FAIL", f"{type(exc).__name__}: {exc}")
                print(f"    {name} done: {r[name].result}", flush=True)
        return [r.get(n) or Outcome(n, "FAIL", "never checked") for n in CHECKS]

    def _set_user_artist(self, daemon: IsolatedDaemon) -> None:
        row = next(t for t in self.db.tracks(C5.album) if t["track_number"] == 1)
        _call(
            daemon,
            "PATCH",
            f"/api/v1/tracks/{row['id']}/artist",
            {"artist": USER_ARTIST},
        )
        # The edit endpoints leave the stored mtime behind (KAMP-845).
        self._scan(daemon)

    # ------------------------------------------------------------ the rows

    def _e1(self, daemon: IsolatedDaemon) -> Outcome:
        want = {
            "C1": ("auto_fix", None),
            "C2": ("fix_and_flag", "year_conflict"),
            "C3": ("hold", "no_match_found"),
            "C4": ("auto_fix", None),
            "C5": ("auto_fix", None),
            "C8": ("hold", "low_confidence_match"),
        }
        mtimes = {p: p.stat().st_mtime_ns for p in audio_files(self.lib)}
        problems: list[str] = []
        for spec in ALBUMS:
            if spec is C7:
                continue
            status, body, took, asked = self._preview(daemon, spec)
            self.previews[spec.name] = body
            self.timing.setdefault(spec.name, (took, asked))
            if status != 200:
                problems.append(f"{spec.name} preview -> {status}")
                continue
            if spec is C6:
                if body.get("skip") != "bandcamp" or asked:
                    problems.append(f"C6 skip {body.get('skip')}, {asked} request(s)")
                continue
            outcome, reason = want[spec.name]
            codes = [x["code"] for x in body.get("reasons", [])]
            if body.get("outcome") != outcome:
                problems.append(f"{spec.name} outcome {body.get('outcome')!r}")
            if reason is not None and reason not in codes:
                problems.append(f"{spec.name} reasons {codes}")
            if any(not x.get("text") for x in body.get("reasons", [])):
                problems.append(f"{spec.name} a reason without words")
        if C4.name in self.previews:
            release = self.previews[C4.name].get("release") or {}
            if release.get("source") != "mbid":
                problems.append(f"C4 source {release.get('source')!r}")
        moved = [p.name for p, m in mtimes.items() if p.stat().st_mtime_ns != m]
        if moved:
            problems.append(f"preview moved mtimes: {moved[:3]}")
        rows = sum(len(self._reviews(s)) for s in ALBUMS)
        if rows:
            problems.append(f"{rows} review row(s) after previews only")
        return _outcome("E1", problems, "outcomes and reasons as expected")

    def _e2(self, daemon: IsolatedDaemon) -> Outcome:
        problems: list[str] = []
        self.before_apply = {s.name: self._tags(s) for s in ALBUMS}
        self.scan_counts: list[int] = []
        mb_changes = 0
        for spec in (C1, C2, C3, C4, C8):
            body = self.previews.get(spec.name) or {}
            mark = daemon.log.mark()
            before = len(self.server.requests)
            status, result = self._apply(daemon, spec, str(body.get("token")))
            asked = len(self.server.requests) - before
            time.sleep(4.0)
            self.scan_counts.append(
                len(daemon.log.lines_since(mark, "Library change detected"))
            )
            if status != 200:
                problems.append(f"{spec.name} apply -> {status} {str(result)[:120]}")
                continue
            if asked:
                problems.append(f"{spec.name} apply sent {asked} request(s)")
            by_name = {t.rel_path: t for t in self._tags(spec)}
            for f in body.get("files", []):
                tags = by_name.get(Path(f["path"]).name)
                for c in f["changes"]:
                    mb_changes += c.get("source") == "musicbrainz"
                    got = getattr(tags, c["field"], None) if tags else None
                    if got is not None and got != c["new"]:
                        problems.append(
                            f"{spec.name} {f['path']} {c['field']} {got!r}"
                            f" != {c['new']!r}"
                        )
        if not mb_changes:
            problems.append("no MusicBrainz change was previewed")
        return _outcome("E2", problems[:4], f"0 requests, {mb_changes} MB values")

    def _e9_review_survives_rescan(self, daemon: IsolatedDaemon) -> list[str]:
        for p in self._files(C2):
            st = p.stat()
            os.utime(p, (st.st_atime, st.st_mtime + 2))
        self._scan(daemon)
        time.sleep(2.0)
        return [] if self._open(C2) else ["C2's review not open after a rescan"]

    def _e3(self, daemon: IsolatedDaemon) -> Outcome:
        problems: list[str] = []
        c2, c3 = self._open(C2), self._open(C3)
        if len(c2) != 1 or "year_conflict" not in c2[0]["reasons"]:
            problems.append(f"C2 reviews {[(x['outcome'], x['reasons']) for x in c2]}")
        if len(c3) != 1 or "no_match_found" not in c3[0]["reasons"]:
            problems.append(f"C3 reviews {[(x['outcome'], x['reasons']) for x in c3]}")
        if self._reviews(C1):
            problems.append("C1 (auto-fix) has a review")
        self.e9_rescan = self._e9_review_survives_rescan(daemon) if c2 else ["no C2"]
        if c2:
            rid = c2[0]["id"]
            _, item = _call(daemon, "GET", f"/api/v1/reviews/{rid}")
            if not item.get("candidates"):
                problems.append("C2's review has no candidates")
            status, body = _call(daemon, "POST", f"/api/v1/reviews/{rid}/undo")
            if status != 200:
                problems.append(f"undo -> {status} {str(body)[:120]}")
            want = [
                (t.title, t.date, t.release_mbid, t.recording_mbid)
                for t in self.before_apply["C2"]
            ]
            got = [
                (t.title, t.date, t.release_mbid, t.recording_mbid)
                for t in self._tags(C2)
            ]
            if got != want:
                problems.append("undo did not restore C2's pre-Re-check tags")
        return _outcome("E3", problems, "reviews for C2/C3, undo restored C2")

    def _e4(self, daemon: IsolatedDaemon) -> Outcome:
        problems: list[str] = []
        for spec in (C8, C3):
            leaked = [
                t.rel_path
                for t in self._tags(spec)
                if t.release_mbid or t.recording_mbid
            ]
            if leaked:
                problems.append(f"{spec.name} MusicBrainz ids on {leaked[:2]}")
        dates = {t.date for t in self._tags(C3)}
        if dates != {"2010-06-01"}:
            problems.append(f"C3 dates {sorted(dates)} (local repair missing)")
        return _outcome("E4", problems, "holds wrote no MusicBrainz data")

    def _e5(self, daemon: IsolatedDaemon) -> Outcome:
        status, body, _, _ = self._preview(daemon, C5)
        problems: list[str] = []
        if status != 200:
            return _outcome("E5", [f"preview -> {status}"])
        first = next((f for f in body.get("files", []) if "01 - " in f["path"]), None)
        change = next(
            (c for c in (first or {}).get("changes", []) if c["field"] == "artist"),
            None,
        )
        if change is None or change.get("user") is not True:
            problems.append(f"artist change {change}")
        others = [
            c for f in body.get("files", []) for c in f["changes"] if c.get("user")
        ]
        if len(others) != 1:
            problems.append(f"{len(others)} changes marked user")
        status, _ = self._apply(daemon, C5, str(body.get("token")))
        if status != 200:
            problems.append(f"apply -> {status}")
        tags = self._tags(C5)
        if tags and tags[0].artist != C5.release_artist:
            problems.append(f"artist on disk {tags[0].artist!r}")
        row = next(t for t in self.db.tracks(C5.album) if t["track_number"] == 1)
        src = self.db.rows(
            "SELECT source FROM track_tag_sources WHERE track_id = ? AND field = ?",
            (row["id"], "artist"),
        )
        if [s["source"] for s in src] != ["mb"]:
            problems.append(f"artist source {[s['source'] for s in src]}")
        return _outcome("E5", problems, "user edit shown, overwritten, source mb")

    def _e6(self, daemon: IsolatedDaemon) -> Outcome:
        problems: list[str] = []
        status, ui, _, _ = self._preview(daemon, C1)
        if status != 200:
            return _outcome("E6", [f"UI preview -> {status}"])
        assert daemon.port is not None
        mark = daemon.log.mark()
        cli = ProcessTree(
            [
                sys.executable,
                "-m",
                "kamp_daemon",
                "recheck",
                "--all",
                "--apply",
                "--daemon-url",
                f"http://127.0.0.1:{daemon.port}",
            ],
            cwd=self.code_dir,
            env=daemon.env,
            log_path=self.layout.logs / "recheck-cli.out",
        ).start()
        try:
            _wait(
                lambda: bool(daemon.log.lines_since(mark, "origin=cli")),
                120,
                "the CLI's first preview",
            )
            status, _, took, _ = self._preview(daemon, C4)
            budget = self.timing.get("C4", (0.0, 0))[0] + 2.0
            if status != 200:
                problems.append(f"UI preview during the run -> {status}")
            elif took > budget:
                problems.append(f"UI preview took {took:.1f} s, budget {budget:.1f} s")
            self.ui_during_cli = took
            _wait(lambda: cli.poll() is not None, 600, "kamp recheck to finish")
            code = cli.poll()
        finally:
            cli.stop()
        out = (self.layout.logs / "recheck-cli.out").read_text(errors="replace")
        if code != 0:
            problems.append(f"kamp recheck exit {code}: {out[-300:]}")
        if "expired" in out or "changed since the preview" in out:
            problems.append("the CLI met an expired or stale preview")
        status, body = self._apply(daemon, C1, str(ui.get("token")))
        if status != 200:
            problems.append(f"pre-CLI UI token -> {status} {str(body)[:100]}")
        return _outcome(
            "E6", problems, f"CLI done, UI preview during it {self.ui_during_cli:.1f} s"
        )

    def _e7(self, daemon: IsolatedDaemon) -> Outcome:
        from kamp_core.tag_writer import write_track_fields

        problems: list[str] = []
        write_track_fields(self._files(C7)[1], {"date": "1987"})
        self._scan(daemon)
        self.forcing.armed = True
        try:
            status, first, took, asked = self._preview(daemon, C7)
            mb = (first or {}).get("musicbrainz") or {}
            if status != 200 or mb.get("available") is not False:
                problems.append(f"first preview {status} musicbrainz={mb}")
            if not mb.get("retry_after"):
                problems.append("no retry_after")
            status, second, took2, asked2 = self._preview(daemon, C7)
            self.timing["C7-cooldown"] = (took2, asked2)
            if asked2:
                problems.append(f"the cooldown preview sent {asked2} request(s)")
            token = str((second or {}).get("token"))
            status, result = self._apply(daemon, C7, token)
            if status != 200:
                problems.append(f"apply -> {status} {str(result)[:120]}")
        finally:
            self.forcing.armed = False
        if {t.date for t in self._tags(C7)} != {"2010-06-01"}:
            problems.append("the local repair did not land")
        held = self._open(C7)
        if not held or "lookup_failed" not in held[-1]["reasons"]:
            problems.append(
                f"C7 reviews {[(x['outcome'], x['reasons']) for x in held]}"
            )
        return _outcome("E7", problems, f"503 then nothing sent ({asked} first)")

    def _e8(self, daemon: IsolatedDaemon) -> Outcome:
        problems: list[str] = []
        rows = []
        for name, path in (
            ("C1", "search"),
            ("C4", "by MBID"),
            ("C3", "no match"),
            ("C7-cooldown", "cooldown"),
        ):
            took, asked = self.timing.get(name, (-1.0, -1))
            rows.append(
                f"{name} {path}: {took:.1f} s, {asked} req"
                f" (production ~{asked * PER_REQUEST_S:.0f} s)"
            )
            if name == "C7-cooldown":
                if asked != 0:
                    problems.append(f"cooldown preview sent {asked}")
            elif asked <= 0:
                problems.append(f"{name} looked up with {asked} requests")
        (self.scratch / "latency.json").write_text(
            json.dumps(self.timing, indent=1), encoding="utf-8"
        )
        return _outcome("E8", problems + rows if problems else [], "; ".join(rows))

    def _e9(self, daemon: IsolatedDaemon) -> Outcome:
        problems = list(getattr(self, "e9_rescan", ["never checked"]))
        many = [n for n in getattr(self, "scan_counts", []) if n > 1]
        if many:
            problems.append(f"applies with {many} scans")
        for spec in (C1, C4):
            disk = [t.title for t in self._tags(spec)]
            db = [row["title"] for row in self.db.tracks(spec.album)]
            if disk != db:
                problems.append(f"{spec.name} tracks disagree with files")
        return _outcome("E9", problems, f"scans per apply {self.scan_counts}")


def run_label(label: str, scratch: Path) -> list[Outcome]:
    print(f"[{label}] starting", flush=True)
    with _tree(label, scratch) as code:
        run = RecheckRun(label, code, scratch / label.replace("/", "-"))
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
    ap.add_argument("--only", nargs="*", default=None, help="with --controls")
    ap.add_argument("--scratch", type=Path, default=None)
    args = ap.parse_args(argv)
    scratch = (
        args.scratch or Path(tempfile.mkdtemp(prefix="kamp-863-recheck-"))
    ).resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    print(f"scratch: {scratch} (kept)", flush=True)
    labels = list(EXPECTED_FAILURES) if args.controls else [args.tree]
    if args.only:
        labels = [x for x in labels if x in args.only]
    results = {label: run_label(label, scratch) for label in labels}
    (scratch / "results.json").write_text(
        json.dumps({k: [o.__dict__ for o in v] for k, v in results.items()}, indent=1),
        encoding="utf-8",
    )
    if not args.controls or args.only:
        bad = 0
        for label in labels:
            failed = {o.name for o in results[label] if not o.passed}
            expected = EXPECTED_FAILURES[label]
            bad += failed != expected
            print(f"[{label}] failed {sorted(failed)}, expected {sorted(expected)}")
        return 1 if bad else 0
    check_controls(
        results, {k: EXPECTED_FAILURES[k] for k in labels}, expected_names=CHECKS
    )
    print("KAMP-863 harness: every tree failed exactly what it must")
    return 0


if __name__ == "__main__":
    sys.exit(main())
