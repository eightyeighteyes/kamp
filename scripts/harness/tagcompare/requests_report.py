"""MusicBrainz requests per album, from the cache server's log (KAMP-856).

The child stamps a per-item User-Agent before each pipeline run
(``child.item_user_agent``), and :class:`~.mbcache.CacheServer` logs every
request with the client's User-Agent, so each request can be put on the
album that made it. The reference stage has its own User-Agent and is left
out: these are the product's requests only. The User-Agent never leaves
the loopback cache (``MusicBrainzCache._fetch`` sends its own upstream).

Per album: requests by kind, *attempts* (every HTTP request) against
*calls* (attempts minus retries of a key that just failed), offline misses,
duplicates, the tier and whether a miss truncated it. Offline, a miss is a
400 that ``_mb_call`` used to retry three times, so miss attempts are
reported apart and never counted as a saving (the review of KAMP-856).

:func:`vote_profile` re-runs tier 1's vote count on the cached recording
search bodies, which a cache filled before KAMP-76 holds in full. That
gives every album's complete tier-1 cost (searches plus
``min(5, releases voted)`` lookups) without the lookups the cache misses,
and how many searches an early stop (candidate D) would save.

:func:`compare_with_baseline` is the before/after rule. It depends on the
tier, because cut A changes tier 2's lookups by design:

- every album: no more attempts and no more calls than the baseline, and
  the same recording searches;
- tier-1 lookups (before any release search): the same sequence;
- tier-2 lookups: the same first lookup, and no more of them;
- (KAMP-862) an album the baseline never looked up that now makes only
  release lookups (tier mbid): each key once, at most five.

KAMP-894 asks for the album before its tracks, so against a tree that
doesn't:

- an album that search settled (tier album) makes no recording search: at
  most two searches and five lookups, each once;
- any other album is the baseline's requests plus that search and its
  shortlist. The recording searches are the same, and every release the
  baseline looked up is looked up once, by the shortlist or in its old
  place.

Except (KAMP-861): each tier-2 lookup answered 404 allows one more lookup,
attempt and call, because tier 2 now skips a search result whose lookup
404s instead of quarantining the album.

KAMP-866 added ``artist-credits`` to every release lookup, which changes
each lookup's key but not which releases are looked up. The CLI's
``--ignore-lookup-query inc`` compares lookup keys without ``inc``, and
then :func:`includes_problems` checks that every lookup carries the
include, so ignoring ``inc`` cannot hide one that was dropped.

Nothing here is in ``summary.*``: request counts differ between trees by
design, so they would break the byte-identical report comparison. They go
to ``report/requests/`` instead, compared by the rule above.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit

from .mbcache import CacheRequest, cache_key

#: The child's per-item identity: ``kamp-tagcompare-item/<NNN>``, NNN the
#: item's index in the child's item list. Loopback only.
ITEM_APP = "kamp-tagcompare-item"
_ITEM_UA = re.compile(re.escape(ITEM_APP) + r"/(\d+)\b")

KINDS = (
    "album_first_search",
    "recording_search",
    "release_search",
    "release_lookup",
    "recording_lookup",
    "other",
)

#: Statuses that are answers: a request that got one is never retried.
_ANSWERS = (200, 404)

#: What an offline cache miss answers (``MusicBrainzCache.get``).
MISS_STATUS = 400

#: Tier 1 hydrates at most this many candidates (``tagger._MAX_MB_CANDIDATES``).
MAX_CANDIDATES = 5

#: The ``limit`` only the album-first search asks for
#: (``tagger._ALBUM_FIRST_LIMIT``), which tells it from tier 2's.
ALBUM_FIRST_LIMIT = 100

#: Album-first searches one album may make: the name, and the name without
#: its edition suffix when the first finds nothing.
MAX_ALBUM_FIRST_SEARCHES = 2

#: MusicBrainz allows one request per second per client.
SECONDS_PER_REQUEST = 1.0

OUT_DIR = "requests"


def classify(path: str) -> str:
    """The kind of a ``/ws/2`` request: search or lookup, recording or release."""
    parts = urlsplit(path)
    query = dict(parse_qsl(parts.query))
    if query.get("fmt"):
        return "other"  # beets' JSON requests (KAMP-854), not Kamp's
    segments = parts.path.removeprefix("/ws/2/").split("/")
    entity = segments[0]
    ident = segments[1] if len(segments) > 1 else ""
    if entity not in ("recording", "release"):
        return "other"
    if entity == "release" and not ident:
        if query.get("limit") == str(ALBUM_FIRST_LIMIT):
            return "album_first_search"
    return f"{entity}_{'lookup' if ident else 'search'}"


def item_index(user_agent: str) -> int | None:
    """The item index a child request's User-Agent carries, or None."""
    match = _ITEM_UA.search(user_agent)
    return int(match.group(1)) if match else None


