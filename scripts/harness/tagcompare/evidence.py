"""``--states original,evidence``: the per-album evidence model (KAMP-839).

``python -m scripts.harness.tagcompare run --states original,evidence``
runs Kamp's real import pipeline over copies of the fixture in a guarded
child (``evidence_child.py``) that records, for every album, the evidence
``kamp_core.album_evidence`` builds and the decision it makes: auto-fix,
fix-and-flag or hold, and why. Since KAMP-862 the pipeline decides with
it, and the child records the product's own decision (spies on
``build_album_evidence`` and ``decide``); for an older tree it rebuilds the
decision the pipeline *would* make.

Two passes, each behind its own MusicBrainz cache:

1. **Controls.** Twenty-three synthetic albums (silent MP3s with the
   stand-in catalogue's lengths, no MBIDs unless the control says so)
   against the loopback stand-in and a scratch control cache. Each must
   come out as :data:`EVIDENCE_CONTROLS` says, exactly; a control that does
   not fails the run. The controls carry fake MBIDs and never touch the
   user's cache. Two direct ``tagger.rank_by_mbid`` calls
   (:data:`DIRECT_CALLS`, KAMP-861) run in the same child, unspied.
2. **The fixture**, against ``--cache`` (``--offline``: nothing leaves the
   machine). A reference release (KAMP-834's Picard rule) is looked up
   through the same cache, for agreement per outcome.

**Not measured is not hold.** An offline cache miss answers HTTP 400 and
the product turns it into a ``LookupRefusedError``, which KAMP-862 holds
as ``lookup_refused`` (and a 5xx as ``lookup_failed``). The child records
every HTTP status a MusicBrainz call failed with, and :func:`classify`
reports an album with a 400 as ``not measured: cache miss`` (a 5xx as
``not measured: upstream failure``), unless the control forced that status
on purpose (E19, E21: ``forced=True``), whose hold is the decision being
measured. Since KAMP-862 an album whose files all carry a release MBID is
looked up by it (``rank_by_mbid``). Misses never fail the run; they are
counted.

A tree without ``kamp_core/album_evidence.py`` (before KAMP-839) is refused
with exit 2, "module missing": it is neither a pass nor a failure.
"""

from __future__ import annotations

import csv
import io
import json
import os
import tempfile
import time
from collections import Counter, defaultdict
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import unquote_plus

from kamp_core.album_tags import TrackTags

from ..controls import PRODUCTION_FILES, HarnessCannotFail, Outcome, StateSnapshot
from ..isolation import ScratchLayout
from .fixture import (
    copy_album,
    find_albums,
    fixture_counts,
    hash_tree,
    manifest_changes,
)
from .guard import EXIT_REFUSED, check_run_paths
from .kamp_side import ChildResult, run_child
from .mbcache import CacheServer, MusicBrainzCache
from .reader import audio_files, read_tags, write_mp3_tags, write_silent_mp3
from .reference import (
    AlbumReference,
    MusicBrainzSource,
    musicbrainzngs_at,
    reference_for,
)
from .report import _margin_bucket, _score_bucket
from .run import _IDENTITY_FILES, RunOptions, _Checks, _production, _tree_sha
from .standin import Catalogue, StandInMusicBrainz

#: The ``--states`` value that selects this mode.
EVIDENCE_STATES = ("original", "evidence")

EVIDENCE_CHILD = Path(__file__).resolve().parent / "evidence_child.py"

#: The module a tree must have for this mode (KAMP-839).
EVIDENCE_MODULE = "kamp_core/album_evidence.py"

#: What the cache answers an offline miss with (mbcache.MusicBrainzCache).
CACHE_MISS_STATUS = 400

#: The control cache's identity: it only ever reaches the loopback stand-in.
CONTROL_USER_AGENT = "kamp-harness-evidence/0 ( loopback stand-in only )"

OUTCOMES = ("auto_fix", "fix_and_flag", "hold")

# ---------------------------------------------------------------- controls

_BAND = "Evidence Control Band"
_DATE = "2010-06-01"
# KAMP-866's artist controls.
_VA = "Various Artists"
_FEAT_JOIN = " feat. "
_FEAT = f"{_BAND}{_FEAT_JOIN}Evidence Guest Singer"
_COMPILATION = (
    "Evidence Act Xavier",
    "Evidence Act Yolanda",
    "Evidence Act Zed",
    "Evidence Act Wanda",
    "Evidence Act Victor",
)
#: E17b's files: real per-track artists, one of them spelled differently
#: from its credit ("Yy"), so a write would show.
_SAMPLER_FILES = (
    "Evidence Act Xavier",
    "Yy",
    "Evidence Act Zed",
    "Evidence Act Wanda",
    "Evidence Act Victor",
)
_LENGTHS_MS = (201000, 187000, 240000, 305000, 222000, 263000, 198000, 251000)


def _mbid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


@dataclass(frozen=True)
class EvidenceControl:
    """One control album and exactly what the evidence must decide."""

    name: str
    number: int
    album: str
    status: str
    reasons: tuple[str, ...] = ()
    #: Tracks on the release (and files, unless *files* says fewer).
    tracks: int = 5
    files: int | None = None
    #: KAMP-866: the release's artist credit, each track's own credit (""
    #: for none of its own, so MusicBrainz sends the release's), each
    #: file's artist (default: the release artist), and each file's artist
    #: on disk after the run (empty: not checked).
    release_artist: str = _BAND
    credits: tuple[str, ...] = ()
    file_artists: tuple[str, ...] = ()
    disk_artists: tuple[str, ...] = ()
    #: KAMP-866: whether the run writes the release (the gate passes).
    written: bool = True
    #: KAMP-862: the files carry the release MBID (an all-tagged album).
    claimed: bool = False
    #: KAMP-862: the stand-in answers this status for the release's lookup
    #: (0: none). The hold it causes is the decision under test, so
    #: :func:`classify` does not read it as a miss or an outage.
    force: int = 0

    @property
    def key(self) -> str:
        # "V" sorts after the real albums and the other modes' controls.
        return f"V{self.number:02d} - {self.album}"

    @property
    def release(self) -> int:
        return 83900 + self.number * 10 + 1

    def title(self, i: int) -> str:
        return f"{self.album} Song {i}"

    def credit(self, i: int) -> str:
        """Track *i*'s credit as MusicBrainz serves it (its own, else the
        release's)."""
        own = self.credits[i - 1] if i <= len(self.credits) else ""
        return own or self.release_artist

    def file_artist(self, i: int) -> str:
        return self.file_artists[i - 1] if self.file_artists else self.release_artist


