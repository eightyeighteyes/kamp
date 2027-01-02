"""KAMP-862 harness: the import pipeline decides fix, flag or hold by evidence.

A real daemon (``IsolatedDaemon``, scratch state) imports synthetic albums.
MusicBrainz is the tag-compare stand-in behind a scratch ``CacheServer``,
which also forces H7's lookup to 503 and H7b's to 400 (``force=``).
``KAMP_HARNESS_MB_HOST`` points every process at it and
``KAMP_HARNESS_MB_INNER_RETRIES=1`` cuts musicbrainzngs's own tries per
broker call to one, read back from ``markers/broker-config.<pid>``.
No fixture carries art, so a Cover Art Archive fetch would really be
attempted; netguard's ``requests.<pid>`` records every one.

    python -m scripts.harness.examples.kamp862_pipeline_decides --tree branch
    python -m scripts.harness.examples.kamp862_pipeline_decides --controls

Every album is a first drop. Every drop waits for its items to leave the
watch folder and for the daemon's post-pipeline scan (then one more scan).

Rows (one check each; a check that can't run is a FAIL):

- H1 clean: auto-fix, written, no review.
- H2 a year conflict and a blank album on one track, no totals: fixed and
  flagged; an open review whose changes are all undoable; ``not_undoable``
  lists the totals and the release-group id.
- H3 not in the catalogue: held ``no_match_found``, a review, no MB frames,
  not in ``errors/``, no Cover Art Archive attempt in its batch.
- H3b ranked, every length 40 s off: held ``low_confidence_match``, the
  release in the review's evidence, no MB frames, no CAA attempt.
- H4 a hold with one 0-byte file: a review of exactly the 4 indexed tracks.
- H5 all-tagged, 8 tracks, lower-case (Picard-style) titles: exactly one
  lookup (its release, no search), auto-fix, recording titles written.
- H5b all-tagged, 3 tracks: fixed and flagged ``low_confidence_match``.
- H6 album-search only: fixed and flagged ``album_search_only``.
- H7 all-tagged, its lookup forced to 503, dropped last: held
  ``lookup_failed``, exactly 1 request to its key (KAMP-895: a busy call is
  not repeated), done within 30 s.
- H7b all-tagged, forced 400: held ``lookup_refused``, exactly 1 request.
- H8 a compilation whose files all say "Various Artists": per-track credits.
- H8b "feat." on track 2: track 2 is "A feat. B".
- H10 a Bandcamp download (a seeded ``pending_ingest``): its sale id stamped,
  no review, no pending row, and only the other albums logged a decision.

Cycle checks: KNOB (``broker-config`` reads 1 in the daemon and a child),
UNDO (H2's undo restores every recorded field; the totals and the
release-group id stay as written), RESCAN (``os.utime`` + a scan change no
track, provenance or review), QUIET (30 s idle: no scan, no pipeline) and
TEST-NOTIFY (the ``kamp test-notify`` pipeline items in a guarded child:
artwork and move reach no MusicBrainz, tagging still notifies "Tagging
failed"; run through ``run_in_subprocess`` with a recording callback rather
than the CLI, which would put a real notification on the user's screen).
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import urllib.parse
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from ..controls import Outcome, check_controls, worktree
from ..daemon import IsolatedDaemon
from ..isolation import REPO_ROOT, ScratchLayout, harness_env
from ..tagcompare.evidence import (
    _COMPILATION,
    _FEAT,
    _LENGTHS_MS,
    _VA,
    EvidenceControl,
    _mbid,
    _release_obj,
)
from ..tagcompare.mbcache import CacheServer, MusicBrainzCache
from ..tagcompare.reader import audio_files, read_tags, write_mp3_tags, write_silent_mp3
from ..tagcompare.standin import Catalogue, StandInMusicBrainz
from .kamp861_mb_broker import STANDIN_UA, _wait, read_connects
from kamp_core.album_tags import TrackTags

# ---------------------------------------------------------------- the albums

#: The stand-in's credit ids are fixed per name, so the evidence controls'.
#: Five tracks: three would be weak (no lengths compared), so flagged.
_CREDITS = _COMPILATION


def _spec(name: str, n: int, album: str, **kw: Any) -> EvidenceControl:
    return EvidenceControl(name, n, album, "", **kw)


H1 = _spec("H1", 31, "Decide Clean Sweep")
H2 = _spec("H2", 32, "Decide Year Apart")
H3 = _spec("H3", 33, "Decide Nowhere Found")
H3B = _spec("H3b", 34, "Decide Long Takes")
H4 = _spec("H4", 35, "Decide Broken File")
H5 = _spec("H5", 36, "Decide Picard Eight", tracks=8)
H5B = _spec("H5b", 37, "Decide Tagged Three", tracks=3)
H6 = _spec("H6", 38, "Decide Album Search")
H7 = _spec("H7", 39, "Decide Unreachable")
H7B = _spec("H7b", 40, "Decide Refused")
H8 = _spec("H8", 41, "Decide Credit Mix", release_artist=_VA, credits=_CREDITS)
H8B = _spec("H8b", 42, "Decide Guest Two", credits=("", _FEAT))
H10 = _spec("H10", 43, "Decide Bought Copy", tracks=2)
SALE_H10 = "862010"

#: Every album the stand-in knows (H3 and H10 deliberately absent).
CATALOGUED = (H1, H2, H3B, H4, H5, H5B, H6, H7, H7B, H8, H8B)
#: Albums whose files claim their release MBID.
CLAIMED = (H5, H5B, H7, H7B)
FORCED = {H7.release: 503, H7B.release: 400}


def catalogue() -> Catalogue:
    return Catalogue.of([_release_obj(s, s.release) for s in CATALOGUED])


def forced_status(key: str) -> int:
    """The status the cache answers itself for H7's and H7b's lookups."""
    for release, status in FORCED.items():
        if key.startswith(f"/ws/2/release/{_mbid(release)}"):
            return status
    return 0


def write_album(spec: EvidenceControl, dest: Path) -> None:
    """*spec*'s files as each row needs them (silent MP3s, no art)."""
    for i in range(1, spec.tracks + 1):
        path = dest / f"{i:02d} - {spec.title(i)}.mp3"
        length = _LENGTHS_MS[i - 1] + (40_000 if spec is H3B else 0)
        if spec is H4 and i == spec.tracks:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"")  # unreadable: unknown, never empty
            continue
        write_silent_mp3(path, length)
        title = spec.title(i)
        if spec is H5:
            title = title.lower()  # Picard's titles, not the recording's
        if spec is H6:
            title = f"{spec.album} Unlisted {i}"  # no recording search hits
        artist = spec.release_artist
        write_mp3_tags(
            path,
            TrackTags(
                rel_path="",
                album="" if (spec is H2 and i == 4) else spec.album,
                album_artist=spec.release_artist,
                artist=artist,
                title=title,
                track_number=i,
                track_total=None if spec is H2 else spec.tracks,
                date="1987" if (spec is H2 and i == 2) else "2010-06-01",
                release_mbid=_mbid(spec.release) if spec in CLAIMED else "",
            ),
        )


