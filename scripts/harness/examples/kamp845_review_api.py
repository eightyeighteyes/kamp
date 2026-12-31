"""KAMP-845 harness: the Review API over a real daemon.

A real daemon (``IsolatedDaemon``, scratch state, refuses a taken 47483)
imports synthetic albums through the KAMP-862 setup: the tag-compare
stand-in MusicBrainz behind a scratch ``CacheServer``, netguard, and
``KAMP_HARNESS_MB_INNER_RETRIES=1`` (musicbrainzngs's own tries per broker
call). The harness then drives ``/api/v1/reviews`` over HTTP only, as the
Needs Review view will, and reads the files and the scratch DB back.

    python -m scripts.harness.examples.kamp845_review_api --tree branch
    python -m scripts.harness.examples.kamp845_review_api --controls

Albums (held = every length 40 s off, so the ranked release is stored but
rejected; KAMP-862's H3b shape):

- RA, RP, RS, RD, RU held ``low_confidence_match``; RN not in the
  catalogue (``no_match_found``); RF fixed and flagged ``year_conflict``.

Checks (one each; a check that can't run is a FAIL, never a skip):

- R1 list + count: groups in severity order (no match, low confidence,
  year conflict), every album in one, the badge counts open only.
- R2 GET RA: differing fields only, 1..3 candidates with title, track
  count and label, a token.
- R3 accept RA: MusicBrainz ids on disk, resolved/accepted, the DB already
  holds them when the response arrives, at most one scan in daemon.log.
- R4 undo RA: the previous values back on disk.
- R5 partial accept (one RP file read-only): 200, open, "1 of 5 tracks
  failed"; permissions restored, the retry writes only that file (mtimes).
- R6 an RS tag edited between GET and accept: 409 ``proposal_changed``,
  then the new token is accepted.
- R7 an RD file deleted + rescan: dropped (stale list, ``tracks_missing``),
  accept answers 409 ``review_dropped``.
- R8 pick an unstored MBID with the cache forcing 503: exactly one request,
  503 + ``retry_after``, inside the deadline; a second pick in the
  cooldown sends nothing.
- R9 dismiss/restore RF: ``library.changed`` on the WebSocket for each.
- R10 a ``user`` artist on RU (the artist edit endpoint) survives accept.

Positive controls (``--controls``; mutants in a worktree of HEAD):

- no cooldown -> R8; resolve on partial success -> R5; user fields
  overwritten (both the proposal skip and the in-lock check) -> R10;
  the ``_mb_call`` retry loop for a click -> R8 (four requests); no token
  check -> R6; ``knob-off`` (production's eight inner tries) -> R8 (the
  abandoned call keeps sending; the click still answers inside the
  deadline, which the detail shows).

The plan's "remove expected_hash" control is not reachable here: finish
re-baselines and sets the status itself, so the end state is the same;
only a reader between the write and finish could see the stale row. The
unit test (``test_a_scan_between_the_write_and_finish_...``) pins it.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

from ..api import ApiError
from ..controls import Outcome, check_controls, worktree
from ..daemon import IsolatedDaemon
from ..isolation import REPO_ROOT
from ..tagcompare.evidence import _LENGTHS_MS, EvidenceControl, _mbid, _release_obj
from ..tagcompare.mbcache import CacheServer, MusicBrainzCache
from ..tagcompare.reader import audio_files, read_tags, write_mp3_tags, write_silent_mp3
from ..tagcompare.standin import Catalogue, StandInMusicBrainz
from . import kamp862_pipeline_decides as k862
from .kamp861_mb_broker import STANDIN_UA, _wait
from kamp_core.album_tags import TrackTags


def _spec(name: str, n: int, album: str) -> EvidenceControl:
    return EvidenceControl(name, n, album, "")


RA = _spec("RA", 61, "Review Accept Takes")
RP = _spec("RP", 62, "Review Partial Takes")
RS = _spec("RS", 63, "Review Stale Takes")
RD = _spec("RD", 64, "Review Deleted Takes")
RU = _spec("RU", 65, "Review User Takes")
RF = _spec("RF", 66, "Review Year Apart")
RN = _spec("RN", 67, "Review Nowhere Found")
HELD = (RA, RP, RS, RD, RU)
ALBUMS = (*HELD, RF, RN)
CATALOGUED = (*HELD, RF)
#: An MBID no catalogue holds; the cache answers 503 for it.
UNSTORED = _mbid(845999)
#: The artist the user sets on RU's first track.
USER_ARTIST = "Review Own Artist"


def catalogue() -> Catalogue:
    return Catalogue.of([_release_obj(s, s.release) for s in CATALOGUED])


def forced_status(key: str) -> int:
    return 503 if key.startswith(f"/ws/2/release/{UNSTORED}") else 0


def write_album(spec: EvidenceControl, dest: Path) -> None:
    """Silent MP3s: held albums 40 s off, RF a year conflict on track 2."""
    for i in range(1, spec.tracks + 1):
        path = dest / f"{i:02d} - {spec.title(i)}.mp3"
        off = 40_000 if spec in HELD else 0
        write_silent_mp3(path, _LENGTHS_MS[i - 1] + off)
        write_mp3_tags(
            path,
            TrackTags(
                rel_path="",
                album=spec.album,
                album_artist=spec.release_artist,
                artist=spec.release_artist,
                title=spec.title(i),
                track_number=i,
                track_total=spec.tracks,
                date="1987" if (spec is RF and i == 2) else "2010-06-01",
            ),
        )


CHECKS = ["R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9", "R10"]

KNOB_OFF = "knob-off"

#: label -> [(file, old, new)]; each ``old`` must occur exactly once at HEAD.
MUTANTS: dict[str, list[tuple[str, str, str]]] = {
    "mutant-no-cooldown": [
        (
            "kamp_core/review_api.py",
            "        left = self.retry_after()\n",
            "        left = 0.0\n",
        )
    ],
    "mutant-resolve-on-partial": [
        (
            "kamp_core/curation_review.py",
            "    return all(r.status == ACCEPT_WRITTEN for r in results)\n",
            "    return True\n",
        )
    ],
    "mutant-user-overwritten": [
        (
            "kamp_core/curation_proposal.py",
            "        if not mb_may_overwrite(parse_source(member.sources.get(column))):\n",
            "        if False:\n",
        ),
        (
            "kamp_core/library.py",
            "                if not mb_may_overwrite(sources[tid].get(name)):\n",
            "                if False:\n",
        ),
    ],
    "mutant-retry-loop": [
        (
            "kamp_daemon/tagger.py",
            "        detail = _transport(\n"
            "            musicbrainzngs.get_release_by_id, (mbid,),"
            ' {"includes": _RELEASE_INCLUDES}\n'
            "        )\n",
            "        detail = _mb_call(\n"
            "            musicbrainzngs.get_release_by_id, mbid,"
            " includes=_RELEASE_INCLUDES\n"
            "        )\n",
        )
    ],
    "mutant-no-token-check": [
        (
            "kamp_core/review_api.py",
            "        if proposal.token != req.proposal_token:\n",
            "        if False:\n",
        )
    ],
}

#: Written before the first run, each mutant walked through the code:
#: - no cooldown: R8's second pick sends a request.
#: - resolve on partial: R5's first accept answers resolved.
#: - user overwritten: RU's track 1 gets the release artist back.
#: - retry loop: R8's key is asked four times (``_mb_call``'s attempts).
#: - no token check: R6's stale token is re-diffed and accepted (200).
#: - knob off: R8's key is asked eight times by the abandoned broker call.
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    "mutant-no-cooldown": {"R8"},
    "mutant-resolve-on-partial": {"R5"},
    "mutant-user-overwritten": {"R10"},
    "mutant-retry-loop": {"R8"},
    "mutant-no-token-check": {"R6"},
    KNOB_OFF: {"R8"},
}


@contextmanager
def _tree(label: str, scratch: Path) -> Iterator[Path]:
    if label in ("branch", KNOB_OFF):
        yield REPO_ROOT
        return
    with worktree("HEAD", scratch / "trees") as wt:
        for path, old, new in MUTANTS[label]:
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


class ReviewRun(k862.TreeRun):
    """One daemon run: import the albums, then every check over HTTP."""

    def _stage(self, spec: EvidenceControl) -> Path:
        self._n += 1
        dest = self.scratch / "staged" / f"{self._n:02d}" / spec.album
        write_album(spec, dest)
        return dest

    lib: Path
    ra_before: list[Any]

    def _files(self, spec: EvidenceControl) -> list[Path]:
        return sorted(p for p in audio_files(self.lib) if spec.album in str(p))

    def _review_id(self, daemon: IsolatedDaemon, spec: EvidenceControl) -> int:
        for status in ("open", "stale", "dismissed"):
            _, body = _call(daemon, "GET", f"/api/v1/reviews?status={status}")
            for group in body.get("groups", []):
                for item in group["items"]:
                    if item["album"] == spec.album:
                        return int(item["id"])
        raise LookupError(f"no review for {spec.album}")

    def _scans_after(self, daemon: IsolatedDaemon, mark: int) -> int:
        return len(daemon.log.lines_since(mark, "Library change detected"))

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
                    force=forced_status,
                )
            )
            server = stack.enter_context(CacheServer(cache))
            daemon = stack.enter_context(
                k862._Daemon(
                    self.layout,
                    code_dir=self.code_dir,
                    mb_host=f"127.0.0.1:{server.port}",
                    retries=None if self.label == KNOB_OFF else "1",
                )
            )
            self.lib = daemon.library_root
            staged = [self._stage(s) for s in ALBUMS]
            self._drop(staged)
            self._await(daemon, staged)
            time.sleep(2.0)
            daemon.api.post("/api/v1/library/scan")
            time.sleep(2.0)

            for name, check in (
                ("R1", self._r1),
                ("R2", self._r2),
                ("R3", self._r3),
                ("R4", self._r4),
                ("R5", self._r5),
                ("R6", self._r6),
                ("R7", self._r7),
                ("R8", lambda d: self._r8(d, server)),
                ("R9", self._r9),
                ("R10", self._r10),
            ):
                try:
                    r[name] = check(daemon)
                except Exception as exc:  # noqa: BLE001 - a crash fails the row
                    r[name] = Outcome(name, "FAIL", f"{type(exc).__name__}: {exc}")
        return [r.get(n) or Outcome(n, "FAIL", "never checked") for n in CHECKS]

    # ------------------------------------------------------------ the rows

    def _r1(self, daemon: IsolatedDaemon) -> Outcome:
        problems: list[str] = []
        _, body = _call(daemon, "GET", "/api/v1/reviews")
        order = [g["reason"] for g in body.get("groups", [])]
        want = ["no_match_found", "low_confidence_match", "year_conflict"]
        got = [x for x in order if x in want]
        if got != want:
            problems.append(f"group order {order}")
        albums = [i["album"] for g in body.get("groups", []) for i in g["items"]]
        missing = sorted({s.album for s in ALBUMS} - set(albums))
        if missing:
            problems.append(f"not listed: {missing}")
        if len(albums) != len(set(albums)):
            problems.append("an album in two groups")
        _, count = _call(daemon, "GET", "/api/v1/reviews/count")
        if count != {"open": len(ALBUMS)}:
            problems.append(f"count {count}")
        return _outcome("R1", problems, f"groups {order}")

    def _r2(self, daemon: IsolatedDaemon) -> Outcome:
        rid = self._review_id(daemon, RA)
        status, item = _call(daemon, "GET", f"/api/v1/reviews/{rid}")
        problems: list[str] = []
        if status != 200:
            return _outcome("R2", [f"GET -> {status}"])
        cands = item.get("candidates", [])
        if not 1 <= len(cands) <= 3:
            problems.append(f"{len(cands)} candidates")
        elif cands[0]["mbid"] != _mbid(RA.release) or not cands[0]["title"]:
            problems.append(f"first candidate {cands[0]}")
        elif not cands[0]["track_count"]:
            problems.append("no track count")
        changes = [c for t in item["proposal"]["tracks"] for c in t["changes"]]
        if not changes:
            problems.append("an empty proposal")
        if any(c["current"] == c["proposed"] for c in changes):
            problems.append("a field that does not differ")
        if {c["field"] for c in changes} - set(k862.UNDOABLE):
            problems.append("a field outside the undoable set")
        if not item.get("proposal_token"):
            problems.append("no token")
        return _outcome("R2", problems, f"{len(changes)} changes")

    def _accept(
        self, daemon: IsolatedDaemon, rid: int, token: str, **kw: Any
    ) -> tuple[int, Any]:
        result: tuple[int, Any] = _call(
            daemon,
            "POST",
            f"/api/v1/reviews/{rid}/accept",
            {"proposal_token": token, **kw},
        )
        return result

    def _token(self, daemon: IsolatedDaemon, rid: int) -> str:
        _, item = _call(daemon, "GET", f"/api/v1/reviews/{rid}")
        return str(item["proposal_token"])

    def _r3(self, daemon: IsolatedDaemon) -> Outcome:
        rid = self._review_id(daemon, RA)
        self.ra_before = [read_tags(p, p.name) for p in self._files(RA)]
        mark = daemon.log.mark()
        status, body = self._accept(daemon, rid, self._token(daemon, rid))
        problems: list[str] = []
        if status != 200 or body.get("status") != "resolved":
            return _outcome("R3", [f"accept -> {status} {str(body)[:200]}"])
        rows = self.db.tracks(RA.album)
        if {row["mb_release_id"] for row in rows} != {_mbid(RA.release)}:
            problems.append("the DB lacks the release id at the response")
        tags = [read_tags(p, p.name) for p in self._files(RA)]
        if {t.release_mbid for t in tags} != {_mbid(RA.release)}:
            problems.append("release id not on disk")
        if not all(t.recording_mbid for t in tags):
            problems.append("recording ids not on disk")
        time.sleep(8.0)
        scans = self._scans_after(daemon, mark)
        if scans > 1:
            problems.append(f"{scans} scans after one accept")
        review = next(
            (x for x in self.db.reviews(RA.album) if x["id"] == rid), None
        ) or {"status": "?"}
        if review["status"] != "resolved":
            problems.append(f"review {review['status']}")
        return _outcome("R3", problems, f"resolved, {scans} scan(s)")

    def _r4(self, daemon: IsolatedDaemon) -> Outcome:
        rid = self._review_id_any(RA)
        status, body = _call(daemon, "POST", f"/api/v1/reviews/{rid}/undo")
        if status != 200:
            return _outcome("R4", [f"undo -> {status} {str(body)[:200]}"])
        after = [read_tags(p, p.name) for p in self._files(RA)]
        problems = []
        for b, a in zip(self.ra_before, after):
            if (a.release_mbid, a.recording_mbid, a.title) != (
                b.release_mbid,
                b.recording_mbid,
                b.title,
            ):
                problems.append(f"{a.rel_path} not restored")
        return _outcome("R4", problems[:3], "previous values back")

    def _review_id_any(self, spec: EvidenceControl) -> int:
        rows = self.db.reviews(spec.album)
        if len(rows) != 1:
            raise LookupError(f"{len(rows)} reviews for {spec.album}")
        return int(rows[0]["id"])

    def _r5(self, daemon: IsolatedDaemon) -> Outcome:
        rid = self._review_id(daemon, RP)
        files = self._files(RP)
        locked = files[1]
        os.chmod(locked, 0o444)
        try:
            status, body = self._accept(daemon, rid, self._token(daemon, rid))
        finally:
            os.chmod(locked, 0o644)
        problems: list[str] = []
        if status != 200:
            return _outcome("R5", [f"accept -> {status} {str(body)[:200]}"])
        if body.get("status") != "open":
            problems.append(f"status {body.get('status')} on a partial failure")
        if body.get("message") != f"1 of {len(files)} tracks failed":
            problems.append(f"message {body.get('message')!r}")
        others = {p: p.stat().st_mtime_ns for p in files if p != locked}
        token = (body.get("item") or {}).get("proposal_token", "")
        time.sleep(1.1)  # an mtime that moves would move by more than this
        status, retry = self._accept(daemon, rid, token)
        if status != 200 or retry.get("status") != "resolved":
            problems.append(f"retry -> {status} {str(retry)[:120]}")
        if {p: p.stat().st_mtime_ns for p in others} != others:
            problems.append("the retry rewrote a file that had been written")
        if read_tags(locked, locked.name).release_mbid != _mbid(RP.release):
            problems.append("the failed file was not written by the retry")
        return _outcome("R5", problems, "1 failed, retry wrote only it")

    def _r6(self, daemon: IsolatedDaemon) -> Outcome:
        from kamp_core.library import write_title_to_file

        rid = self._review_id(daemon, RS)
        token = self._token(daemon, rid)
        target = self._files(RS)[0]
        write_title_to_file(target, "Review Edited Outside")
        daemon.api.post("/api/v1/library/scan")
        time.sleep(3.0)
        status, body = self._accept(daemon, rid, token)
        problems: list[str] = []
        if status != 409 or body.get("code") != "proposal_changed":
            problems.append(f"stale token -> {status} {body.get('code')}")
            return _outcome("R6", problems)
        new = (body.get("item") or {}).get("proposal_token")
        if not new or new == token:
            problems.append("no new token")
        status, body = self._accept(daemon, rid, str(new))
        if status != 200:
            problems.append(f"new token -> {status} {body.get('code')}")
        return _outcome("R6", problems, "409 then accepted")

    def _r7(self, daemon: IsolatedDaemon) -> Outcome:
        rid = self._review_id(daemon, RD)
        token = self._token(daemon, rid)
        self._files(RD)[-1].unlink()
        daemon.api.post("/api/v1/library/scan")
        time.sleep(3.0)
        problems: list[str] = []
        _, open_list = _call(daemon, "GET", "/api/v1/reviews")
        if any(i["id"] == rid for g in open_list["groups"] for i in g["items"]):
            problems.append("still in the open list")
        _, stale = _call(daemon, "GET", "/api/v1/reviews?status=stale")
        item = next(
            (i for g in stale["groups"] for i in g["items"] if i["id"] == rid), None
        )
        if item is None or item.get("dropped_reason") != "tracks_missing":
            problems.append(f"stale item {item and item.get('dropped_reason')}")
        status, body = self._accept(daemon, rid, token)
        if status != 409 or body.get("code") != "review_dropped":
            problems.append(f"accept -> {status} {body.get('code')}")
        return _outcome("R7", problems, "dropped, tracks_missing")

    def _r8(self, daemon: IsolatedDaemon, server: CacheServer) -> Outcome:
        rid = self._review_id(daemon, RN)
        key = f"/ws/2/release/{UNSTORED}"

        def asked() -> int:
            return sum(1 for q in server.requests if q.path.startswith(key))

        problems: list[str] = []
        start = time.monotonic()
        status, body = _call(
            daemon, "POST", f"/api/v1/reviews/{rid}/pick", {"release_mbid": UNSTORED}
        )
        took = time.monotonic() - start
        if status != 503 or body.get("code") != "musicbrainz_unavailable":
            problems.append(f"pick -> {status} {body.get('code')}")
        if not body.get("retry_after"):
            problems.append("no retry_after")
        if took > 25:
            problems.append(f"answered after {took:.0f} s")
        time.sleep(3.0)  # an abandoned or retried call shows by now
        first = asked()
        if first != 1:
            problems.append(f"{first} requests for one click")
        status, _ = _call(
            daemon, "POST", f"/api/v1/reviews/{rid}/pick", {"release_mbid": UNSTORED}
        )
        time.sleep(2.0)
        if status != 503:
            problems.append(f"second pick -> {status}")
        if asked() != first:
            problems.append(f"the cooldown sent {asked() - first} more")
        if problems:
            problems.append(f"(answered in {took:.1f} s, {asked()} requests)")
        return _outcome(
            "R8", problems, f"1 request, 503 in {took:.1f} s, then nothing sent"
        )

    def _r9(self, daemon: IsolatedDaemon) -> Outcome:
        rid = self._review_id(daemon, RF)
        problems: list[str] = []
        with daemon.recorder() as ws:
            time.sleep(0.5)
            for action, want in (("dismiss", "dismissed"), ("restore", "open")):
                since = time.time()
                status, body = _call(daemon, "POST", f"/api/v1/reviews/{rid}/{action}")
                if status != 200 or body.get("status") != want:
                    problems.append(f"{action} -> {status} {body}")
                try:
                    ws.wait_for("library.changed", 5.0, since=since)
                except TimeoutError as exc:
                    problems.append(f"{action}: {exc}")
        return _outcome("R9", problems, "library.changed on each")

    def _r10(self, daemon: IsolatedDaemon) -> Outcome:
        rid = self._review_id(daemon, RU)
        first = self._files(RU)[0]
        row = next(t for t in self.db.tracks(RU.album) if t["track_number"] == 1)
        status, _ = _call(
            daemon,
            "PATCH",
            f"/api/v1/tracks/{row['id']}/artist",
            {"artist": USER_ARTIST},
        )
        problems: list[str] = []
        if status != 200:
            return _outcome("R10", [f"artist edit -> {status}"])
        sources = self.db.rows(
            "SELECT source FROM track_tag_sources WHERE track_id = ?"
            " AND field = 'artist'",
            (row["id"],),
        )
        if [s["source"] for s in sources] != ["user"]:
            problems.append(f"artist source {[s['source'] for s in sources]}")
        # Kamp's edit endpoints leave the stored mtime behind, so accept
        # answers files_changed ("Scan, then try again") until a scan: a
        # pre-existing gap (build report follow-up), not this row's subject.
        daemon.api.post("/api/v1/library/scan")
        time.sleep(3.0)
        status, body = self._accept(daemon, rid, self._token(daemon, rid))
        if status != 200:
            problems.append(f"accept -> {status} {body.get('code')}")
        if read_tags(first, first.name).artist != USER_ARTIST:
            problems.append("the user's artist was overwritten")
        others = self._files(RU)[1:]
        if not all(
            read_tags(p, p.name).release_mbid == _mbid(RU.release) for p in others
        ):
            problems.append("the other fields were not written")
        return _outcome("R10", problems, "the user's artist survived")


def run_label(label: str, scratch: Path) -> list[Outcome]:
    print(f"[{label}] starting", flush=True)
    with _tree(label, scratch) as code:
        run = ReviewRun(label, code, scratch / label.replace("/", "-"))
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
        args.scratch or Path(tempfile.mkdtemp(prefix="kamp-845-reviews-"))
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
    print("KAMP-845 harness: every tree failed exactly what it must")
    return 0


if __name__ == "__main__":
    sys.exit(main())