#: Written from the code before the first run (the KAMP-839 build report
#: keeps the table with its reasoning).
EVIDENCE_CONTROLS: tuple[EvidenceControl, ...] = (
    EvidenceControl("E1-clean", 1, "Evidence Clean Sweep", "auto_fix"),
    EvidenceControl(
        "E2-twin-editions",
        2,
        "Evidence Twin Pressing",
        "fix_and_flag",
        ("several_close_matches",),
    ),
    EvidenceControl(
        "E3-numbers-from-names",
        3,
        "Evidence Numbered Names",
        "fix_and_flag",
        ("no_track_numbers",),
    ),
    EvidenceControl(
        "E4-one-year-off", 4, "Evidence Year Apart", "fix_and_flag", ("year_conflict",)
    ),
    EvidenceControl(
        "E5-six-of-eight",
        5,
        "Evidence Short Folder",
        "hold",
        ("incomplete_tracklist",),
        tracks=8,
        files=6,
    ),
    EvidenceControl(
        "E6-lengths-off", 6, "Evidence Long Takes", "hold", ("low_confidence_match",)
    ),
    EvidenceControl(
        "E7-not-in-catalogue", 7, "Evidence Nowhere Found", "hold", ("no_match_found",)
    ),
    EvidenceControl(
        "E8-album-blank",
        8,
        "Evidence Blank Album",
        "fix_and_flag",
        ("missing_artist_or_album",),
    ),
    EvidenceControl(
        "E9-three-tracks",
        9,
        "Evidence Three Songs",
        "fix_and_flag",
        ("low_confidence_match",),
        tracks=3,
    ),
    EvidenceControl(
        "E10-unreadable-file",
        10,
        "Evidence Broken File",
        "hold",
        ("unknown_tracks_present",),
    ),
    EvidenceControl("E11-bandcamp", 11, "Evidence Bought Copy", "exempt"),
    EvidenceControl(
        "E12-user-title", 12, "Evidence User Title", "fix_and_flag", ("user_edit_kept",)
    ),
    # KAMP-861: tier 2 is ranked as one candidate. Titles differ from the
    # release's ("Unlisted N" vs "Song N") but everything else agrees, so
    # the evidence is about 0.958 (TIER_TWO_EVIDENCE), "confident". KAMP-862
    # writes it and flags it: matched by the album name alone.
    EvidenceControl(
        "E13-album-search-only",
        13,
        "Evidence Album Search",
        "fix_and_flag",
        ("album_search_only",),
    ),
    EvidenceControl(
        "E14-withheld", 14, "Evidence Withheld Lookups", "not measured: cache miss"
    ),
    # KAMP-862: an all-tagged album is looked up by its claimed MBID, one
    # request and no search, and decided like any other (before, it was
    # never looked up: "not measured: no candidate path").
    EvidenceControl(
        "E15-already-tagged",
        15,
        "Evidence Already Tagged",
        "auto_fix",
        claimed=True,
    ),
    # KAMP-861: "Unlisted" titles force tier 2, and the album search lists a
    # ghost first (deleted since indexing: its lookup answers 404). The 404
    # is skipped and the real release ranked, as E13. Before KAMP-861 the
    # 404 quarantined the album (hold, no_match_found, tier none).
    EvidenceControl(
        "E16-first-lookup-gone",
        16,
        "Evidence First Lookup Gone",
        "fix_and_flag",
        ("album_search_only",),
    ),
    # KAMP-866: a track's artist only from its own credit. Every file's album
    # is the release title, so the gate's album comparison can never be why
    # one of these fails. Main writes the release artist on every track, so
    # it fails E17, E18 and E18b, and passes E17b (gated on both trees).
    EvidenceControl(
        "E17-compilation-va",
        17,
        "Evidence Credit Mix",
        "auto_fix",
        release_artist=_VA,
        credits=_COMPILATION,
        file_artists=(_VA,) * 5,
        disk_artists=_COMPILATION,
    ),
    # Gated before KAMP-862 (track 1's file artist is not the release's);
    # the evidence writes it, each track taking its own credit.
    EvidenceControl(
        "E17b-compilation-real-artists",
        18,
        "Evidence Credit Sampler",
        "auto_fix",
        release_artist=_VA,
        credits=_COMPILATION,
        file_artists=_SAMPLER_FILES,
        disk_artists=_COMPILATION,
    ),
    EvidenceControl(
        "E18-feat-track-two",
        19,
        "Evidence Guest Two",
        "auto_fix",
        credits=("", _FEAT),
        disk_artists=(_BAND, _FEAT, _BAND, _BAND, _BAND),
    ),
    EvidenceControl(
        "E18b-feat-track-one",
        20,
        "Evidence Guest One",
        "auto_fix",
        credits=(_FEAT,),
        disk_artists=(_FEAT, _BAND, _BAND, _BAND, _BAND),
    ),
    # KAMP-862: the lookup outcomes. E19's claimed release answers 503 on
    # every attempt: MusicBrainz could not be reached, so it holds.
    EvidenceControl(
        "E19-lookup-unavailable",
        21,
        "Evidence Unreachable Lookup",
        "hold",
        ("lookup_failed",),
        claimed=True,
        force=503,
    ),
    # A tagged EP of three tracks: looked up by MBID, and still weak (three
    # lengths can't be compared), so written and flagged.
    EvidenceControl(
        "E20-tagged-ep",
        22,
        "Evidence Tagged Short Play",
        "fix_and_flag",
        ("low_confidence_match",),
        tracks=3,
        claimed=True,
    ),
    # E21's claimed release answers 400: MusicBrainz refused the request.
    EvidenceControl(
        "E21-lookup-refused",
        23,
        "Evidence Refused Lookup",
        "hold",
        ("lookup_refused",),
        claimed=True,
        force=400,
    ),
)

#: KAMP-862: the controls the product looks up by their claimed MBID, with
#: exactly one lookup request each (E19's 503 may be retried, so it is apart).
_ONE_MBID_LOOKUP = ("E15-", "E20-", "E21-")

#: The KAMP-866 controls (artists checked on disk and in the evidence).
_ARTIST_CONTROLS = ("E17-", "E17b-", "E18-", "E18b-")

CONTROL_NAMES = tuple(c.name for c in EVIDENCE_CONTROLS)
_BY_NAME = {c.name: c for c in EVIDENCE_CONTROLS}

#: E12's edited title, and the file whose provenance says the user set it.
USER_TITLE = "Evidence Renamed By Hand"
#: E2's second edition: identical, so the scorer can only tie them.
TWIN_RELEASE = 83922
#: E16's ghost: listed by the album search ahead of the real release (a
#: lower MBID with the same score), answering 404 on lookup.
GHOST_RELEASE = 84060
#: Controls whose files carry titles no recording search matches.
_UNLISTED = ("E13-", "E16-")

#: What E13 and E16 must show besides their outcome (written before the
#: first run; a test pins them against the stand-in's real release body).
#: Titles "<album> Unlisted N" vs "<album> Song N" are similar but not equal,
#: and album, artist, track count and lengths all agree. The title
#: similarity (0.825 and 0.854), and so the evidence, depends on the album
#: name's length; the test pins both against the served body.
TIER_TWO_EVIDENCE = {"E13-": 0.958, "E16-": 0.965}
TIER_TWO_LOOKUPS = {"E13-": 1, "E16-": 2}


