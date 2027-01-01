"""Review API (KAMP-845): list, accept, pick another release, dismiss, restore, undo.

**Undo has two reaches (KAMP-847).** The Needs Review view sends
``return_to_list``: only what the user's accept wrote is taken back, and the
album is listed again. Without it every recorded change goes, the import's own
fix included, and the review ends resolved. ``reopen`` takes back an accept
that wrote nothing, and touches no file.

Every action is one request under ``/api/v1/reviews``, keyed by the review's
integer id: never a file path or an album name (KAMP-554), so a client can
only name a review the store already holds. Routes are sync ``def``s, so
FastAPI runs them on its thread pool and the event loop never waits on the
DB, a spawn child or MusicBrainz; each thread has its own connection
(KAMP-720). Every read and write goes through ``LibraryIndex``, whose
``on_review_changed`` (wired by ``create_app``) sends ``library.changed``
after each state change.

**Nothing is applied on stale data.** An item's ``proposal_token`` covers
the members' tag state, the release and the exact writes
(``curation_proposal.proposal_token``). Accept recomputes the proposal and
refuses (409 ``proposal_changed``, with the re-diffed item and its new
token) when it is not the one the client was shown; the store then checks
the state again inside its own transaction (``plan_apply``).

**MusicBrainz from a click (KAMP-808).** A release the review does not
store is fetched with one call (``tagger.fetch_release_raw_once``: a busy
server is asked again only while the click still waits, KAMP-895) behind :class:`MusicBrainzGate`: during a cooldown the request is refused
with ``retry_after`` and nothing is sent, and a refused click never
extends the cooldown. The cooldown is this process's own: the broker keeps
no rate-limit state the API could read (its only state is the request
queue), so it is an approximation of the shared state, which an import
worker's 503s do not reach. See the build report's follow-ups.

This module imports neither ``kamp_daemon`` nor musicbrainzngs (a
fresh-interpreter test checks it): the daemon injects the fetch and the
spawn writers.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Annotated, Any, Callable, Literal

from fastapi import FastAPI, HTTPException, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import album_evidence as ae
from . import curation_proposal as cp
from . import curation_review as cr

if TYPE_CHECKING:  # pragma: no cover - types only
    from .library import LibraryIndex

logger = logging.getLogger(__name__)

#: How long a click may wait for MusicBrainz. One request at 1/s, retries of
#: a busy server and a queue behind the broker's other work. The lookup ends
#: itself a little sooner (``mb_retry.CLICK_BUDGET_S``, KAMP-895); past this
#: it is abandoned and the cooldown starts.
FETCH_DEADLINE_S = 20.0
#: Cooldown after MusicBrainz failed a click: the governor's first rung
#: (KAMP-808), unless the server's Retry-After asks for longer.
COOLDOWN_S = 60.0
#: Fetched releases kept in memory, and for how long.
CACHE_SIZE = 64
CACHE_TTL_S = 3600.0

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
#: SQLite's integer range: a larger id is a 422, never an OverflowError.
_MAX_ID = 2**63 - 1

FetchRelease = Callable[[str], "tuple[ae.ReleaseValues, str]"]

#: A review id in a path: a positive SQLite integer, else 422 (KAMP-554).
ReviewId = Annotated[int, Path(ge=1, le=_MAX_ID)]


class AcceptRequest(BaseModel):
    proposal_token: str
    release_mbid: str | None = None


class PickRequest(BaseModel):
    release_mbid: str


class UndoRequest(BaseModel):
    return_to_list: bool = False


class CoolingDown(Exception):
    """MusicBrainz is cooling down or did not answer; nothing more is sent."""

    def __init__(self, retry_after: float) -> None:
        super().__init__(f"retry after {retry_after:.0f} s")
        self.retry_after = retry_after


class MusicBrainzGate:
    """One fetch at a time, a deadline, and a cooldown after a failure.

    - **Cooldown**: after a failure or a timeout, every fetch is refused
      with the time left, without calling the fetch. A refused click
      does not move the deadline (KAMP-808: never escalate from a click).
    - **Single flight**: a second fetch while one is running is refused,
      not queued, so a double click is one request.
    - **Deadline**: the fetch runs on its own thread and is abandoned after
      *deadline* seconds. A request already sent may still finish in the
      broker, but it sends no more for this click (KAMP-895); the cooldown
      keeps the next click from adding to it.
    """

    def __init__(
        self,
        *,
        cooldown: float = COOLDOWN_S,
        deadline: float = FETCH_DEADLINE_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cooldown = cooldown
        self.deadline = deadline
        self.clock = clock
        self._until = 0.0
        self._lock = threading.Lock()
        self._busy = threading.Lock()

    def retry_after(self) -> float:
        """Seconds left in the cooldown (0: MusicBrainz may be asked)."""
        with self._lock:
            return max(0.0, self._until - self.clock())

    def start_cooldown(self, retry_after: float | None = None) -> float:
        """Start (or restart) the cooldown; the seconds it lasts.

        Public since KAMP-863: Re-check's preview checks :meth:`retry_after`
        before it spawns a lookup and calls this when the lookup could not
        reach MusicBrainz, so the Review API and Re-check share one cooldown.
        Never call it for a refused request (KAMP-808).
        """
        wait = max(self.cooldown, retry_after or 0.0)
        with self._lock:
            self._until = self.clock() + wait
        return wait

    def fetch(self, fetch: FetchRelease, mbid: str) -> "tuple[ae.ReleaseValues, str]":
        left = self.retry_after()
        if left > 0:
            raise CoolingDown(left)
        if not self._busy.acquire(blocking=False):
            raise CoolingDown(self.deadline)
        try:
            box: dict[str, Any] = {}
            done = threading.Event()

            def run() -> None:
                try:
                    box["value"] = fetch(mbid)
                except BaseException as exc:  # noqa: BLE001 - handed back
                    box["error"] = exc
                finally:
                    done.set()

            threading.Thread(target=run, name="review-mb-fetch", daemon=True).start()
            if not done.wait(self.deadline):
                logger.warning(
                    "MusicBrainz did not answer a release fetch in %.0f s;"
                    " cooling down",
                    self.deadline,
                )
                raise CoolingDown(self.start_cooldown(None))
            error = box.get("error")
            if isinstance(error, cr.ReleaseUnavailable):
                logger.warning("MusicBrainz release fetch failed: %s", error)
                raise CoolingDown(self.start_cooldown(error.retry_after))
            if error is not None:
                raise error
            value: tuple[ae.ReleaseValues, str] = box["value"]
            return value
        finally:
            self._busy.release()


@dataclass
class _Cached:
    expires: float
    values: ae.ReleaseValues
    country: str


class ReleaseCache:
    """Fetched releases by MBID: LRU, CACHE_SIZE entries, CACHE_TTL_S each."""

    def __init__(
        self,
        size: int = CACHE_SIZE,
        ttl: float = CACHE_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.size = size
        self.ttl = ttl
        self.clock = clock
        self._items: OrderedDict[str, _Cached] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, mbid: str) -> "tuple[ae.ReleaseValues, str] | None":
        with self._lock:
            hit = self._items.get(mbid)
            if hit is None:
                return None
            if hit.expires < self.clock():
                del self._items[mbid]
                return None
            self._items.move_to_end(mbid)
            return hit.values, hit.country

    def put(self, mbid: str, values: ae.ReleaseValues, country: str) -> None:
        with self._lock:
            self._items[mbid] = _Cached(self.clock() + self.ttl, values, country)
            self._items.move_to_end(mbid)
            while len(self._items) > self.size:
                self._items.popitem(last=False)


def _refusal(status: int, code: str, *, item: Any = None, **extra: Any) -> JSONResponse:
    body: dict[str, Any] = {"code": code, "message": cr.REFUSAL_TEXT.get(code, code)}
    body.update(extra)
    if item is not None:
        body["item"] = item
    headers = (
        {"Retry-After": str(int(extra["retry_after"]) + 1)}
        if "retry_after" in extra
        else None
    )
    return JSONResponse(status_code=status, content=body, headers=headers)


def _result_json(r: Any) -> dict[str, Any]:
    """One track's accept or undo result, without the re-read Track."""
    out = {
        "track_id": r.track_id,
        "status": r.status,
        "code": r.code,
        "message": r.message,
    }
    for name in ("written", "restored", "already", "conflicts", "failed"):
        if hasattr(r, name):
            out[name] = list(getattr(r, name))
    return out


