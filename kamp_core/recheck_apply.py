"""Apply one previewed Re-check and record it (KAMP-863).

The one apply sequence, shared by the daemon's route and ``kamp recheck``
with no daemon running, so the two cannot drift:

1. **Claim** every active review of the album (the Review API's write
   claim, KAMP-863 review F9): an accept or undo can't write the same files
   meanwhile, and this apply is refused while one runs.
2. **Pending tag sources**, exactly the plan's (``heuristic`` for a local
   repair, ``mb`` for a MusicBrainz value), before any write (KAMP-840).
3. **Write** in the apply child (*run_apply*), which re-plans from the
   preview's cached lookup and asks MusicBrainz nothing.
4. **Drop the pending rows the write did not land**, on every path: an
   error, a stale or skipped unit, a file that failed.
5. **Upsert the child's re-reads** before the review is saved, so the
   review's hashes are the written state and the rescan that follows finds
   nothing left to change (the KAMP-873 shape: a review saved after a
   scan could read stale values).
6. **Review** a flagged or held album, even with nothing written (review
   F1): previous values are the child's pre-write reads (the scanner's DB
   form), new values its re-reads, over ``UNDOABLE_FIELDS`` only. What
   became of it goes in the result's ``review`` (KAMP-884).
7. **Release** the claims.

Never imports ``kamp_daemon`` or musicbrainzngs: the caller injects the
child.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping

from . import curation_review as cr
from .recheck import RecheckUnit
from .recheck_lookup_types import RecheckLookup
from .tag_provenance import recheck_plan_sources, recheck_written_sources

if TYPE_CHECKING:  # pragma: no cover - types only
    from .library import LibraryIndex

logger = logging.getLogger(__name__)

#: The result's ``review`` when the outcome asked for one: the album is in
#: Needs Review, its dismissed review was left alone, or the save failed.
REVIEW_OPEN = "open"
REVIEW_DISMISSED = "dismissed"
REVIEW_NOT_SAVED = "not_saved"

#: ``run_apply(unit, token, locked, lookup)`` -> the worker's apply output.
RunApply = Callable[[RecheckUnit, str, list[str], "RecheckLookup | None"], Any]


class RecheckBusy(Exception):
    """A Review accept or undo of this album is writing its files."""


def review_changes(
    unit: RecheckUnit,
    baselines: Mapping[str, Any],
    rereads: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """What the apply changed, per track, in the scanner's DB form.

    Only files with a track id (a file the scanner never indexed has no
    member to record against) and only ``UNDOABLE_FIELDS``.
    """
    out: list[dict[str, Any]] = []
    for rel, before in sorted(baselines.items()):
        after = rereads.get(rel)
        tid = unit.track_id_of(rel)
        if tid is None or before is None or after is None:
            continue
        for name in cr.UNDOABLE_FIELDS:
            old, new = getattr(before, name), getattr(after, name)
            if old != new:
                out.append(
                    {"track_id": tid, "field": name, "previous": old, "new": new}
                )
    return out


def stays_dismissed(
    index: "LibraryIndex", unit: RecheckUnit, plan: Mapping[str, Any]
) -> bool:
    """Whether applying *plan* would leave the album out of Needs Review
    because its owner dismissed it (KAMP-847) and nothing here changes a tag
    that would bring it back.

    The preview says so; the outcome alone would promise a review.
    """
    if not plan.get("creates_review"):
        return False
    if any(name in cr.REVIEW_HASH_FIELDS for _, name, _ in recheck_plan_sources(plan)):
        return False
    return index.stays_dismissed(t for t in unit.track_ids if t is not None)


def apply_recheck(
    index: "LibraryIndex",
    unit: RecheckUnit,
    *,
    token: str,
    plan: Mapping[str, Any],
    lookup: RecheckLookup | None,
    run_apply: RunApply,
    locked: Iterable[str] = (),
    before_write: Callable[[list[Path]], None] | None = None,
) -> dict[str, Any]:
    """Write *plan* (the preview's JSON) for *unit*; the apply's result JSON.

    Raises :class:`RecheckBusy` when a Review write holds the album, and
    whatever *run_apply* raises (with every pending row dropped).
    """
    root = Path(unit.root)
    members = [t for t in unit.track_ids if t is not None]
    claims = index.claim_reviews_for_recheck(members)
    if claims is None:
        raise RecheckBusy(unit.root)
    pending = [(rel, name, src) for rel, name, src in recheck_plan_sources(plan)]
    left = _leave(index, root, pending)
    try:
        if before_write is not None:
            try:
                before_write([root / rel for rel in unit.files])
            except Exception:
                logger.exception("before_tags_rewrite callback raised")
        out = run_apply(unit, token, list(locked), lookup)
        result: dict[str, Any] = out["result"]
        written = recheck_written_sources(result)
        _drop(
            index,
            root,
            [(rel, name) for rel, name in left if (rel, name) not in written],
        )
        left = []
        if result.get("status") != "applied":
            return result
        rereads = [t for t in out["rereads"].values() if t is not None]
        if rereads:
            index.upsert_many(rereads)
        _forget_deferred(index, unit, root, written)
        review = out.get("review")
        if review is not None:
            result["review"] = _save_review(index, unit, review, out)
        return result
    finally:
        if left:
            _drop(index, root, left)
        try:
            index.release_recheck_claims(claims)
        except Exception:
            logger.warning("Releasing Re-check's review claims failed", exc_info=True)


def _forget_deferred(
    index: "LibraryIndex",
    unit: RecheckUnit,
    root: Path,
    written: Iterable[tuple[str, str]],
) -> None:
    """Drop what the apply wrote from any tag op still pending (KAMP-848).

    Re-check skips a unit with a pending op when it plans, but an edit can be
    deferred between the preview and the apply, and its drain would then put
    the older value back.
    """
    by_file: dict[str, set[str]] = {}
    for rel, name in written:
        by_file.setdefault(rel, set()).add(name)
    for rel, names in by_file.items():
        tid = unit.track_id_of(rel)
        if tid is not None:
            index.forget_deferred_fields(tid, names, root / rel)


def _save_review(
    index: "LibraryIndex", unit: RecheckUnit, review: Mapping[str, Any], out: Any
) -> str:
    """Store the review; what became of it, for the result's ``review``."""
    members = [t for t in unit.track_ids if t is not None]
    if not members:
        logger.warning("Re-check of %s: no indexed track to review", unit.root)
        return REVIEW_NOT_SAVED
    try:
        rid = index.save_recheck_review(
            members,
            review,
            review_changes(unit, out["baselines"], out["rereads"]),
        )
        saved = index.get_review(rid)
    except Exception:
        # The write landed and is recorded; a lost review only means the
        # album is not flagged. Never fail the apply over it.
        logger.warning("Recording Re-check's review failed", exc_info=True)
        return REVIEW_NOT_SAVED
    dismissed = saved is not None and saved.status == cr.DISMISSED
    logger.info(
        "Re-check of %s: review %d (%s%s)",
        unit.root,
        rid,
        review["decision"]["outcome"],
        ", stays dismissed" if dismissed else "",
    )
    return REVIEW_DISMISSED if dismissed else REVIEW_OPEN


def _leave(
    index: "LibraryIndex", root: Path, pending: list[tuple[str, str, Any]]
) -> list[tuple[str, str]]:
    # Bookkeeping must never stop a repair: a lost row reads as import.
    try:
        index.add_pending_tag_sources(
            (root / rel, name, src) for rel, name, src in pending
        )
    except Exception:
        logger.warning("Recording Re-check tag sources failed", exc_info=True)
        return []
    return [(rel, name) for rel, name, _ in pending]


def _drop(index: "LibraryIndex", root: Path, pairs: list[tuple[str, str]]) -> None:
    try:
        index.discard_pending_tag_sources((root / rel, name) for rel, name in pairs)
    except Exception:
        logger.warning("Dropping Re-check tag sources failed", exc_info=True)