def _per_control(table: Mapping[str, Any], spec: EvidenceControl) -> Any:
    return next(v for prefix, v in table.items() if spec.name.startswith(prefix))


def _file_name(spec: EvidenceControl, i: int) -> str:
    return f"{i:02d} - {spec.title(i)}.mp3"


#: Stable artist ids for the KAMP-866 credits (83900 is the band's).
_ARTIST_IDS = {
    name: _mbid(83800 + n)
    for n, name in enumerate((_VA, "Evidence Guest Singer", *_COMPILATION), start=1)
}


def _credit_list(phrase: str) -> list[dict[str, str]]:
    """The catalogue credit for *phrase* ("A feat. B" is two name-credits)."""
    names = phrase.split(_FEAT_JOIN)
    out = []
    for k, name in enumerate(names):
        c = {
            "name": name,
            "artist_id": _mbid(83900) if name == _BAND else _ARTIST_IDS[name],
            "sort_name": name,
        }
        if k < len(names) - 1:
            c["joinphrase"] = _FEAT_JOIN
        out.append(c)
    return out


def _track_credit(spec: EvidenceControl, i: int) -> dict[str, Any]:
    """A track's own catalogue credit, when the control gives it one."""
    own = spec.credits[i - 1] if i <= len(spec.credits) else ""
    return {"artist_credit": _credit_list(own)} if own else {}


def _release_obj(spec: EvidenceControl, mbid: int) -> dict[str, Any]:
    return {
        "id": _mbid(mbid),
        "title": spec.album,
        "artist_credit": _credit_list(spec.release_artist),
        "date": _DATE,
        "country": "XW",
        "status": "Official",
        "release_group": {
            "id": _mbid(spec.release + 5),
            "primary_type": "Album",
            "first_release_date": _DATE[:4],
        },
        "media": [
            {
                "position": 1,
                "format": "CD",
                "tracks": [
                    {
                        "number": str(i),
                        "title": spec.title(i),
                        "length": _LENGTHS_MS[i - 1],
                        # Shared by the twin: one recording on both editions.
                        "recording_id": _mbid(spec.release * 100 + i),
                        **_track_credit(spec, i),
                    }
                    for i in range(1, spec.tracks + 1)
                ],
            }
        ],
    }


def control_catalogue() -> Catalogue:
    """The controls' releases (E7 is deliberately absent; E16's ghost is
    listed by search but 404s on lookup)."""
    releases = []
    for spec in EVIDENCE_CONTROLS:
        if spec.name.startswith("E7-"):
            continue
        releases.append(_release_obj(spec, spec.release))
        if spec.name.startswith("E2-"):
            releases.append(_release_obj(spec, TWIN_RELEASE))
        if spec.name.startswith("E16-"):
            releases.append(_release_obj(spec, GHOST_RELEASE))
    return Catalogue.of(releases, ghosts=[_mbid(GHOST_RELEASE)])


def stand_in_catalogue() -> Catalogue:
    """The committed fixture catalogue plus the controls' releases."""
    return Catalogue.load().merged(control_catalogue())


def withheld(key: str) -> bool:
    """E14's lookups: every request naming its album answers as a miss."""
    return "evidence withheld lookups" in unquote_plus(key).lower()


def control_provenance() -> dict[str, dict[str, dict[str, str]]]:
    """E12's synthetic KAMP-840 provenance: the user set track 1's title."""
    spec = _BY_NAME["E12-user-title"]
    return {spec.key: {_file_name(spec, 1): {"title": "user"}}}


def build_evidence_controls(dest: Path) -> list[EvidenceControl]:
    """Write every control album under ``dest/<key>/``."""
    for spec in EVIDENCE_CONTROLS:
        n = spec.files or spec.tracks
        for i in range(1, n + 1):
            path = dest / spec.key / _file_name(spec, i)
            title = spec.title(i)
            length = _LENGTHS_MS[i - 1]
            if spec.name.startswith("E6-"):
                length += 40_000
            if spec.name.startswith(_UNLISTED):
                title = f"{spec.album} Unlisted {i}"
            if spec.name.startswith("E12-") and i == 1:
                title = USER_TITLE
            if spec.name.startswith("E10-") and i == n:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"")  # unreadable: unknown, never empty
                continue
            write_silent_mp3(path, length)
            tags = TrackTags(
                rel_path="",
                album="" if spec.name.startswith("E8-") else spec.album,
                album_artist=spec.release_artist,
                artist=spec.file_artist(i),
                title=title,
                track_number=i,
                track_total=spec.tracks,
                date="1987" if spec.name.startswith("E4-") and i == 2 else _DATE,
                sale_item_id=(
                    "83911001" if spec.name.startswith("E11-") and i == 3 else ""
                ),
                release_mbid=_mbid(spec.release) if spec.claimed else "",
            )
            drop = ("track_number",) if spec.name.startswith("E3-") else ()
            write_mp3_tags(path, tags, drop=drop)
    return list(EVIDENCE_CONTROLS)


# ---------------------------------------------------------------- classify


def forced_statuses() -> dict[str, int]:
    """Lookup path prefix -> status, for the controls that force one."""
    return {
        f"/ws/2/release/{_mbid(spec.release)}": spec.force
        for spec in EVIDENCE_CONTROLS
        if spec.force
    }


def forced_status(key: str) -> int:
    """The status the control cache answers *key* with itself (0: none)."""
    return next(
        (
            status
            for prefix, status in forced_statuses().items()
            if key.startswith(prefix)
        ),
        0,
    )


def classify(record: Mapping[str, Any], *, forced: bool = False) -> str:
    """What one album's record says: an outcome, ``exempt``, or why it was
    not measured. Never "hold" for a lookup that could not happen.

    *forced* (KAMP-862): the control forced its HTTP status on purpose, so
    the miss and upstream rules are skipped and the decision is read."""
    ev: Mapping[str, Any] = record.get("evidence") or {}
    if not ev.get("assessed"):
        return "not measured: no local assessment"
    if ev.get("build_error"):
        return "error: evidence"
    decision = ev["decision"]
    if decision["outcome"] == "exempt":
        return "exempt"
    codes = [] if forced else ev.get("http_codes", [])
    if CACHE_MISS_STATUS in codes:
        return "not measured: cache miss"
    if any(int(c) >= 500 for c in codes):
        return "not measured: upstream failure"
    if not ev.get("lookup_called"):
        return "not measured: no candidate path"
    return str(decision["outcome"])


def _reasons(record: Mapping[str, Any]) -> tuple[str, ...]:
    ev = record.get("evidence") or {}
    return tuple((ev.get("decision") or {}).get("reasons", ()))