# ---------------------------------------------------------------- the checks

CHECKS = [
    "H1",
    "H2",
    "H3",
    "H3b",
    "H4",
    "H5",
    "H5b",
    "H6",
    "H7",
    "H7b",
    "H8",
    "H8b",
    "H10",
    "KNOB",
    "UNDO",
    "RESCAN",
    "QUIET",
    "TEST-NOTIFY",
]

#: The fields a review change may name (``curation_review.UNDOABLE_FIELDS``),
#: written out so a product that widened them fails here.
UNDOABLE = {
    "title",
    "artist",
    "album_artist",
    "album",
    "label",
    "release_date",
    "mb_release_id",
    "mb_recording_id",
    "track_number",
    "disc_number",
}

CAA_HOST = "coverartarchive.org"


class Db:
    """Read-only views of the scratch DB (the daemon holds it in WAL)."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def rows(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        con = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            return con.execute(sql, params).fetchall()
        finally:
            con.close()

    def has_table(self, name: str) -> bool:
        return bool(
            self.rows(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
            )
        )

    def reviews(self, album: str) -> list[dict[str, Any]]:
        """Reviews holding a track of *album*, with their changes and evidence.

        Raises LookupError on a tree without the review store.
        """
        if not self.has_table("curation_reviews"):
            raise LookupError("no review store (curation_reviews) on this tree")
        out = []
        for r in self.rows(
            "SELECT DISTINCT r.* FROM curation_reviews r"
            " JOIN curation_review_tracks m ON m.review_id = r.id"
            " JOIN tracks t ON t.id = m.track_id WHERE t.album = ?",
            (album,),
        ):
            changes = self.rows(
                "SELECT track_id, field, previous_json, new_json"
                " FROM curation_review_changes WHERE review_id = ?",
                (r["id"],),
            )
            out.append(
                {
                    "id": int(r["id"]),
                    "outcome": r["outcome"],
                    "reasons": json.loads(r["reasons_json"]),
                    "status": r["status"],
                    "track_count": int(r["track_count"]),
                    "evidence": json.loads(r["evidence_json"]),
                    "changes": [
                        (
                            int(c["track_id"]),
                            c["field"],
                            json.loads(c["previous_json"]),
                            json.loads(c["new_json"]),
                        )
                        for c in changes
                    ],
                }
            )
        return out

    def pending_for(self, album: str) -> int:
        if not self.has_table("pending_curation_review_members"):
            raise LookupError("no pending review table on this tree")
        return len(
            self.rows(
                "SELECT DISTINCT pending_id FROM pending_curation_review_members"
                " WHERE uri LIKE ?",
                (f"%{album}%",),
            )
        )

    def tracks(self, album: str) -> list[sqlite3.Row]:
        return self.rows(
            "SELECT * FROM tracks WHERE album = ? ORDER BY track_number", (album,)
        )


def _one_review(
    db: Db, spec: EvidenceControl, outcome: str, reason: str
) -> tuple[dict[str, Any] | None, list[str]]:
    try:
        reviews = db.reviews(spec.album)
    except LookupError as exc:
        return None, [f"not measured: {exc}"]
    if len(reviews) != 1:
        return None, [f"{len(reviews)} reviews, expected 1"]
    r = reviews[0]
    problems = []
    if r["outcome"] != outcome:
        problems.append(f"outcome {r['outcome']!r}, expected {outcome!r}")
    if reason not in r["reasons"]:
        problems.append(f"reasons {r['reasons']}, expected {reason!r} among them")
    if r["status"] != "open":
        problems.append(f"status {r['status']!r}")
    bad = sorted({f for _, f, _, _ in r["changes"]} - UNDOABLE)
    if bad:
        problems.append(f"changes outside UNDOABLE_FIELDS: {bad}")
    return r, problems


def _no_review(db: Db, spec: EvidenceControl) -> list[str]:
    try:
        reviews = db.reviews(spec.album)
    except LookupError as exc:
        return [f"not measured: {exc}"]
    return [f"{len(reviews)} review(s), expected none"] if reviews else []


def _disk(lib: Path, spec: EvidenceControl) -> list[Any]:
    """*spec*'s library files as the tag reader sees them, by number."""
    found = [
        read_tags(p, p.name)
        for p in audio_files(lib)
        if spec.album in p.parent.name or spec.album in p.name
    ]
    return sorted(found, key=lambda t: t.track_number or 0)