def register_review_routes(
    app: FastAPI,
    *,
    index: "LibraryIndex",
    fetch_release: FetchRelease | None = None,
    write_accept: Callable[[cr.ApplyPlan], list[cr.AcceptTrackResult]] | None = None,
    write_undo: Callable[[cr.UndoPlan], list[cr.UndoTrackResult]] | None = None,
    before_write: Callable[[list[str]], None] | None = None,
    gate: MusicBrainzGate | None = None,
    cache: ReleaseCache | None = None,
) -> None:
    """Register the review routes on *app*.

    *fetch_release* is the daemon's one-request lookup (None: an unstored
    release is ``musicbrainz_unavailable``). *write_accept* and
    *write_undo* run the write phase (the daemon passes spawn children;
    None writes in this process, for tests and ``kamp server``).
    *before_write* suppresses the watcher for the paths before any write
    (KAMP-838's ``before_tags_rewrite``).
    """
    mb = gate or MusicBrainzGate()
    releases = cache or ReleaseCache()

    @app.exception_handler(cr.ReleaseNotFound)
    def _not_found(_request: Request, _exc: Exception) -> JSONResponse:
        return _refusal(404, cr.RELEASE_NOT_FOUND)

    def _store_unavailable(_request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    from .library import ReviewStoreUnavailable

    app.add_exception_handler(ReviewStoreUnavailable, _store_unavailable)

    # ------------------------------------------------------------ helpers

    def _review(review_id: int) -> cr.Review:
        review = index.get_review(review_id)
        if review is None:
            raise HTTPException(status_code=404, detail="Review not found")
        return review

    def _stored(
        review: cr.Review,
    ) -> list[tuple[cp.Candidate, ae.ReleaseValues | None]]:
        return cp.stored_candidates(review.evidence)

    def _accepted(
        review: cr.Review,
    ) -> tuple[cp.Candidate, ae.ReleaseValues] | None:
        """The release the last accept wrote (KAMP-847). It may be one the
        user picked and the review never held, and a retry must write it."""
        entry = cp.read_candidate_entry(
            review.accept.release if review.accept else None
        )
        if entry is None or entry[1] is None:
            return None
        return entry[0], entry[1]

    def _default(review: cr.Review) -> tuple[cp.Candidate, ae.ReleaseValues] | None:
        """The release a review proposes until the user picks another."""
        accepted = _accepted(review)
        if accepted is not None:
            return accepted
        stored = [(c, v) for c, v in _stored(review) if v is not None]
        for c, v in stored:
            if review.candidate_mbid and c.mbid == review.candidate_mbid:
                return c, v
        return stored[0] if stored else None

    def _default_release(review: cr.Review) -> ae.ReleaseValues | None:
        found = _default(review)
        return found[1] if found else None

    def _release_for(
        review: cr.Review, mbid: str
    ) -> tuple[ae.ReleaseValues, cp.Candidate]:
        """*mbid*'s values: stored, cached, or one MusicBrainz request.

        Raises CoolingDown or ReleaseNotFound.
        """
        for c, v in _stored(review):
            if c.mbid == mbid and v is not None:
                return v, c
        accepted = _accepted(review)
        if accepted is not None and accepted[0].mbid == mbid:
            return accepted[1], accepted[0]
        hit = releases.get(mbid)
        if hit is None:
            if fetch_release is None:
                raise CoolingDown(0.0)
            values, country = mb.fetch(fetch_release, mbid)
            releases.put(mbid, values, country)
            # A merged MBID comes back as its target; keep both keys.
            releases.put(values.mbid, values, country)
            hit = (values, country)
        values, country = hit
        return values, cp.candidate_summary(values, country=country)

    def _members(review_id: int) -> list[cp.MemberTrack]:
        members: list[cp.MemberTrack] = index.review_member_tracks(review_id)
        return members

    def _summary(review: cr.Review, proposal: cp.Proposal) -> dict[str, Any]:
        """What a list row shows. *proposal* is the one being shown: the
        default release's in the list, the picked one's in an item."""
        return {
            "id": review.id,
            "album_artist": review.album_artist_label,
            "album": review.album_label,
            "outcome": review.outcome,
            # Most severe first, so the first one shown is the one the row
            # is grouped under.
            "reasons": [
                {"code": r, "text": cp.reason_text(r)}
                for r in sorted(review.reasons, key=cr.severity)
            ],
            "primary_reason": cr.primary_reason(review.reasons),
            "confidence": cp.confidence(review.evidence),
            "track_count": review.track_count,
            "differing_fields": cp.differing_fields(proposal),
            # By track, not by album name: it survives a rename and the
            # blank names a review is often about.
            "art_track_id": review.track_ids[0] if review.track_ids else None,
            "status": review.status,
            "resolution": review.resolution,
            "dropped_reason": (
                index.dropped_reason(review.id) if review.status == cr.STALE else None
            ),
        }

    def _item(
        review: cr.Review,
        *,
        release: ae.ReleaseValues | None = None,
        picked: cp.Candidate | None = None,
        use_default: bool = True,
        musicbrainz: dict[str, Any] | None = None,
        check: cr.ProposalCheck | None = None,
    ) -> dict[str, Any]:
        """Everything the item view shows, and the token an accept needs."""
        if release is None and use_default:
            found = _default(review)
            if found is not None:
                picked, release = found
        members = _members(review.id)
        proposal = cp.propose(review.id, release, members)
        item = _summary(review, proposal)
        cooldown = mb.retry_after()
        if musicbrainz is None and cooldown > 0:
            # A stored release is shown and can be accepted all the same.
            musicbrainz = {"available": False, "retry_after": cooldown}
        if musicbrainz is not None:
            # KAMP-808: MusicBrainz-sourced reasons can't be re-checked now.
            item["reasons"] = [
                r for r in item["reasons"] if r["code"] in cr.LOCAL_REASONS
            ]
        candidates = [
            {
                # A version 1 row holds only its runner-up's score; once the
                # release was fetched its names are known.
                **(
                    replace(picked, score=c.score, evidence=c.evidence)
                    if picked is not None and picked.mbid == c.mbid
                    else c
                ).to_json(),
                "stored": v is not None,
            }
            for c, v in _stored(review)
        ]
        if picked is not None and picked.mbid not in {c["mbid"] for c in candidates}:
            accepted = _accepted(review)
            candidates.append(
                {
                    **picked.to_json(),
                    "stored": accepted is not None and accepted[0].mbid == picked.mbid,
                }
            )
        inner = review.evidence.get("evidence") or {}
        item.update(
            {
                "tracks": [
                    {"id": m.track_id, **{k: m.values.get(k) for k in m.values}}
                    for m in members
                ],
                "candidates": candidates,
                "selected_mbid": proposal.release_mbid,
                "proposal": cp.proposal_json(proposal),
                "proposal_token": proposal.token,
                "changes": [
                    {
                        "track_id": c.track_id,
                        "field": c.field,
                        "previous": c.previous,
                        "new": c.new,
                        "undoable": c.undone_at is None,
                    }
                    for c in review.changes
                ],
                "not_undoable": list(
                    inner.get("not_undoable") or [] if isinstance(inner, dict) else []
                ),
                "last_apply": review.last_apply,
                "last_undo": review.last_undo,
                "musicbrainz": musicbrainz or {"available": True, "retry_after": 0.0},
            }
        )
        if check is not None:
            item["check"] = {
                "ok": check.ok,
                "code": check.code,
                "message": check.message,
            }
        return item

    def _unavailable(review: cr.Review, retry_after: float) -> JSONResponse:
        """503: the item with local-only reasons and no MusicBrainz change."""
        item = _item(
            review,
            use_default=False,
            musicbrainz={"available": False, "retry_after": retry_after},
        )
        return _refusal(
            503, cr.MUSICBRAINZ_UNAVAILABLE, item=item, retry_after=retry_after
        )

    def _changed(review_id: int, release: ae.ReleaseValues | None) -> JSONResponse:
        """409 for a proposal that moved: re-diff, or drop the review."""
        status, dropped = index.reopen_review(review_id)
        review = _review(review_id)
        if dropped is not None:
            return _refusal(
                409,
                cr.REVIEW_DROPPED if status == cr.STALE else dropped,
                reason=dropped,
                item=_item(review),
            )
        return _refusal(
            409,
            cr.PROPOSAL_CHANGED,
            item=_item(review, release=release, use_default=release is None),
        )

    def _validated_mbid(raw: str) -> str:
        mbid = raw.strip().lower()
        if not _UUID.match(mbid):
            raise HTTPException(status_code=422, detail="Not a MusicBrainz release ID")
        return mbid

    # ------------------------------------------------------------ reads

    @app.get("/api/v1/reviews")
    def list_reviews(
        status: Literal["open", "dismissed", "stale"] = "open",
    ) -> dict[str, Any]:
        """Grouped by primary reason, most severe first; least confident first."""
        reviews = index.review_summaries(status)
        members = index.member_tracks_for({r.id: r.track_ids for r in reviews})
        items = [
            _summary(r, cp.propose(r.id, _default_release(r), members[r.id]))
            for r in reviews
        ]
        for item in items:
            item["reasons"] = [r["code"] for r in item["reasons"]]
        groups = cp.group_items(items)
        for group in groups:
            for item in group["items"]:
                item["reasons"] = [
                    {"code": r, "text": cp.reason_text(r)} for r in item["reasons"]
                ]
        return {"status": status, "groups": groups, "total": len(items)}

    @app.get("/api/v1/reviews/count")
    def count_reviews() -> dict[str, int]:
        """The tab badge: open reviews only."""
        return {"open": index.review_counts()[cr.OPEN]}

    @app.get("/api/v1/reviews/{review_id}")
    def get_review(review_id: ReviewId) -> dict[str, Any]:
        """One item, revalidated: a moved album reads stale here."""
        review = _review(review_id)
        check = None
        if review.status == cr.OPEN:
            check = index.revalidate_review(review_id)
            review = _review(review_id)
        return _item(review, check=check)

    # ------------------------------------------------------------ actions

    @app.post("/api/v1/reviews/{review_id}/pick")
    def pick_release(req: PickRequest, review_id: ReviewId) -> Any:
        """Re-diff against another release; writes nothing."""
        mbid = _validated_mbid(req.release_mbid)
        review = _review(review_id)
        try:
            values, summary = _release_for(review, mbid)
        except CoolingDown as exc:
            return _unavailable(review, exc.retry_after)
        return _item(review, release=values, picked=summary)

    @app.post("/api/v1/reviews/{review_id}/accept")
    def accept_review(req: AcceptRequest, review_id: ReviewId) -> Any:
        """Write the proposal the token names; per-track results."""
        review = _review(review_id)
        if review.status not in (cr.OPEN, cr.STALE):
            return _refusal(409, cr.REVIEW_NOT_OPEN, item=_item(review))
        release: ae.ReleaseValues | None = None
        summary: cp.Candidate | None = None
        if req.release_mbid:
            mbid = _validated_mbid(req.release_mbid)
            try:
                release, summary = _release_for(review, mbid)
            except CoolingDown as exc:
                return _unavailable(review, exc.retry_after)
        else:
            found = _default(review)
            if found is not None:
                summary, release = found
        if review.status == cr.STALE:
            status, dropped = index.reopen_review(review_id)
            if dropped is not None:
                return _refusal(
                    409,
                    cr.REVIEW_DROPPED,
                    reason=dropped,
                    item=_item(_review(review_id)),
                )
            review = _review(review_id)
        proposal = cp.propose(review_id, release, _members(review_id))
        if proposal.token != req.proposal_token:
            return _refusal(
                409,
                cr.PROPOSAL_CHANGED,
                item=_item(review, release=release, use_default=release is None),
            )
        if release is None and review.outcome == "hold":
            return _refusal(409, cr.NO_PROPOSAL, item=_item(review))
        if proposal.empty:
            # A flagged album whose fix already landed: nothing to write.
            check = index.resolve_review(review_id)
            if not check.ok:
                return _changed(review_id, release)
            return {
                "status": cr.RESOLVED,
                "results": [],
                "failed": 0,
                "total": 0,
                "message": "",
                "item": _item(_review(review_id)),
            }
        out = index.accept_review(
            review_id,
            release_mbid=proposal.release_mbid,
            hashes=proposal.hashes,
            writes=proposal.writes,
            release=(
                cp.candidate_entry(summary, release)
                if summary is not None and release is not None
                else None
            ),
            write=write_accept,
            before_write=before_write,
        )
        if isinstance(out, cr.ProposalCheck):
            if out.code in (
                cr.TAGS_CHANGED,
                cr.REVIEW_STALE,
                cr.PROPOSAL_CHANGED,
                cr.TRACKS_MISSING,
            ):
                return _changed(review_id, release)
            return _refusal(409, out.code or cr.REVIEW_NOT_OPEN)
        results, status = out
        failed = sum(r.status == cr.ACCEPT_FAILED for r in results)
        return {
            "status": status,
            "results": [_result_json(r) for r in results],
            "failed": failed,
            "total": len(results),
            "message": (f"{failed} of {len(results)} tracks failed" if failed else ""),
            "item": _item(_review(review_id)),
        }

    @app.post("/api/v1/reviews/{review_id}/dismiss")
    def dismiss_review(review_id: ReviewId) -> dict[str, Any]:
        try:
            index.dismiss_review(review_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="Review not found")
        return {"status": _review(review_id).status}

    @app.post("/api/v1/reviews/{review_id}/restore")
    def restore_review(review_id: ReviewId) -> dict[str, Any]:
        try:
            status = index.restore_review(review_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="Review not found")
        return {"status": status}

    @app.post("/api/v1/reviews/{review_id}/undo")
    def undo_review(review_id: ReviewId, req: UndoRequest | None = None) -> Any:
        """Restore the recorded previous values; per-track results."""
        _review(review_id)
        out = index.undo_review(
            review_id,
            accept_only=req is not None and req.return_to_list,
            write=write_undo,
            before_write=before_write,
        )
        if isinstance(out, cr.ProposalCheck):
            return _refusal(409, out.code or cr.NOTHING_TO_UNDO)
        review = _review(review_id)
        return {
            "status": review.status,
            "results": [_result_json(r) for r in out],
            "item": _item(review),
        }

    @app.post("/api/v1/reviews/{review_id}/reopen")
    def reopen_review(review_id: ReviewId) -> Any:
        """Take back an accept that wrote nothing; no file is touched."""
        _review(review_id)
        check = index.reopen_accepted(review_id)
        if not check.ok:
            if check.code in (cr.TRACKS_MISSING, cr.REVIEW_STALE):
                return _refusal(409, cr.REVIEW_DROPPED, reason=check.code)
            return _refusal(409, check.code or cr.REVIEW_NOT_OPEN)
        review = _review(review_id)
        return {"status": review.status, "item": _item(review)}