def _mb_values(record: Mapping[str, Any]) -> list[list[Any]]:
    ev = record.get("evidence") or {}
    return list((ev.get("decision") or {}).get("mb_values", []))


def check_evidence_controls(records: Mapping[str, Mapping[str, Any]]) -> list[Outcome]:
    """One Outcome per control (by name); *records* is keyed by album key."""
    out = []
    for spec in EVIDENCE_CONTROLS:
        record = records.get(spec.key)
        if record is None:
            out.append(Outcome(spec.name, "FAIL", "never ran"))
            continue
        status = classify(record, forced=bool(spec.force))
        reasons = _reasons(record)
        ev = record.get("evidence") or {}
        problems = []
        if status != spec.status:
            problems.append(f"status {status!r}, expected {spec.status!r}")
        if status in OUTCOMES and reasons != spec.reasons:
            problems.append(f"reasons {list(reasons)}, expected {list(spec.reasons)}")
        if status == "hold" and _mb_values(record):
            problems.append("a hold carries MusicBrainz values")
        problems += _extra_checks(spec, ev)
        shown = f" {list(reasons)}" if status in OUTCOMES else ""
        detail = f"{status}{shown}" + (
            f" ({ev.get('build_error', '').strip().splitlines()[-1]})"
            if ev.get("build_error")
            else ""
        )
        out.append(
            Outcome(
                spec.name,
                "FAIL" if problems else "PASS",
                detail + (f": {'; '.join(problems)}" if problems else ""),
            )
        )
    return out


def _extra_checks(spec: EvidenceControl, ev: Mapping[str, Any]) -> list[str]:
    decision = ev.get("decision") or {}
    match = ev.get("match") or {}
    problems = []
    if spec.name.startswith("E1-") and not decision.get("mb_values"):
        problems.append("a clean match writes no MusicBrainz value")
    if spec.name.startswith("E2-") and match.get("margin") != 0.0:
        problems.append(f"margin {match.get('margin')}, expected 0.0")
    if spec.name.startswith("E7-") and ev.get("tier") != "none":
        problems.append(f"tier {ev.get('tier')!r}, expected 'none'")
    if spec.name.startswith(_UNLISTED):
        problems += _tier_two_checks(spec, ev)
    if spec.name.startswith(_ARTIST_CONTROLS):
        problems += _artist_checks(spec, ev)
    if spec.name.startswith("E10-"):
        c = ev.get("completeness") or {}
        shares = [
            c.get(k) for k in ("track_number", "album", "album_artist", "year", "title")
        ]
        if (c.get("known_tracks"), c.get("unknown_tracks")) != (4, 1) or shares != [
            1.0
        ] * 5:
            problems.append(f"completeness {c}, expected 4 known, 1 unknown, all 1.0")
    if spec.claimed:
        problems += _claimed_checks(spec, ev)
    if spec.name.startswith("E12-"):
        rel = _file_name(spec, 1)
        written = {(r, f) for r, f, _ in decision.get("mb_values", [])}
        kept = {tuple(k) for k in decision.get("kept_user_fields", [])}
        if (rel, "title") in written or (rel, "title") not in kept:
            problems.append("the user's title is not kept out of MusicBrainz's values")
    return problems


def _claimed_checks(spec: EvidenceControl, ev: Mapping[str, Any]) -> list[str]:
    """E15/E19/E20/E21 (KAMP-862): looked up by the claimed MBID, no search,
    decided by the product itself."""
    problems = []
    calls = list(ev.get("mb_calls") or [])
    if not ev.get("lookup_called"):
        problems.append("never looked up")
    if any(c != "get_release_by_id" for c in calls):
        problems.append(f"calls {calls}, expected release lookups only")
    if spec.name.startswith(_ONE_MBID_LOOKUP) and len(calls) != 1:
        problems.append(f"{len(calls)} release lookups, expected exactly 1")
    if ev.get("decided_by") != "product":
        problems.append("the pipeline made no decision of its own")
    match = ev.get("match") or {}
    if not spec.force and match.get("source") != "mbid":
        problems.append(f"source {match.get('source')!r}, expected 'mbid'")
    codes = list(ev.get("http_codes") or [])
    if codes != ([spec.force] if spec.force else []):
        problems.append(
            f"http_codes {codes}, expected {[spec.force] if spec.force else []}"
        )
    return problems


def _tier_two_checks(spec: EvidenceControl, ev: Mapping[str, Any]) -> list[str]:
    """E13/E16 (KAMP-861): tier 2 ranked as one candidate, at its cost."""
    match = ev.get("match") or {}
    decision = ev.get("decision") or {}
    problems = []
    if ev.get("tier") != "ranked":
        problems.append(f"tier {ev.get('tier')!r}, expected 'ranked'")
    if match.get("candidates") != 1 or match.get("margin") is not None:
        problems.append(
            f"candidates {match.get('candidates')} margin {match.get('margin')},"
            " expected 1 and None"
        )
    if match.get("confidence") != "confident":
        problems.append(f"confidence {match.get('confidence')!r}, expected confident")
    evidence = match.get("evidence")
    expected = _per_control(TIER_TWO_EVIDENCE, spec)
    if evidence is None or abs(float(evidence) - expected) > 0.005:
        problems.append(f"evidence {evidence}, expected ~{expected}")
    if not decision.get("mb_values"):
        problems.append("no MusicBrainz values")
    want = _per_control(TIER_TWO_LOOKUPS, spec)
    lookups = list(ev.get("mb_calls") or []).count("get_release_by_id")
    if lookups != want:
        problems.append(f"{lookups} release lookups, expected exactly {want}")
    codes = list(ev.get("http_codes") or [])
    expected_codes = [404] if spec.name.startswith("E16-") else []
    if codes != expected_codes:
        problems.append(f"http_codes {codes}, expected {expected_codes}")
    return problems


def _artist_checks(spec: EvidenceControl, ev: Mapping[str, Any]) -> list[str]:
    """E17/E17b/E18/E18b (KAMP-866): the artists on disk after the run, the
    release written or not, and the artists the evidence proposes."""
    problems = []
    on_disk = sorted(ev.get("on_disk") or [], key=lambda t: t.get("track_number") or 0)
    n = spec.files or spec.tracks
    if len(on_disk) != n:
        return [f"{len(on_disk)} files on disk, expected {n}"]
    artists = tuple(t.get("artist", "") for t in on_disk)
    if artists != spec.disk_artists:
        problems.append(
            f"artists on disk {list(artists)}, expected {list(spec.disk_artists)}"
        )
    release_ids = {t.get("release_mbid", "") for t in on_disk}
    want_release = {_mbid(spec.release)} if spec.written else {""}
    if release_ids != want_release:
        problems.append(
            f"release ids on disk {sorted(release_ids)}, expected {sorted(want_release)}"
        )
    if spec.written:
        recordings = [t.get("recording_mbid", "") for t in on_disk]
        want = [_mbid(spec.release * 100 + i) for i in range(1, n + 1)]
        if recordings != want:
            problems.append("recording ids not written")
        album_artists = {t.get("album_artist", "") for t in on_disk}
        if album_artists != {spec.release_artist}:
            problems.append(f"album artists on disk {sorted(album_artists)}")
        proposed = {
            rel: value
            for rel, name, value in (ev.get("decision") or {}).get("mb_values", [])
            if name == "artist"
        }
        want_proposed = {_file_name(spec, i): spec.credit(i) for i in range(1, n + 1)}
        if proposed != want_proposed:
            problems.append(
                f"evidence proposes artists {proposed}, expected {want_proposed}"
            )
    return problems