def _written(lib: Path, spec: EvidenceControl, n: int) -> list[str]:
    tags = _disk(lib, spec)
    if len(tags) != n:
        return [f"{len(tags)} files in the library, expected {n}"]
    problems = []
    if {t.release_mbid for t in tags} != {_mbid(spec.release)}:
        problems.append(f"release ids {sorted({t.release_mbid for t in tags})}")
    want = [_mbid(spec.release * 100 + i) for i in range(1, n + 1)]
    if [t.recording_mbid for t in tags] != want:
        problems.append("recording ids not written")
    return problems


def _no_mb(lib: Path, spec: EvidenceControl) -> list[str]:
    """No MusicBrainz value written: a claimed album keeps only its own
    release MBID, every other album none, and no file a recording id."""
    tags = [t for t in _disk(lib, spec) if t.read_ok]
    if not tags:
        return ["no readable file in the library"]
    claim = _mbid(spec.release) if spec in CLAIMED else ""
    leaked = [t.rel_path for t in tags if t.release_mbid != claim or t.recording_mbid]
    return [f"MusicBrainz frames on {leaked}"] if leaked else []


def _key_requests(server: CacheServer, spec: EvidenceControl) -> int:
    key = f"/ws/2/release/{_mbid(spec.release)}"
    return sum(1 for r in server.requests if r.path.startswith(key))


def _searches_for(server: CacheServer, spec: EvidenceControl) -> int:
    name = spec.album.lower()
    return sum(
        1
        for r in server.requests
        # A search has no id before its query. KAMP-894: an album may be
        # searched by name only, which is a release search.
        if urllib.parse.urlsplit(r.path).path.rstrip("/").count("/") == 3
        and name in urllib.parse.unquote_plus(r.path).lower()
    )


def caa_attempts(markers: Path) -> int:
    n = 0
    for path in markers.glob("requests.*"):
        for line in path.read_text("utf-8").splitlines():
            if line and json.loads(line).get("host") == CAA_HOST:
                n += 1
    return n


def _outcome(name: str, problems: Sequence[str], ok: str = "ok") -> Outcome:
    return Outcome(name, "FAIL" if problems else "PASS", "; ".join(problems) or ok)


# ---------------------------------------------------------------- the trees

MAIN_TREE = "origin/main"
#: The sprint-1 tree the plan names: it predates KAMP-839/840/841/861/866,
#: so it has no review store at all.
SPRINT1_TREE = "b4ff4e8b"
#: The branch's code run without the retries knob (production's 8).
KNOB_OFF = "knob-off"