@dataclass(frozen=True)
class Request:
    kind: str
    key: str
    status: int

    @property
    def answered(self) -> bool:
        return self.status in _ANSWERS


@dataclass
class AlbumRequests:
    album: str
    requests: list[Request] = field(default_factory=list)

    @property
    def attempts(self) -> int:
        return len(self.requests)

    @property
    def calls(self) -> list[Request]:
        """Attempts minus retries: a request for the key that just failed."""
        out: list[Request] = []
        for r in self.requests:
            if out and out[-1].key == r.key and not out[-1].answered:
                out[-1] = r  # a retry replaces the failed attempt
                continue
            out.append(r)
        return out

    @property
    def miss_attempts(self) -> int:
        return sum(1 for r in self.requests if r.status == MISS_STATUS)

    @property
    def truncated(self) -> bool:
        """An offline miss stopped the album: its counts are not complete."""
        return self.miss_attempts > 0

    @property
    def tier(self) -> int:
        """2 if the album search ran, 1 if only tier 1 did, 0 if no request,
        :data:`TIER_MBID` (KAMP-862) if every request was a release lookup:
        the all-tagged album ranked by its claimed MBIDs, and
        :data:`TIER_ALBUM` (KAMP-894) if the album-first search settled it."""
        kinds = {r.kind for r in self.requests}
        if "release_search" in kinds:
            return 2
        if "album_first_search" in kinds and "recording_search" not in kinds:
            return TIER_ALBUM
        if self.requests and all(r.kind == "release_lookup" for r in self.requests):
            return TIER_MBID
        return 1 if self.requests else 0

    @property
    def duplicates(self) -> int:
        """Calls for a key this album already had an answer for."""
        seen: set[str] = set()
        count = 0
        for r in self.calls:
            if r.key in seen:
                count += 1
            if r.answered:
                seen.add(r.key)
        return count

    def by_kind(self, *, calls: bool = False) -> dict[str, int]:
        counts = Counter(r.kind for r in (self.calls if calls else self.requests))
        return {k: counts.get(k, 0) for k in KINDS}

    def lookups(self, tier: int) -> list[str]:
        """Release-lookup keys (retries collapsed), by the search they
        follow: tier 2's (2), the album-first search's, which is its
        shortlist (0), else tier 1's (1)."""
        out: dict[int, list[str]] = {0: [], 1: [], 2: []}
        follows = {"album_first_search": 0, "recording_search": 1, "release_search": 2}
        current = 1
        for r in self.calls:
            if r.kind == "release_lookup":
                out[current].append(r.key)
            else:
                current = follows.get(r.kind, current)
        return out[tier]

    def recording_searches(self) -> list[str]:
        return [r.key for r in self.calls if r.kind == "recording_search"]

    @property
    def tier_two_404s(self) -> int:
        """Tier-2 lookups answered 404. Since KAMP-861 tier 2 skips such a
        search result and looks up the next one, so each costs exactly one
        extra lookup over a tree that stopped (and quarantined) at it."""
        searched = False
        count = 0
        for r in self.calls:
            if r.kind == "release_search":
                searched = True
            elif searched and r.kind == "release_lookup" and r.status == 404:
                count += 1
        return count

    def to_json(self) -> dict[str, Any]:
        return {
            "album": self.album,
            "requests": [[r.kind, r.key, r.status] for r in self.requests],
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "AlbumRequests":
        return cls(
            str(data["album"]),
            [Request(str(k), str(key), int(s)) for k, key, s in data["requests"]],
        )


#: KAMP-862: an album looked up by its files' release MBIDs (no search).
TIER_MBID = 3

#: KAMP-894: an album its first search settled (no recording search).
TIER_ALBUM = 4


def per_album(
    requests: Iterable[CacheRequest], items: Sequence[str]
) -> dict[str, AlbumRequests]:
    """Every item's requests, in order; a request with no item UA is left
    out (the reference stage, the self-test)."""
    albums = {name: AlbumRequests(name) for name in items}
    for req in requests:
        index = item_index(req.user_agent)
        if index is None or not 0 <= index < len(items):
            continue
        albums[items[index]].requests.append(
            Request(classify(req.path), cache_key(req.path), req.status)
        )
    return albums


# ------------------------------------------------------------ vote replay


@dataclass(frozen=True)
class VoteProfile:
    """Tier 1's vote count replayed on an album's cached search bodies."""

    searches: int
    releases_voted: int
    #: Lookups main makes: every top candidate is hydrated, whatever it holds.
    lookups: int
    #: Searches an early stop would skip (candidate D), 0 if it never fires.
    early_stop_saves: int
    #: False when a search body was not in the cache (the replay is partial).
    complete: bool

    @property
    def tier_one_calls(self) -> int:
        return self.searches + self.lookups


def early_stop_safe(counts: Sequence[int], left: int) -> bool:
    """Is the top-5 candidate set fixed with *left* titled tracks to go?

    Only when 5th place's votes are strictly above 6th place's plus every
    vote still to come (no seen release can climb in) AND strictly above
    the votes still to come (no unseen release can reach it). Ties at the
    boundary are broken by date, which a later search can still lower, so
    ">=" is not safe (KAMP-856 review, F10).
    """
    ordered = sorted(counts, reverse=True)
    fifth = ordered[MAX_CANDIDATES - 1] if len(ordered) >= MAX_CANDIDATES else 0
    sixth = ordered[MAX_CANDIDATES] if len(ordered) > MAX_CANDIDATES else 0
    return fifth > sixth + left and fifth > left


def simulate_votes(results: Sequence[Mapping[str, Any] | None]) -> VoteProfile:
    """Replay ``tagger._tier_one_candidates`` on parsed search results, in
    the order the album searched them. None is a body not in the cache."""
    votes: Counter[str] = Counter()
    saves = 0
    complete = True
    n = len(results)
    for i, result in enumerate(results, start=1):
        if result is None:
            complete = False
            continue
        recordings = result.get("recording-list", [])
        if recordings:
            for rel in recordings[0].get("release-list", []):
                if rel.get("id"):
                    votes[rel["id"]] += 1
        if not saves and early_stop_safe(list(votes.values()), n - i):
            saves = n - i
    return VoteProfile(
        searches=n,
        releases_voted=len(votes),
        lookups=min(MAX_CANDIDATES, len(votes)),
        early_stop_saves=saves,
        complete=complete,
    )


def parse_body(body: bytes | None) -> dict[str, Any] | None:
    """A cached musicbrainzngs XML body, parsed the way the client does."""
    if body is None:
        return None
    from musicbrainzngs import mbxml

    try:
        parsed: dict[str, Any] = mbxml.parse_message(io.BytesIO(body))
    except Exception:  # noqa: BLE001 - an unparseable body is "not cached"
        return None
    return parsed


def vote_profile(
    album: AlbumRequests, body_for: Callable[[str], bytes | None]
) -> VoteProfile:
    return simulate_votes(
        [parse_body(body_for(key)) for key in album.recording_searches()]
    )


# ------------------------------------------------------------ baseline rule


def _lookup_identity(key: str, ignore_query: frozenset[str]) -> str:
    """*key* without the query parameters named in *ignore_query*."""
    if not ignore_query:
        return key
    parts = urlsplit(key)
    kept = [(k, v) for k, v in parse_qsl(parts.query) if k not in ignore_query]
    return parts.path + (f"?{urlencode(kept)}" if kept else "")


def _settled_problems(album: str, n: AlbumRequests) -> list[str]:
    """The tier-album rule (KAMP-894)."""
    searches = n.by_kind(calls=True)["album_first_search"]
    lookups = len(n.lookups(0))
    if (
        searches <= MAX_ALBUM_FIRST_SEARCHES
        and lookups <= MAX_CANDIDATES
        and not n.duplicates
        and not n.truncated
    ):
        return []
    return [
        f"{album}: settled by {searches} album search(es) and {lookups} lookup(s),"
        f" {n.duplicates} duplicate(s), {n.miss_attempts} miss(es); expected each"
        f" once, at most {MAX_ALBUM_FIRST_SEARCHES} and {MAX_CANDIDATES}"
    ]


def compare_with_baseline(
    base: Mapping[str, AlbumRequests],
    new: Mapping[str, AlbumRequests],
    *,
    ignore_query: Iterable[str] = (),
) -> list[str]:
    """Problems with *new* against *base* (empty: the rule holds).

    *ignore_query* (KAMP-866): release-lookup query parameters left out
    when comparing the tier-1 sequence and tier 2's first lookup, for a
    change that only adds an include. Lookups are still counted one by
    one, so a duplicate, a missing or a different MBID is still a problem;
    :func:`includes_problems` checks the includes themselves. Recording
    searches, attempts and calls keep their exact rules.
    """
    ignored = frozenset(ignore_query)

    def lookups(a: AlbumRequests, tier: int) -> list[str]:
        return [_lookup_identity(k, ignored) for k in a.lookups(tier)]

    problems: list[str] = []
    for album in sorted(set(base) | set(new)):
        b = base.get(album, AlbumRequests(album))
        n = new.get(album, AlbumRequests(album))
        if b.tier == 0 and n.tier == TIER_MBID:
            # The tier-mbid rule (KAMP-862): an all-tagged album the
            # baseline never looked up (the is_tagged skip) is now ranked by
            # its claimed MBIDs: release lookups only, at most one per
            # candidate, each key once.
            distinct = set(n.lookups(1))
            if len(distinct) > MAX_CANDIDATES or n.duplicates:
                problems.append(
                    f"{album}: {len(n.calls)} MBID lookup call(s) for"
                    f" {len(distinct)} release(s); expected each once, at most"
                    f" {MAX_CANDIDATES}"
                )
            continue
        if n.tier == TIER_ALBUM:
            if b.tier in (0, TIER_MBID):
                problems.append(f"{album}: searched for; the baseline never did")
            problems += _settled_problems(album, n)
            continue
        note = " (baseline truncated by a miss)" if b.truncated else ""
        # KAMP-861: one more tier-2 lookup per search result that 404s.
        allowed = n.tier_two_404s
        # KAMP-894: the album-first search and its shortlist come on top, and
        # a release the shortlist looked up is not looked up again below.
        short = lookups(n, 0)
        first = n.by_kind(calls=True)["album_first_search"]
        if first > MAX_ALBUM_FIRST_SEARCHES or len(short) > MAX_CANDIDATES:
            problems.append(f"{album}: {first} album search(es), {len(short)} lookups")
        extra = first + len(short)
        if b.by_kind()["album_first_search"]:
            extra = 0  # the baseline pays for it too
        allowed += extra
        if n.attempts > b.attempts + allowed:
            problems.append(
                f"{album}: +{n.attempts - b.attempts} request(s)"
                f" ({b.attempts} -> {n.attempts}){note}"
            )
        if len(n.calls) > len(b.calls) + allowed:
            problems.append(
                f"{album}: +{len(n.calls) - len(b.calls)} call(s)"
                f" ({len(b.calls)} -> {len(n.calls)}){note}"
            )
        if n.recording_searches() != b.recording_searches():
            problems.append(f"{album}: recording searches changed{note}")
        b1 = [k for k in lookups(b, 1) if k not in short]
        if lookups(n, 1) != b1:
            problems.append(
                f"{album}: tier-1 release lookups changed"
                f" ({len(b1)} -> {len(n.lookups(1))}){note}"
            )
        b2 = [k for k in lookups(b, 2) if k not in short]
        n2 = lookups(n, 2)
        if n2[:1] != b2[:1] or len(n2) > len(b2) + n.tier_two_404s:
            problems.append(
                f"{album}: tier-2 lookups not a prefix-preserving cut"
                f" ({len(b2)} -> {len(n2)}){note}"
            )
    return problems


#: The include every product release lookup must carry since KAMP-866.
REQUIRED_INCLUDE = "artist-credits"


def includes_problems(
    albums: Mapping[str, AlbumRequests], want: str = REQUIRED_INCLUDE
) -> list[str]:
    """Product release lookups whose ``inc`` lacks *want* (KAMP-866).

    The baseline comparison may ignore ``inc``; this is what makes sure
    ignoring it hides no dropped include.
    """
    problems: list[str] = []
    for album in sorted(albums):
        for r in albums[album].calls:
            if r.kind != "release_lookup":
                continue
            inc = dict(parse_qsl(urlsplit(r.key).query)).get("inc", "")
            if want not in inc.replace("+", " ").split():
                problems.append(f"{album}: release lookup without {want}: {r.key}")
    return problems


# ------------------------------------------------------------ the report


def _histogram(values: Iterable[int]) -> dict[str, int]:
    counts = Counter(values)
    return {str(k): counts[k] for k in sorted(counts)}


def _stage_seconds(records: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Per stage: total and median seconds over the items that reached it."""
    per: dict[str, list[float]] = {}
    for rec in records.values():
        stages: list[list[Any]] = rec.get("stages", [])
        end = float(rec.get("seconds", 0.0))
        for i, (name, start) in enumerate(stages):
            stop = float(stages[i + 1][1]) if i + 1 < len(stages) else end
            per.setdefault(str(name), []).append(max(0.0, stop - float(start)))
    return {
        name: {
            "items": len(v),
            "total": round(sum(v), 2),
            "median": round(median(v), 3),
        }
        for name, v in sorted(per.items())
    }


def build_report(
    albums: Mapping[str, AlbumRequests],
    profiles: Mapping[str, VoteProfile],
    records: Mapping[str, Mapping[str, Any]],
    controls: Iterable[str] = (),
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """``(requests.csv rows, requests_summary)`` over the real albums."""
    control_set = set(controls)
    rows: list[dict[str, Any]] = []
    for album in sorted(albums):
        if album in control_set:
            continue
        a = albums[album]
        rec = records.get(album, {})
        prof = profiles.get(album)
        row: dict[str, Any] = {
            "album": album,
            "tier": a.tier,
            "truncated": int(a.truncated),
            "attempts": a.attempts,
            "calls": len(a.calls),
            "miss_attempts": a.miss_attempts,
            "distinct_keys": len({r.key for r in a.requests}),
            "duplicates": a.duplicates,
            **{f"calls_{k}": v for k, v in a.by_kind(calls=True).items()},
            "caa_refused": sum(dict(rec.get("refused", {})).values()),
            "seconds": round(float(rec.get("seconds", 0.0)), 2),
            "backoff_seconds": round(float(rec.get("backoff_seconds", 0.0)), 1),
            "replayed_tier1_calls": prof.tier_one_calls if prof else "",
            "replay_complete": int(prof.complete) if prof else "",
            "early_stop_saves": prof.early_stop_saves if prof else "",
        }
        rows.append(row)
    real = [albums[r["album"]] for r in rows]
    complete = [a for a in real if not a.truncated]
    calls_by_kind: Counter[str] = Counter()
    attempts_by_kind: Counter[str] = Counter()
    for a in real:
        calls_by_kind.update(a.by_kind(calls=True))
        attempts_by_kind.update(a.by_kind())
    tier1 = [
        profiles[r["album"]]
        for r in rows
        if r["album"] in profiles and albums[r["album"]].tier == 1
    ]
    replayed = [p for p in tier1 if p.complete and p.searches]
    searches = sum(p.searches for p in replayed)
    saves = sum(p.early_stop_saves for p in replayed)
    replay_calls = sum(p.tier_one_calls for p in replayed)
    summary: dict[str, Any] = {
        "albums": len(rows),
        "albums_with_requests": sum(1 for a in real if a.requests),
        "tiers": _histogram(a.tier for a in real),
        "truncated_by_miss": sum(1 for a in real if a.truncated),
        "attempts": sum(a.attempts for a in real),
        "calls": sum(len(a.calls) for a in real),
        "miss_attempts": sum(a.miss_attempts for a in real),
        "distinct_miss_keys": len(
            {r.key for a in real for r in a.requests if r.status == MISS_STATUS}
        ),
        "duplicates": sum(a.duplicates for a in real),
        "attempts_by_kind": {k: attempts_by_kind.get(k, 0) for k in KINDS},
        "calls_by_kind": {k: calls_by_kind.get(k, 0) for k in KINDS},
        "complete_albums": len(complete),
        "complete_calls_per_album": _histogram(len(a.calls) for a in complete),
        "complete_calls": sum(len(a.calls) for a in complete),
        "projected_musicbrainz_seconds_complete": round(
            sum(len(a.calls) for a in complete) * SECONDS_PER_REQUEST, 1
        ),
        "caa_refused": sum(r["caa_refused"] for r in rows),
        "stage_seconds": _stage_seconds(
            {k: v for k, v in records.items() if k not in control_set}
        ),
        "replay": {
            "tier1_albums": len(tier1),
            "tier1_albums_replayed": len(replayed),
            "tier1_calls": replay_calls,
            "tier1_calls_per_album": _histogram(p.tier_one_calls for p in replayed),
            "searches": searches,
            "lookups": sum(p.lookups for p in replayed),
            "early_stop_albums": sum(1 for p in replayed if p.early_stop_saves),
            "early_stop_saves": saves,
            "early_stop_share_of_tier1_calls": (
                round(saves / replay_calls, 4) if replay_calls else 0.0
            ),
        },
    }
    return rows, summary


def summary_markdown(summary: Mapping[str, Any], problems: Sequence[str] | None) -> str:
    rep = summary["replay"]
    lines = [
        "# MusicBrainz requests per album (KAMP-856)",
        "",
        f"- albums: {summary['albums']} ({summary['albums_with_requests']} made"
        f" requests; tiers {summary['tiers']})",
        f"- truncated by an offline miss (counts not complete):"
        f" {summary['truncated_by_miss']}",
        f"- attempts {summary['attempts']}, calls {summary['calls']} (miss attempts"
        f" {summary['miss_attempts']} on {summary['distinct_miss_keys']} keys;"
        " never counted as a saving)",
        f"- duplicates (a call for a key already answered): {summary['duplicates']}",
        f"- calls by kind: {summary['calls_by_kind']}",
        f"- complete albums {summary['complete_albums']}: {summary['complete_calls']}"
        f" calls, about {summary['projected_musicbrainz_seconds_complete']} s of"
        " MusicBrainz at 1 request/s",
        f"- calls per complete album: {summary['complete_calls_per_album']}",
        f"- Cover Art Archive requests refused by the guard: {summary['caa_refused']}",
        "",
        "## Tier 1 replayed on the cached search bodies",
        "",
        f"- tier-1 albums {rep['tier1_albums']}, replayed {rep['tier1_albums_replayed']}:"
        f" {rep['tier1_calls']} calls ({rep['searches']} searches +"
        f" {rep['lookups']} lookups)",
        f"- calls per album: {rep['tier1_calls_per_album']}",
        f"- an early stop (D) would fire on {rep['early_stop_albums']} album(s) and"
        f" save {rep['early_stop_saves']} searches"
        f" ({rep['early_stop_share_of_tier1_calls']:.1%} of tier-1 calls)",
        "",
        "## Stage seconds",
        "",
    ]
    for name, s in summary["stage_seconds"].items():
        lines.append(
            f"- {name}: {s['items']} items, total {s['total']} s, median {s['median']} s"
        )
    if problems is not None:
        lines += ["", "## Against the baseline", ""]
        lines += [f"- {p}" for p in problems] or ["- the rule holds for every album"]
    return "\n".join(lines) + "\n"


def write(
    out: Path,
    albums: Mapping[str, AlbumRequests],
    profiles: Mapping[str, VoteProfile],
    records: Mapping[str, Mapping[str, Any]],
    *,
    controls: Iterable[str] = (),
    problems: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Write ``requests.csv``, ``requests.json`` and ``requests_summary.*``."""
    out.mkdir(parents=True, exist_ok=True)
    rows, summary = build_report(albums, profiles, records, controls)
    buf = io.StringIO()
    if rows:
        writer = csv.DictWriter(buf, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    (out / "requests.csv").write_text(buf.getvalue(), encoding="utf-8")
    (out / "requests.json").write_text(
        json.dumps(
            {k: albums[k].to_json() for k in sorted(albums)}, indent=1, sort_keys=True
        )
        + "\n",
        encoding="utf-8",
    )
    if problems is not None:
        summary["baseline_problems"] = list(problems)
    (out / "requests_summary.json").write_text(
        json.dumps(summary, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out / "requests_summary.md").write_text(
        summary_markdown(summary, problems), encoding="utf-8"
    )
    return summary


def load(report_dir: Path) -> dict[str, AlbumRequests]:
    """A run's per-album requests, from ``<scratch>/report``."""
    data = json.loads(
        (report_dir / OUT_DIR / "requests.json").read_text(encoding="utf-8")
    )
    return {k: AlbumRequests.from_json(v) for k, v in data.items()}