# ------------------------------------------------- direct calls (KAMP-861)


@dataclass(frozen=True)
class DirectCall:
    """A ``tagger.rank_by_mbid`` call the evidence child makes directly,
    since no pipeline path calls it yet (KAMP-862 wires it in)."""

    name: str
    control: str  # whose files are the observed tracks
    mbid: int


DIRECT_CALLS = (
    # The files' own release: one lookup, ranked as the mbid source.
    DirectCall("M1-rank-by-mbid", "E15-already-tagged", 84051),
    # E7's release is not in the catalogue: one 404, then a plain error.
    DirectCall("M2-rank-by-mbid-gone", "E15-already-tagged", 83971),
)

MISSING_RANK_BY_MBID = "not measured: rank_by_mbid missing"


def direct_call_config(src: Path) -> list[dict[str, Any]]:
    """The evidence child's ``direct`` config: files and MBIDs per call."""
    return [
        {
            "name": c.name,
            "files": str(src / _BY_NAME[c.control].key),
            "mbids": [_mbid(c.mbid)],
        }
        for c in DIRECT_CALLS
    ]


def check_direct_calls(results: Mapping[str, Mapping[str, Any]]) -> list[Outcome]:
    """One Outcome per direct call. A tree without ``rank_by_mbid`` (before
    KAMP-861) says so in the detail; it is still a FAIL, because a check
    that can't run never passes (scripts/CLAUDE.md)."""
    out = []
    for call in DIRECT_CALLS:
        r = results.get(call.name)
        if r is None:
            out.append(Outcome(call.name, "FAIL", "never ran"))
            continue
        if r.get("missing"):
            out.append(Outcome(call.name, "FAIL", MISSING_RANK_BY_MBID))
            continue
        problems = []
        lookups = list(r.get("mb_calls") or []).count("get_release_by_id")
        if lookups != 1:
            problems.append(f"{lookups} lookups, expected exactly 1")
        if call.name.startswith("M1-"):
            if r.get("source") != "mbid" or r.get("candidates") != 1:
                problems.append(
                    f"source {r.get('source')!r} candidates {r.get('candidates')},"
                    " expected 'mbid' and 1"
                )
            if r.get("best") != _mbid(call.mbid):
                problems.append(f"best {r.get('best')}, expected {_mbid(call.mbid)}")
            if r.get("evidence") != 1.0:
                problems.append(f"evidence {r.get('evidence')}, expected 1.0")
            if not any(line.endswith(" via=mbid") for line in r.get("log", [])):
                problems.append("no ' via=mbid' scoring line")
        else:
            # KAMP-874 typed the failure: still a TaggingError, never the
            # ReleaseNotFoundError a hydrate that kept the 404 raises.
            if r.get("error_type") != "NoReleaseFoundError":
                problems.append(
                    f"raised {r.get('error_type')!r}, expected NoReleaseFoundError"
                )
            if "none of the files' release MBIDs resolved" not in r.get("error", ""):
                problems.append(f"error {r.get('error')!r}")
            if r.get("http_codes") != [404]:
                problems.append(f"http_codes {r.get('http_codes')}, expected [404]")
        detail = "; ".join(problems) if problems else "as expected"
        out.append(Outcome(call.name, "FAIL" if problems else "PASS", detail))
    return out


def require_controls(outcomes: Sequence[Outcome]) -> None:
    """Raise HarnessCannotFail unless every control passed."""
    failed = [f"{o.name}: {o.detail}" for o in outcomes if not o.passed]
    if failed:
        raise HarnessCannotFail("evidence controls failed: " + " | ".join(failed))


# ------------------------------------------- record comparison (KAMP-874)

#: The type names KAMP-874 gave the lookup failures. Before it, each was a
#: bare TaggingError, so comparing a tree before it with one after it
#: rewrites exactly this leading name, and nothing else, to TaggingError.
TYPED_LOOKUP_ERRORS = (
    "NoReleaseFoundError",
    "LookupRefusedError",
    "LookupUnavailableError",
)

#: The only fields the normaliser touches: (records, dotted path).
#: Module-level so the in-process normaliser mutants can widen it.
NORMALISED_FIELDS: dict[str, tuple[str, ...]] = {
    "outcomes": ("evidence.lookup_error",),
    "direct": ("error_type",),
}

#: Fields that may hold a traceback; each must be empty in every outcome
#: record (a crash is a finding, and line numbers differ between trees).
TRACEBACK_FIELDS = ("error", "evidence.build_error")

#: Timing keys, dropped anywhere in a record before the comparison.
TIMING_KEYS = frozenset({"seconds", "stages"})

COMPARE_TRACEBACKS = "compare-tracebacks"
COMPARE_NORMALISATION = "compare-normalisation"
COMPARE_PREFIX = "compare:"


def normalise_type_name(value: Any) -> Any:
    """``NoReleaseFoundError: ...`` -> ``TaggingError: ...`` (the leading
    type name only); any other value unchanged."""
    if not isinstance(value, str):
        return value
    for name in TYPED_LOOKUP_ERRORS:
        if value == name or value.startswith(name + ":"):
            return "TaggingError" + value[len(name) :]
    return value


#: The normaliser :func:`normalised_records` applies; replaced by the
#: in-process mutants only.
NORMALISER: Callable[[Any], Any] = normalise_type_name


def expected_rewrites() -> frozenset[tuple[str, str, str]]:
    """(records, item, field) a tree before KAMP-874 differs in by type name
    only: E7's tier-2 miss, E14's refused (withheld) lookup, M2's error."""
    e7, e14 = _BY_NAME["E7-not-in-catalogue"].key, _BY_NAME["E14-withheld"].key
    return frozenset(
        {
            ("outcomes", e7, "evidence.lookup_error"),
            ("outcomes", e14, "evidence.lookup_error"),
            ("direct", "M2-rank-by-mbid-gone", "error_type"),
        }
    )