#: label -> [(file, old, new)]; each ``old`` must occur exactly once at HEAD.
MUTANTS: dict[str, list[tuple[str, str, str]]] = {
    # A hold writes the ranked release and may fetch the Cover Art Archive.
    "mutant-hold-writes-and-fetches": [
        (
            "kamp_daemon/pipeline_impl.py",
            "    if decision.writes_musicbrainz and resolution is not None:\n",
            "    if resolution is not None and not decision.writes_musicbrainz:\n"
            "        for _f, _t in zip(audio_files, resolution.enriched):\n"
            "            write_tags_from_track_metadata(_f, _t)\n"
            "    if decision.writes_musicbrainz and resolution is not None:\n",
        ),
        (
            "kamp_daemon/pipeline_impl.py",
            "        held = decided is not None and not decided.decision.writes_musicbrainz\n",
            "        held = False\n",
        ),
    ],
    "mutant-review-for-auto-fix": [
        (
            "kamp_daemon/pipeline_impl.py",
            '    if decided.decision.outcome not in ("fix_and_flag", "hold"):\n',
            "    if False:\n",
        )
    ],
    "mutant-no-apply": [
        (
            "kamp_core/library.py",
            "        self._index.apply_pending_reviews()\n",
            "        pass\n",
        )
    ],
    "mutant-readable-ignored": [
        (
            "kamp_core/library.py",
            "        waiting = [uri for uri, ok in members if ok and uri not in resolved]\n",
            "        waiting = [uri for uri, ok in members if uri not in resolved]\n",
        )
    ],
    "mutant-diff-every-attribute": [
        (
            "kamp_daemon/pipeline_impl.py",
            "            for name in _changed_fields(before, final, cr.UNDOABLE_FIELDS):\n",
            "            for name in _changed_fields(\n"
            "                before,\n"
            "                final,\n"
            "                [f.name for f in dataclasses.fields(final)] if final else (),\n"
            "            ):\n",
        )
    ],
    "mutant-no-test-inject-skip": [
        (
            "kamp_daemon/pipeline_impl.py",
            "                skip_lookup=any(\n"
            '                    _TEST_INJECT[k] in directory.name for k in ("artwork", "move")\n'
            "                ),\n",
            "                skip_lookup=False,\n",
        )
    ],
    "mutant-no-album-search-flag": [
        (
            "kamp_core/album_evidence.py",
            '        if match.source == "album_search":\n'
            "            flags.add(Reason.ALBUM_SEARCH_ONLY)\n",
            '        if match.source == "album_search":\n            pass\n',
        )
    ],
    "mutant-ep-flag-suppressed-for-mbid": [
        (
            "kamp_core/album_evidence.py",
            '        elif confidence == "weak":\n',
            '        elif confidence == "weak" and match.source != "mbid":\n',
        )
    ],
    # The old quarantine's shape: the outage escapes the pipeline (the
    # watcher logs it and the item stays in the watch folder).
    "mutant-unavailable-escapes": [
        (
            "kamp_daemon/pipeline_impl.py",
            "        except (TaggingError, ValueError, RuntimeError) as exc:\n"
            "            lookup = _lookup_outcome(exc)\n",
            "        except (TaggingError, ValueError, RuntimeError) as exc:\n"
            "            if isinstance(exc, LookupUnavailableError):\n"
            "                raise\n"
            "            lookup = _lookup_outcome(exc)\n",
        )
    ],
    "mutant-refused-as-failed": [
        (
            "kamp_daemon/pipeline_impl.py",
            '        logger.warning("MusicBrainz refused the lookup: %s", exc)\n'
            '        return "refused"\n',
            '        logger.warning("MusicBrainz refused the lookup: %s", exc)\n'
            '        return "failed"\n',
        )
    ],
    "mutant-rank-by-search": [
        (
            "kamp_daemon/ext/builtin/musicbrainz.py",
            "        if claimed_mbids is not None:\n",
            "        if False:\n",
        )
    ],
    "mutant-evidence-album-artist": [
        (
            "kamp_core/album_evidence.py",
            "                    artist=credit_phrase(credit),\n",
            "                    artist=album_artist,\n",
        )
    ],
    "mutant-no-bandcamp-branch": [
        (
            "kamp_daemon/pipeline_impl.py",
            "        if provenance is not None:\n"
            "            # KAMP-523: we already own this release's identity and metadata.\n",
            "        if False:\n"
            "            # KAMP-523: we already own this release's identity and metadata.\n",
        )
    ],
    # Once armed (a sentinel the harness makes just before RESCAN's
    # utime), every scan marks every review stale: a rescan that changes
    # a review, the shape KAMP-759's double-scan rule guards against.
    "mutant-rescan-restales": [
        (
            "kamp_core/library.py",
            "        saved = 0\n        for pid in pending:\n",
            "        saved = 0\n"
            "        for (_uri,) in self._conn.execute(\n"
            '            "SELECT uri FROM track_sources LIMIT 1"\n'
            "        ).fetchall():\n"
            '            if (Path(_uri).parents[2].parent / "arm-rescan").exists():\n'
            "                self._conn.execute(\n"
            "                    \"UPDATE curation_reviews SET status = 'stale'\"\n"
            "                )\n"
            "                self._conn.commit()\n"
            "        for pid in pending:\n",
        )
    ],
    # Every scan copies one of H2's files into the watch folder, once the
    # harness arms it (a sentinel, made just before the quiet phase), so the
    # loop shows in QUIET and nowhere else.
    "mutant-watcher-loop": [
        (
            "kamp_core/library.py",
            "        saved = 0\n        for pid in pending:\n",
            "        saved = 0\n"
            "        import shutil as _sh, time as _t\n"
            "        for (_uri,) in self._conn.execute(\n"
            "            \"SELECT uri FROM track_sources WHERE uri LIKE '%Year Apart%'\"\n"
            '            " LIMIT 1"\n'
            "        ).fetchall():\n"
            "            _src = Path(_uri)\n"
            "            _root = _src.parents[2].parent\n"
            '            if (_root / "arm-loop").exists():\n'
            '                _item = _root / "watch" / f"loop-{_t.time_ns()}"\n'
            "                _item.mkdir()\n"
            "                _sh.copy2(_src, _item / _src.name)\n"
            "        for pid in pending:\n",
        )
    ],
}

_REVIEW_ROWS = {"H2", "H3", "H3b", "H4", "H5b", "H6", "H7", "H7b"}