@dataclass
class TreeRecords:
    """One tree's evidence-child records: ``outcomes.jsonl`` by item and
    ``direct.json`` by call name."""

    outcomes: dict[str, dict[str, Any]]
    direct: dict[str, dict[str, Any]]

    @classmethod
    def load(cls, run_scratch: Path) -> "TreeRecords":
        """The controls child's records under a :func:`run_evidence` scratch."""
        out = run_scratch / "controls" / "kamp-out"
        outcomes_path = out / "outcomes.jsonl"
        outcomes: dict[str, dict[str, Any]] = {}
        if outcomes_path.exists():
            for line in outcomes_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    record = json.loads(line)
                    outcomes[record["item"]] = record
        direct_path = out / "direct.json"
        direct = (
            json.loads(direct_path.read_text(encoding="utf-8"))
            if direct_path.exists()
            else {}
        )
        return cls(outcomes, direct)


def _get(record: Mapping[str, Any], dotted: str) -> Any:
    node: Any = record
    for part in dotted.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return None
        node = node[part]
    return node


def _set(record: dict[str, Any], dotted: str, value: Any) -> None:
    *parents, last = dotted.split(".")
    node = record
    for part in parents:
        node = node[part]
    node[last] = value


def _strip_timings(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _strip_timings(v) for k, v in value.items() if k not in TIMING_KEYS}
    if isinstance(value, list):
        return [_strip_timings(v) for v in value]
    return value


@dataclass(frozen=True)
class Rewrite:
    records: str
    item: str
    field: str
    raw: Any
    new: Any

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.records, self.item, self.field)

    @property
    def prefix_only(self) -> bool:
        """The rewrite changed the leading type name and nothing after it."""
        if not isinstance(self.raw, str) or not isinstance(self.new, str):
            return False
        name = next(
            (
                n
                for n in TYPED_LOOKUP_ERRORS
                if self.raw == n or self.raw.startswith(n + ":")
            ),
            None,
        )
        return (
            name is not None
            and self.new.startswith("TaggingError")
            and self.new[len("TaggingError") :] == self.raw[len(name) :]
        )


def normalised_records(tree: TreeRecords) -> tuple[TreeRecords, list[Rewrite]]:
    """*tree* without timings and with :data:`NORMALISED_FIELDS` passed
    through :data:`NORMALISER`; and every value the normaliser changed."""
    rewrites: list[Rewrite] = []
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for kind, records in (("outcomes", tree.outcomes), ("direct", tree.direct)):
        out[kind] = {}
        for item, record in records.items():
            copy: dict[str, Any] = json.loads(json.dumps(_strip_timings(record)))
            for field in NORMALISED_FIELDS.get(kind, ()):
                raw = _get(copy, field)
                if raw is None:
                    continue
                new = NORMALISER(raw)
                if new != raw:
                    rewrites.append(Rewrite(kind, item, field, raw, new))
                    _set(copy, field, new)
            out[kind][item] = copy
    return TreeRecords(out["outcomes"], out["direct"]), rewrites


def _differences(a: Any, b: Any, path: str = "") -> list[str]:
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        diffs = []
        for k in sorted(set(a) | set(b)):
            sub = f"{path}.{k}" if path else str(k)
            if k not in a or k not in b:
                diffs.append(sub)
            else:
                diffs += _differences(a[k], b[k], sub)
        return diffs
    return [] if a == b else [path or "(value)"]


def compare_names() -> tuple[str, ...]:
    """Every outcome :func:`compare_records` reports, in order."""
    return (
        COMPARE_TRACEBACKS,
        COMPARE_NORMALISATION,
        *(COMPARE_PREFIX + n for n in CONTROL_NAMES),
        *(COMPARE_PREFIX + c.name for c in DIRECT_CALLS),
    )


def compare_records(main: TreeRecords, branch: TreeRecords) -> list[Outcome]:
    """KAMP-874's proof: the two trees' records are identical once the
    lookup errors' new type names are read as TaggingError.

    1. Every traceback field is empty in both trees (a FAIL prints it).
    2. Timings are dropped.
    3. Only :data:`NORMALISED_FIELDS` are normalised, each rewrite changes
       only the leading type name, and the rewritten fields are exactly
       :func:`expected_rewrites`.
    4. The normalised records are identical, per control and direct call.
    """
    out: list[Outcome] = []
    tracebacks = [
        f"{label} {item} {field}: {str(_get(r, field)).strip()[-300:]}"
        for label, tree in (("main", main), ("branch", branch))
        for item, r in sorted(tree.outcomes.items())
        for field in TRACEBACK_FIELDS
        if _get(r, field)
    ]
    out.append(
        Outcome(
            COMPARE_TRACEBACKS,
            "FAIL" if tracebacks else "PASS",
            " | ".join(tracebacks) if tracebacks else "no traceback in any record",
        )
    )

    norm_main, rw_main = normalised_records(main)
    norm_branch, rw_branch = normalised_records(branch)
    rewrites = rw_main + rw_branch
    problems = [
        f"{r.records} {r.item} {r.field}: {r.raw!r} -> {r.new!r} is not the type name only"
        for r in rewrites
        if not r.prefix_only
    ]
    got = {r.key for r in rewrites}
    want = expected_rewrites()
    if got != want:
        problems.append(
            f"rewrote {sorted(got - want)} beyond, and missed {sorted(want - got)}"
        )
    out.append(
        Outcome(
            COMPARE_NORMALISATION,
            "FAIL" if problems else "PASS",
            (
                "; ".join(problems)
                if problems
                else f"type name only, on exactly {len(want)} fields"
            ),
        )
    )

    def one(name: str, a: Any, b: Any) -> Outcome:
        if a is None or b is None:
            missing = [t for t, r in (("main", a), ("branch", b)) if r is None]
            return Outcome(COMPARE_PREFIX + name, "FAIL", f"no record in {missing}")
        diffs = _differences(a, b)
        return Outcome(
            COMPARE_PREFIX + name,
            "FAIL" if diffs else "PASS",
            f"differs in {diffs[:8]}" if diffs else "identical",
        )

    for spec in EVIDENCE_CONTROLS:
        out.append(
            one(
                spec.name,
                norm_main.outcomes.get(spec.key),
                norm_branch.outcomes.get(spec.key),
            )
        )
    for call in DIRECT_CALLS:
        out.append(
            one(
                call.name,
                norm_main.direct.get(call.name),
                norm_branch.direct.get(call.name),
            )
        )
    return out


# ---------------------------------------------------------------- the report


@dataclass
class EvidenceAlbum:
    key: str
    record: dict[str, Any]
    reference: AlbumReference | None = None

    @property
    def status(self) -> str:
        return classify(self.record)

    @property
    def match(self) -> dict[str, Any]:
        return dict((self.record.get("evidence") or {}).get("match") or {})

    @property
    def tier(self) -> str:
        return str((self.record.get("evidence") or {}).get("tier", ""))

    @property
    def agreement(self) -> str:
        ref = self.reference
        if ref is None or not ref.info.matched or not ref.release_id:
            return "no_reference"
        chosen = self.match.get("best_mbid", "")
        if not chosen:
            return "no_ranked_choice"
        return "agree" if chosen == ref.release_id else "disagree"