#: Written before the first run, each mutant walked through the code.
#: - hold writes + fetches: H3 and H4's batch makes CAA attempts (H3 has no
#:   release, so only the fetch shows), H3b and H4 also get MB frames.
#: - review for auto-fix: every auto-fix row's "no review" fails.
#: - no apply: no review is ever saved, so every review row and UNDO fail.
#: - readable ignored: H4's 0-byte file is never indexed; its row waits.
#: - diff every attribute: file_mtime differs wherever the import wrote, so
#:   save_review refuses those reviews (H2, H5b, H6) and UNDO can't run.
#:   Holds whose files weren't written (H3, H3b, H4, H7, H7b) still save.
#: - no test-inject skip: the artwork and move items look test-mbid up.
#: - album-search flag removed: H6 is auto-fixed, so no review.
#: - EP flag suppressed for an MBID claim: H5b is auto-fixed.
#: - outage escapes: H7 never leaves the watch folder (no review).
#: - refused as failed: H7b reads lookup_failed.
#: - knob off: a busy server is asked for about 90 s (up to 20 requests), so
#:   H7 is too slow and too many, and broker-config reads 8 (KNOB).
#: - rank by search: H5's and H5b's searches show; H7 and H7b still hold
#:   with their forced status, their key asked as often as before.
#: - evidence album artist: H8 and H8b take the album artist.
#: - no Bandcamp branch: H10 is decided (a hold, so a review).
#: - watcher loop: QUIET.
#: - origin/main (before KAMP-862): the gate, the skip and the quarantine.
#:   H1, H8 and H8b are what it already did; RESCAN, QUIET, KNOB and
#:   TEST-NOTIFY hold; H10 fails "not measured" (no pending table).
#: - b4ff4e8b (sprint 1): no review store at all, so every review check is
#:   a named FAIL, the "no review" ones included; no broker (KNOB) and no
#:   per-track credits (H8, H8b, before KAMP-866).
EXPECTED_FAILURES: dict[str, set[str]] = {
    "branch": set(),
    "mutant-hold-writes-and-fetches": {"H3", "H3b", "H4"},
    "mutant-review-for-auto-fix": {"H1", "H5", "H8", "H8b"},
    "mutant-no-apply": _REVIEW_ROWS | {"UNDO"},
    "mutant-readable-ignored": {"H4"},
    "mutant-diff-every-attribute": {"H2", "H5b", "H6", "UNDO"},
    "mutant-no-test-inject-skip": {"TEST-NOTIFY"},
    "mutant-no-album-search-flag": {"H6"},
    "mutant-ep-flag-suppressed-for-mbid": {"H5b"},
    "mutant-unavailable-escapes": {"H7"},
    "mutant-refused-as-failed": {"H7b"},
    KNOB_OFF: {"H7", "KNOB"},
    "mutant-rank-by-search": {"H5", "H5b"},
    "mutant-evidence-album-artist": {"H8", "H8b"},
    "mutant-no-bandcamp-branch": {"H10"},
    "mutant-watcher-loop": {"QUIET"},
    "mutant-rescan-restales": {"RESCAN"},
    MAIN_TREE: _REVIEW_ROWS | {"H5", "H10", "UNDO"},
    SPRINT1_TREE: _REVIEW_ROWS | {"H1", "H5", "H8", "H8b", "H10", "UNDO", "KNOB"},
}


@contextmanager
def _tree(label: str, scratch: Path) -> Iterator[Path]:
    if label in ("branch", KNOB_OFF):
        yield REPO_ROOT
        return
    ref = label if label in (MAIN_TREE, SPRINT1_TREE) else "HEAD"
    with worktree(ref, scratch / "trees") as wt:
        for path, old, new in MUTANTS.get(label, []):
            target = wt / path
            text = target.read_text(encoding="utf-8")
            if text.count(old) != 1:  # a mutant that matched nothing proves nothing
                raise ValueError(f"{label}: {old!r} x{text.count(old)} in {path}")
            target.write_text(text.replace(old, new), encoding="utf-8")
        yield wt


class _Daemon(IsolatedDaemon):
    """Every process talks to the loopback cache, with one inner try."""

    def __init__(self, *args: Any, mb_host: str, retries: str | None, **kw: Any):
        super().__init__(*args, **kw)
        self.mb_host = mb_host
        self.retries = retries

    def _child_env(self, env: dict[str, str]) -> dict[str, str]:
        out = dict(env, KAMP_HARNESS_MB_HOST=self.mb_host)
        if self.retries is not None:
            out["KAMP_HARNESS_MB_INNER_RETRIES"] = self.retries
        return out


_TEST_NOTIFY_CHILD = """
    import json, sys
    from pathlib import Path
    from kamp_daemon.__main__ import _write_test_mp3
    from kamp_daemon.config import (
        ArtworkConfig, Config, LibraryConfig, MusicBrainzConfig, PathsConfig,
    )
    from kamp_daemon.pipeline import run_in_subprocess
    from kamp_daemon.pipeline_impl import _TEST_INJECT

    root, kind = Path(sys.argv[1]), sys.argv[2]
    watch, lib = root / "tn-watch" / kind, root / "tn-lib" / kind
    watch.mkdir(parents=True)
    lib.mkdir(parents=True)
    cfg = Config(
        paths=PathsConfig(watch_folder=watch, library=lib),
        musicbrainz=MusicBrainzConfig(),
        artwork=ArtworkConfig(min_dimension=1000, max_bytes=1_000_000),
        library=LibraryConfig(
            path_template="{album_artist}/{year} - {album}/{track:02d} - {title}.{ext}"
        ),
    )
    item = watch / _TEST_INJECT[kind]
    item.mkdir()
    _write_test_mp3(item / "track01.mp3", with_mbid=kind in ("artwork", "move"))
    got = []
    try:
        run_in_subprocess(item, cfg, notification_callback=lambda t, s, m: got.append(s))
    except Exception as exc:
        got.append(f"raised {type(exc).__name__}")
    print("NOTICES " + json.dumps(got))
"""


def run_test_notify(code_dir: Path, scratch: Path) -> Outcome:
    """The three test-notify pipeline items, in a guarded child."""
    layout = ScratchLayout(scratch / "test-notify").create()
    problems: list[str] = []
    with ExitStack() as stack:
        standin = stack.enter_context(StandInMusicBrainz(catalogue()))
        cache = stack.enter_context(
            MusicBrainzCache(
                scratch / "tn-cache",
                upstream=standin.url,
                user_agent=STANDIN_UA,
                min_interval=0.0,
            )
        )
        server = stack.enter_context(CacheServer(cache))
        env = dict(
            harness_env(layout, code_dir=code_dir),
            KAMP_HARNESS_MB_HOST=f"127.0.0.1:{server.port}",
        )
        want = {
            "artwork": ["Artwork warning"],
            "move": ["Move failed"],
            "tagging": ["Tagging failed"],
        }
        for kind, expected in want.items():
            before = len(server.requests)
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    textwrap.dedent(_TEST_NOTIFY_CHILD),
                    str(layout.root),
                    kind,
                ],
                env=env,
                cwd=code_dir,
                capture_output=True,
                text=True,
                timeout=180,
            )
            line = next(
                (x for x in proc.stdout.splitlines() if x.startswith("NOTICES ")), ""
            )
            got = json.loads(line[len("NOTICES ") :]) if line else None
            if proc.returncode != 0 or got is None:
                problems.append(f"{kind}: exit {proc.returncode} {proc.stderr[-300:]}")
                continue
            if got != expected:
                problems.append(f"{kind}: notices {got}, expected {expected}")
            if kind != "tagging" and len(server.requests) != before:
                problems.append(
                    f"{kind}: {len(server.requests) - before} cache requests"
                )
        connects = read_connects(layout.markers)
    if connects:
        problems.append(f"{len(connects)} MusicBrainz connect(s)")
    return _outcome("TEST-NOTIFY", problems, "artwork/move reached no MusicBrainz")