def _sorted_counts(values: Iterable[str]) -> dict[str, int]:
    return dict(sorted(Counter(values).items()))


def evidence_summary(albums: Sequence[EvidenceAlbum]) -> dict[str, Any]:
    statuses = [a.status for a in albums]
    measured = [a for a in albums if a.status in OUTCOMES]
    by_outcome: dict[str, list[EvidenceAlbum]] = defaultdict(list)
    for a in measured:
        by_outcome[a.status].append(a)

    def hist(key: str, bucket: Any) -> dict[str, dict[str, int]]:
        return {
            o: _sorted_counts(
                bucket(a.match[key])
                for a in by_outcome[o]
                if a.match.get(key) is not None
            )
            for o in OUTCOMES
        }

    constants = next(
        ((a.record.get("evidence") or {}).get("constants") for a in albums if a.match),
        None,
    )
    return {
        "schema_version": 1,
        "albums": len(albums),
        "measured": len(measured),
        "not_measured": _sorted_counts(
            s.split(": ", 1)[1] for s in statuses if s.startswith("not measured")
        ),
        "exempt": statuses.count("exempt"),
        "errors": statuses.count("error: evidence"),
        "outcomes": {o: statuses.count(o) for o in OUTCOMES},
        "reasons": _sorted_counts(r for a in measured for r in _reasons(a.record)),
        "reasons_by_outcome": {
            o: _sorted_counts(r for a in by_outcome[o] for r in _reasons(a.record))
            for o in OUTCOMES
        },
        "best_score_histogram": hist("score", _score_bucket),
        "margin_histogram": hist("margin", _margin_bucket),
        "old_gate_vs_outcome": {
            old: _sorted_counts(a.status for a in albums if a.record["outcome"] == old)
            for old in sorted({a.record["outcome"] for a in albums})
        },
        "reference_agreement": {
            o: _sorted_counts(a.agreement for a in by_outcome[o]) for o in OUTCOMES
        },
        "holds_with_musicbrainz_values": sum(
            1 for a in by_outcome["hold"] if _mb_values(a.record)
        ),
        "constants": constants,
        "constants_provisional": True,
    }


def evidence_markdown(summary: Mapping[str, Any], controls: Sequence[Outcome]) -> str:
    nm = summary["not_measured"]
    lines = [
        "# Evidence model summary (KAMP-839)",
        "",
        f"Albums: {summary['albums']} (controls excluded)."
        f" Measured: {summary['measured']}."
        f" Not measured: {sum(nm.values())}"
        + (" (" + ", ".join(f"{k} {v}" for k, v in nm.items()) + ")" if nm else "")
        + f". Exempt: {summary['exempt']}. Errors: {summary['errors']}.",
        "",
        "Thresholds are provisional: a cache that predates KAMP-76 measures"
        " few albums offline, so nothing here calibrates them"
        f" ({json.dumps(summary['constants'], sort_keys=True)}).",
        "",
        "| outcome | albums |",
        "|---|---|",
    ]
    lines += [f"| {o} | {n} |" for o, n in summary["outcomes"].items()]
    lines += [""]
    lines += ["| reason | albums |", "|---|---|"]
    lines += [f"| {r} | {n} |" for r, n in summary["reasons"].items()]
    lines += [
        "",
        "| old pipeline outcome | evidence status | albums |",
        "|---|---|---|",
    ]
    for old, row in summary["old_gate_vs_outcome"].items():
        lines += [f"| {old} | {new} | {n} |" for new, n in row.items()]
    lines += ["", "| outcome | reference agreement | albums |", "|---|---|---|"]
    for o, row in summary["reference_agreement"].items():
        lines += [f"| {o} | {k} | {n} |" for k, n in row.items()]
    lines += ["", "| control | result | detail |", "|---|---|---|"]
    lines += [f"| {c.name} | {c.result} | {c.detail} |" for c in controls]
    return "\n".join(lines) + "\n"