class TreeRun:
    def __init__(self, label: str, code_dir: Path, scratch: Path) -> None:
        self.label = label
        self.code_dir = code_dir
        self.scratch = scratch
        self.layout = ScratchLayout(scratch / "run")
        self.db = Db(self.layout.state / "library.db")
        self._n = 0
        self.results: dict[str, Outcome] = {}

    def _stage(self, spec: EvidenceControl) -> Path:
        self._n += 1
        dest = self.scratch / "staged" / f"{self._n:02d}" / spec.album
        write_album(spec, dest)
        return dest

    def _drop(self, staged: Sequence[Path]) -> None:
        for i, item in enumerate(staged):
            # One every 1.5 s: eight pipelines opening the DB at once race on
            # LibraryIndex's view creation ("view tracks_with_stats already
            # exists"), which drops that import's index (pre-existing; seen
            # losing H10's provenance in a controls run).
            if i:
                time.sleep(1.5)
            # rename: the watcher never sees a half-written album
            item.rename(self.layout.watch / item.name)

    def _gone(self, staged: Sequence[Path]) -> bool:
        errors = self.layout.watch / "errors"
        return all(
            not (self.layout.watch / s.name).exists() or (errors / s.name).exists()
            for s in staged
        )

    def _await(self, daemon: IsolatedDaemon, staged: Sequence[Path]) -> bool:
        """Until every dropped item has left the watch folder, then a scan.

        The daemon scans by itself once a pipeline completes; a second scan
        overlapping it is the KAMP-873 shape, so wait it out first.
        """
        left = _wait(lambda: self._gone(staged), 300, f"{[s.name for s in staged]}")
        time.sleep(4.0)
        daemon.api.post("/api/v1/library/scan")
        return left

    def _seed_bandcamp(self, item: Path) -> None:
        con = sqlite3.connect(str(self.db.path), timeout=30)
        try:
            for path in {str(item), os.path.realpath(item)}:
                con.execute(
                    "INSERT OR REPLACE INTO pending_ingest (artifact_path,"
                    " sale_item_id, tralbum_id, created_at) VALUES (?, ?, '', ?)",
                    (path, SALE_H10, time.time()),
                )
            con.commit()
        finally:
            con.close()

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
                _Daemon(
                    self.layout,
                    code_dir=self.code_dir,
                    mb_host=f"127.0.0.1:{server.port}",
                    retries=None if self.label == KNOB_OFF else "1",
                )
            )
            log = daemon.log
            lib = daemon.library_root
            markers = self.layout.markers

            # Batch A: the written albums and the Bandcamp download.
            batch_a = [H1, H2, H5, H5B, H6, H8, H8B]
            staged = [self._stage(s) for s in batch_a]
            bought = self._stage(H10)
            self._seed_bandcamp(self.layout.watch / bought.name)
            mark = log.mark()
            self._drop([*staged, bought])
            self._await(daemon, [*staged, bought])
            decisions = log.lines_since(mark, "Evidence decision:")
            caa_a = caa_attempts(markers)

            # Batch B: the holds, alone, so a CAA attempt is theirs.
            staged = [self._stage(s) for s in (H3, H3B, H4)]
            self._drop(staged)
            self._await(daemon, staged)
            caa_b = caa_attempts(markers) - caa_a

            # Batch C: the forced lookups, H7 last and timed.
            staged = [self._stage(H7B)]
            self._drop(staged)
            self._await(daemon, staged)
            staged = [self._stage(H7)]
            start = time.monotonic()
            self._drop(staged)
            _wait(lambda: self._gone(staged), 300, "H7 to import")
            h7_seconds = time.monotonic() - start
            self._await(daemon, staged)

            r.update(
                self._rows(
                    lib, server, decisions, caa_a, caa_b, h7_seconds, len(batch_a)
                )
            )
            r["KNOB"] = self._knob(daemon)
            r["UNDO"] = self._undo(daemon, lib)
            r["RESCAN"] = self._rescan(daemon, lib)
            # QUIET: arm the loop mutant's sentinel (inert on every other
            # tree), let the last scan land, then 30 s of nothing.
            (self.layout.root / "arm-loop").touch()
            daemon.api.post("/api/v1/library/scan")
            time.sleep(10.0)
            mark = log.mark()
            time.sleep(30.0)
            noisy = [
                x
                for x in log.lines_since(mark)
                if "Library change detected" in x or "Pipeline started" in x
            ]
            r["QUIET"] = _outcome(
                "QUIET",
                (
                    [f"{len(noisy)} scan/pipeline line(s): {noisy[0][:120]}"]
                    if noisy
                    else []
                ),
                "30 s quiet",
            )
        r["TEST-NOTIFY"] = run_test_notify(self.code_dir, self.scratch)
        return [r.get(n) or Outcome(n, "FAIL", "never checked") for n in CHECKS]

    # ------------------------------------------------------------ the rows

    def _rows(
        self,
        lib: Path,
        server: CacheServer,
        decisions: Sequence[str],
        caa_a: int,
        caa_b: int,
        h7_seconds: float,
        decided_in_a: int,
    ) -> dict[str, Outcome]:
        db = self.db
        out: dict[str, Outcome] = {}

        out["H1"] = _outcome(
            "H1",
            _no_review(db, H1)
            + _written(lib, H1, 5)
            + (
                []
                if caa_a
                else ["no CAA attempt in batch A (the hold check's positive control)"]
            ),
        )

        review, problems = _one_review(db, H2, "fix_and_flag", "year_conflict")
        if review is not None:
            if not review["changes"]:
                problems.append("an empty change set")
            nu = set((review["evidence"].get("evidence") or {}).get("not_undoable", []))
            if not {"totals", "release_group_mbid"} <= nu:
                problems.append(f"not_undoable {sorted(nu)}")
        out["H2"] = _outcome("H2", problems + _written(lib, H2, 5))

        def hold(spec: EvidenceControl, reason: str, n: int) -> list[str]:
            review, problems = _one_review(db, spec, "hold", reason)
            if (self.layout.watch / "errors" / spec.album).exists():
                problems.append("quarantined")
            problems += _no_mb(lib, spec)
            if review is not None and review["track_count"] != n:
                problems.append(f"{review['track_count']} tracks in the review")
            return problems

        caa = [f"{caa_b} CAA attempt(s) in the holds' batch"] if caa_b else []
        out["H3"] = _outcome("H3", hold(H3, "no_match_found", 5) + caa)
        problems = hold(H3B, "low_confidence_match", 5) + caa
        review = next(iter(_safe_reviews(db, H3B)), None)
        release = (
            (((review or {}).get("evidence") or {}).get("evidence") or {}).get("album")
            or {}
        ).get("match", {}).get("release") or {}
        if release.get("mbid") != _mbid(H3B.release):
            problems.append("the ranked release is not in the evidence")
        out["H3b"] = _outcome("H3b", problems)
        out["H4"] = _outcome("H4", hold(H4, "unknown_tracks_present", 4) + caa)

        problems = _no_review(db, H5) + _written(lib, H5, 8)
        if [t.title for t in _disk(lib, H5)] != [H5.title(i) for i in range(1, 9)]:
            problems.append("recording titles not written")
        lookups, searches = _key_requests(server, H5), _searches_for(server, H5)
        if (lookups, searches) != (1, 0):
            problems.append(f"{lookups} lookup(s) and {searches} search(es)")
        out["H5"] = _outcome("H5", problems)

        _, problems = _one_review(db, H5B, "fix_and_flag", "low_confidence_match")
        lookups, searches = _key_requests(server, H5B), _searches_for(server, H5B)
        if (lookups, searches) != (1, 0):
            problems.append(f"{lookups} lookup(s) and {searches} search(es)")
        out["H5b"] = _outcome("H5b", problems + _written(lib, H5B, 3))

        _, problems = _one_review(db, H6, "fix_and_flag", "album_search_only")
        out["H6"] = _outcome("H6", problems + _written(lib, H6, 5))

        problems = hold(H7, "lookup_failed", 5)
        if _key_requests(server, H7) != 1:
            problems.append(f"{_key_requests(server, H7)} requests to its key")
        if h7_seconds > 30:
            problems.append(f"took {h7_seconds:.0f} s")
        out["H7"] = _outcome("H7", problems)
        problems = hold(H7B, "lookup_refused", 5)
        if _key_requests(server, H7B) != 1:
            problems.append(f"{_key_requests(server, H7B)} requests to its key")
        out["H7b"] = _outcome("H7b", problems)

        for name, spec in (("H8", H8), ("H8b", H8B)):
            problems = _no_review(db, spec) + _written(lib, spec, 5)
            artists = [t.artist for t in _disk(lib, spec)]
            want = [spec.credit(i) for i in range(1, 6)]
            if artists != want:
                problems.append(f"artists {artists}, expected {want}")
            out[name] = _outcome(name, problems)

        problems = _no_review(db, H10)
        try:
            if db.pending_for(H10.album):
                problems.append("a pending review row")
        except LookupError as exc:
            problems.append(f"not measured: {exc}")
        stamped = [t for t in _disk(lib, H10) if t.sale_item_id == SALE_H10]
        if len(stamped) != 2:
            problems.append(f"{len(stamped)} files stamped with its sale id")
        if len(decisions) != decided_in_a:
            problems.append(
                f"{len(decisions)} evidence decisions in its batch, expected"
                f" {decided_in_a} (every album but the download)"
            )
        out["H10"] = _outcome("H10", problems)
        return out

    def _knob(self, daemon: IsolatedDaemon) -> Outcome:
        records = [
            json.loads(p.read_text("utf-8"))
            for p in self.layout.markers.glob("broker-config.*")
        ]
        values = {int(x["pid"]): x["inner_retries"] for x in records}
        problems = []
        if values.get(daemon.guard_pid) != 1:
            problems.append(f"the daemon reads {values.get(daemon.guard_pid)}")
        if not [v for p, v in values.items() if p != daemon.guard_pid and v == 1]:
            problems.append(f"no child reads 1 ({values})")
        if any(v != 1 for v in values.values()):
            problems.append(f"values {sorted(set(map(str, values.values())))}")
        return _outcome("KNOB", problems, f"{len(values)} processes read 1")

    def _undo(self, daemon: IsolatedDaemon, lib: Path) -> Outcome:
        try:
            reviews = self.db.reviews(H2.album)
        except LookupError as exc:
            return Outcome("UNDO", "FAIL", f"not measured: {exc}")
        if len(reviews) != 1 or not reviews[0]["changes"]:
            return Outcome("UNDO", "FAIL", f"not measured: {len(reviews)} H2 review(s)")
        review = reviews[0]
        # In this process, because no endpoint runs undo yet (KAMP-845):
        # the harness's own kamp_core (the branch's undo, on every tree),
        # against the scratch DB and files.
        from kamp_core.library import LibraryIndex

        idx = LibraryIndex(self.db.path)
        try:
            results = idx.undo_review(review["id"])
        finally:
            idx.close()
        if not isinstance(results, list):
            return Outcome(
                "UNDO", "FAIL", f"refused: {getattr(results, 'code', results)}"
            )
        time.sleep(2.0)
        daemon.api.post("/api/v1/library/scan")
        problems = []
        rows: dict[int, sqlite3.Row] = {
            int(t["id"]): t for t in self.db.tracks(H2.album)
        }
        rows.update({int(t["id"]): t for t in self.db.tracks("")})
        for tid, field, previous, _new in review["changes"]:
            row = rows.get(tid)
            got: Any = row[field] if row is not None else None
            if got != previous:
                problems.append(f"track {tid} {field}={got!r}, expected {previous!r}")
        tags = _disk(lib, H2)
        if {t.track_total for t in tags} != {5}:
            problems.append(f"totals {sorted({str(t.track_total) for t in tags})}")
        if not all(_release_group(p) for p in audio_files(lib) if H2.album in str(p)):
            problems.append("a release-group id was removed")
        return _outcome(
            "UNDO", problems[:5], f"{len(review['changes'])} fields restored"
        )

    def _snapshot(self) -> Any:
        tracks = [dict(t) for t in self.db.rows("SELECT * FROM tracks ORDER BY id")]
        for t in tracks:
            t.pop("file_mtime", None)
        # The sprint-1 tree predates track_tag_sources (KAMP-840).
        sources = (
            [tuple(x) for x in self.db.rows("SELECT * FROM track_tag_sources")]
            if self.db.has_table("track_tag_sources")
            else []
        )
        reviews = (
            [
                tuple(x)
                for x in self.db.rows(
                    "SELECT id, status, state_hash FROM curation_reviews"
                )
            ]
            if self.db.has_table("curation_reviews")
            else []
        )
        return {"tracks": tracks, "sources": sorted(sources), "reviews": reviews}

    def _rescan(self, daemon: IsolatedDaemon, lib: Path) -> Outcome:
        time.sleep(3.0)
        before = self._snapshot()
        # The rescan mutant's sentinel (inert on every other tree).
        (self.layout.root / "arm-rescan").touch()
        for p in audio_files(lib):
            st = p.stat()
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        daemon.api.post("/api/v1/library/scan")
        time.sleep(3.0)
        after = self._snapshot()
        problems = []
        for key in ("tracks", "sources", "reviews"):
            if before[key] != after[key]:
                problems.append(f"{key} changed")
        stale = [x for x in after["reviews"] if x[1] != "open" and x[1] != "resolved"]
        if stale:
            problems.append(f"{len(stale)} review(s) not open: {stale[:2]}")
        return _outcome("RESCAN", problems, "unchanged")


def _safe_reviews(db: Db, spec: EvidenceControl) -> list[dict[str, Any]]:
    try:
        return db.reviews(spec.album)
    except LookupError:
        return []


def _release_group(path: Path) -> str:
    from kamp_daemon.tagger import read_release_mbids

    return read_release_mbids(path)[1]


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
    ap.add_argument("--only", nargs="*", default=None, help="with --controls")
    ap.add_argument("--scratch", type=Path, default=None)
    args = ap.parse_args(argv)
    scratch = (
        args.scratch or Path(tempfile.mkdtemp(prefix="kamp-862-decides-"))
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
            ok = failed == expected
            bad += not ok
            print(f"[{label}] failed {sorted(failed)}, expected {sorted(expected)}")
        return 1 if bad else 0
    check_controls(
        results, {k: EXPECTED_FAILURES[k] for k in labels}, expected_names=CHECKS
    )
    print("KAMP-862 harness: every tree failed exactly what it must")
    return 0


if __name__ == "__main__":
    sys.exit(main())