def albums_csv(albums: Sequence[EvidenceAlbum]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    columns = (
        "best_mbid",
        "score",
        "margin",
        "candidates",
        "release_track_count",
        "files",
        "missing_tracks",
        "extra_files",
        "durations_agree",
        "confidence",
    )
    writer.writerow(
        ["album_key", "status", "reasons", "tier", *columns, "old_outcome"]
        + ["reference_mbid", "agreement"]
    )
    for a in sorted(albums, key=lambda a: a.key):
        m = a.match
        writer.writerow(
            [a.key, a.status, " ".join(_reasons(a.record)), a.tier]
            + ["" if m.get(c) is None else m.get(c) for c in columns]
            + [a.record["outcome"]]
            + [a.reference.release_id if a.reference else "", a.agreement]
        )
    return out.getvalue()


# ---------------------------------------------------------------- the run


def _records(child: ChildResult) -> dict[str, dict[str, Any]]:
    return {o["item"]: o for o in child.outcomes}


def _check_child(checks: _Checks, label: str, child: ChildResult, n: int) -> None:
    checks.check(child.marker_ok, f"{label}: child ran under the harness guard")
    checks.check(not child.refused, f"{label}: child passed its network self-test")
    checks.check(
        child.probe_connections == 0, f"{label}: no connection reached the probe"
    )
    checks.check(
        child.exit_code == 0,
        f"{label}: child exited 0 (got {child.exit_code})"
        + (f"\n{child.log[-1500:]}" if child.exit_code else ""),
    )
    checks.check(
        len(child.outcomes) == n,
        f"{label}: a record for every album ({len(child.outcomes)}/{n})",
    )


def run_controls(
    opts: RunOptions, scratch: Path, control_cache: Path, checks: _Checks
) -> tuple[list[Outcome], dict[str, dict[str, Any]]]:
    layout = ScratchLayout(scratch / "controls").create()
    controls = build_evidence_controls(scratch / "control-src")
    # Every file, E10's 0-byte one included.
    for path in sorted((scratch / "control-src").rglob("*")):
        if path.is_file():
            dest = layout.watch / path.relative_to(scratch / "control-src")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(path.read_bytes())
    keys = sorted(c.key for c in controls)
    with ExitStack() as stack:
        upstream = opts.control_upstream
        if not upstream:
            upstream = stack.enter_context(StandInMusicBrainz(stand_in_catalogue())).url
        cache = stack.enter_context(
            MusicBrainzCache(
                control_cache,
                offline=opts.controls_offline,
                upstream=upstream,
                user_agent=CONTROL_USER_AGENT,
                min_interval=0.0,
                withhold=withheld,
                # KAMP-862: E19's and E21's lookups, the same online and
                # offline (the cache answers them itself).
                force=forced_status,
            )
        )
        server = stack.enter_context(CacheServer(cache))
        child = run_child(
            layout,
            opts.code_dir,
            cache_port=server.port,
            items=keys,
            abort=None,
            timeout=opts.child_timeout,
            script=EVIDENCE_CHILD,
            extra={
                "provenance": control_provenance(),
                "direct": direct_call_config(scratch / "control-src"),
            },
        )
    _check_child(checks, "controls", child, len(keys))
    records = _records(child)
    outcomes = check_evidence_controls(records)
    direct_path = Path(child.out_dir) / "direct.json"
    direct = json.loads(direct_path.read_text("utf-8")) if direct_path.exists() else {}
    outcomes += check_direct_calls(direct)
    for o in outcomes:
        print(f"  {o.result}  control {o.name}: {o.detail}", flush=True)
    try:
        require_controls(outcomes)
    except HarnessCannotFail as exc:
        checks.check(False, str(exc))
    return outcomes, records


def run_evidence_cli(opts: RunOptions) -> int:
    """Name the scratch dir (never created before the guard) and run."""
    default = Path(tempfile.gettempdir()) / time.strftime(
        f"kamp-tagevidence-%Y%m%d-%H%M%S-{os.getpid()}"
    )
    scratch = (opts.scratch or default).resolve()
    print(f"tag evidence: source {opts.source}, scratch {scratch}", flush=True)
    try:
        return run_evidence(opts, scratch)
    finally:
        # Never deleted: a scratch dir is evidence (scripts/CLAUDE.md).
        print(f"scratch kept at {scratch}", flush=True)


def run_evidence(opts: RunOptions, scratch: Path) -> int:
    """The ``--states original,evidence`` run; *scratch* is resolved."""
    started = time.monotonic()
    production = _production(opts)
    control_cache = opts.control_cache or scratch / "control-cache"
    problems = check_run_paths(
        {"scratch": scratch, "cache": opts.cache, "control cache": control_cache},
        production,
        opts.source,
    )
    if problems:
        for p in problems:
            print(f"REFUSED: {p}", flush=True)
        return EXIT_REFUSED
    if scratch.exists() and any(scratch.iterdir()):
        print(f"REFUSED: scratch {scratch} is not empty; give a new one", flush=True)
        return EXIT_REFUSED
    if not (opts.code_dir / EVIDENCE_MODULE).exists():
        print(
            f"module missing: {opts.code_dir} has no {EVIDENCE_MODULE} (a tree"
            " from before KAMP-839); not a pass and not a failure",
            flush=True,
        )
        return 2
    items = find_albums(opts.source, opts.albums, opts.limit)
    if items and not opts.offline and not opts.user_agent.strip():
        print(
            "usage: an online run needs --user-agent '<app>/<version> ( <contact> )';"
            " it is the identity MusicBrainz sees. Or pass --offline.",
            flush=True,
        )
        return 2
    scratch.mkdir(parents=True, exist_ok=True)
    checks = _Checks()
    prod_files = [production.state_dir / p.name for p in PRODUCTION_FILES]
    snapshot = StateSnapshot.take(prod_files)

    controls, _ = run_controls(opts, scratch, control_cache, checks)

    # ---- the fixture: an untouched copy (for the reference) and a working one
    albums: list[EvidenceAlbum] = []
    manifest_before: dict[str, Any] = {}
    cache_info: dict[str, Any] = {}
    if items:
        layout = ScratchLayout(scratch / "run").create()
        original_root = scratch / "original"
        for item in items:
            manifest_before.update(copy_album(item, original_root, layout.watch))
        print(f"  copied {len(items)} album folder(s), {len(manifest_before)} files")
        keys = [it.key for it in items]
        with (
            MusicBrainzCache(
                opts.cache,
                offline=opts.offline,
                upstream=opts.upstream,
                user_agent=opts.user_agent,
                min_interval=opts.min_interval,
            ) as cache,
            CacheServer(cache) as server,
        ):
            references: dict[str, AlbumReference] = {}
            source = MusicBrainzSource()
            with musicbrainzngs_at(server.port):
                for key in keys:
                    tracks = [
                        read_tags(p, p.relative_to(original_root / key).as_posix())
                        for p in audio_files(original_root / key)
                    ]
                    references[key] = reference_for(tracks, source)
            child = run_child(
                layout,
                opts.code_dir,
                cache_port=server.port,
                items=sorted(keys),
                abort=None,
                timeout=opts.child_timeout,
                script=EVIDENCE_CHILD,
            )
            cache_info = {
                "hits": cache.stats.hits,
                "misses": cache.stats.misses,
                "offline_misses": len(cache.stats.offline_misses),
                "upstream_calls": cache.stats.upstream_calls,
                "upstream_failures": cache.stats.upstream_failures,
                "identity": cache.identity(),
            }
        _check_child(checks, "fixture", child, len(keys))
        records = _records(child)
        albums = [
            EvidenceAlbum(k, records[k], references.get(k))
            for k in keys
            if k in records
        ]
        changes_found = manifest_changes(manifest_before, hash_tree(opts.source, items))
        checks.check(
            not changes_found, f"read-only source unchanged {changes_found[:5]}"
        )

    summary = evidence_summary(albums)
    checks.check(
        summary["holds_with_musicbrainz_values"] == 0,
        "no hold carries MusicBrainz values",
    )
    changed = StateSnapshot.take(prod_files).changed(snapshot)
    identity_changed = [p for p in changed if p.name in _IDENTITY_FILES]
    checks.check(
        not identity_changed, f"production identity files unchanged {identity_changed}"
    )

    out = scratch / "report"
    out.mkdir(parents=True, exist_ok=True)
    summary["controls"] = [
        {"name": c.name, "result": c.result, "detail": c.detail} for c in controls
    ]
    (out / "evidence.json").write_text(
        json.dumps(summary, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out / "evidence.md").write_text(
        evidence_markdown(summary, controls), encoding="utf-8"
    )
    (out / "evidence_albums.csv").write_text(albums_csv(albums), encoding="utf-8")
    run_info = {
        "tree_sha": _tree_sha(opts.code_dir),
        "offline": opts.offline,
        "fixture_counts": fixture_counts(items),
        "source_files_hashed": len(manifest_before),
        "cache": cache_info,
        "production_db_files_changed": [str(p) for p in changed],
        "seconds": round(time.monotonic() - started, 1),
        "checks_failed": checks.failures,
    }
    (out / "run.json").write_text(
        json.dumps(run_info, indent=1, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    print(
        f"  report: {out} ({summary['albums']} albums, {summary['measured']} measured,"
        f" not measured {summary['not_measured']})",
        flush=True,
    )
    print(
        f"tag evidence: {'FAILED ' + str(len(checks.failures)) if checks.failures else 'ok'}"
    )
    return 1 if checks.failures else 0
