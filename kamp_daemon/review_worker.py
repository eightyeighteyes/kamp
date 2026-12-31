"""The Review API's daemon side (KAMP-845): writes in a child, one fetch.

The API process must not read or write a whole album's tags itself
(KAMP-838): an accept or an undo runs ``curation_undo.write_accept`` /
``write_undo`` in a spawn child, through the same helper as Re-check. The
child gets the store's picklable plan and returns the per-track results
(with each file re-read), and never opens the DB or imports musicbrainzngs.

:func:`fetch_release` is the "pick another release" lookup: one transport
call through the broker (``tagger.fetch_release_raw_once``), its failures
mapped to the store's vocabulary so ``kamp_core`` never imports the tagger.
"""

from __future__ import annotations

import logging
import logging.handlers
from email.utils import parsedate_to_datetime
from typing import Any

from kamp_core import curation_review as cr

from .pipeline import _spawn_worker
from .recheck_worker import call_in_subprocess

logger = logging.getLogger(__name__)

#: One album's files, written and re-read; a child past this is stuck.
TIMEOUT_SECONDS = 120.0


def _review_worker(op: str, plan: Any, stage_q: Any, log_q: Any, result_q: Any) -> None:
    """Child entry point: ``("ok", results)`` or ``("error", message)``."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    handler = logging.handlers.QueueHandler(log_q)
    root.addHandler(handler)
    try:
        from kamp_core.curation_undo import write_accept, write_undo

        if op == "accept":
            result_q.put(("ok", write_accept(plan)))
        elif op == "undo":
            result_q.put(("ok", write_undo(plan)))
        else:
            result_q.put(("error", f"unknown review write {op!r}"))
    except Exception as exc:  # noqa: BLE001
        result_q.put(("error", f"{type(exc).__name__}: {exc}"))
    finally:
        # Run inline (tests), the handler would loop replayed records.
        root.removeHandler(handler)


def write_accept_in_subprocess(
    plan: cr.ApplyPlan, *, timeout: float = TIMEOUT_SECONDS
) -> list[cr.AcceptTrackResult]:
    """``write_accept(plan)`` in a spawn child. Blocks; call off the loop."""
    results: list[cr.AcceptTrackResult] = call_in_subprocess(
        _review_worker,
        ("accept", plan),
        timeout=timeout,
        label="Review accept",
        spawn=_spawn_worker,
    )
    return results


def write_undo_in_subprocess(
    plan: cr.UndoPlan, *, timeout: float = TIMEOUT_SECONDS
) -> list[cr.UndoTrackResult]:
    """``write_undo(plan)`` in a spawn child. Blocks; call off the loop."""
    results: list[cr.UndoTrackResult] = call_in_subprocess(
        _review_worker,
        ("undo", plan),
        timeout=timeout,
        label="Review undo",
        spawn=_spawn_worker,
    )
    return results


def _retry_after(exc: BaseException) -> float | None:
    """The Retry-After a failed lookup's HTTP error carried, if visible.

    Only an in-process request has the real ``HTTPError`` (and its
    headers); the broker sends back a status and a message only, so its
    errors give None and the caller's cooldown applies.
    """
    seen: set[int] = set()
    node: BaseException | None = exc
    while node is not None and id(node) not in seen:
        seen.add(id(node))
        headers = getattr(node, "headers", None)
        value = headers.get("Retry-After") if headers is not None else None
        if value:
            try:
                return max(0.0, float(value))
            except ValueError:
                try:
                    when = parsedate_to_datetime(str(value))
                except (TypeError, ValueError):
                    return None
                import time

                return max(0.0, when.timestamp() - time.time())
        cause = getattr(node, "cause", None)
        node = cause if isinstance(cause, BaseException) else node.__cause__
    return None


def fetch_release(mbid: str) -> tuple[Any, str]:
    """(``ReleaseValues``, country) for *mbid*: one request, no retries.

    Raises ``ReleaseNotFound`` for a 404 or a refused request (the same
    MBID gets the same answer; no cooldown), ``ReleaseUnavailable`` for
    anything else, with the server's Retry-After when visible.
    """
    from kamp_core.album_evidence import release_values

    from . import tagger

    try:
        raw = tagger.fetch_release_raw_once(mbid)
    except (tagger.ReleaseNotFoundError, tagger.LookupRefusedError) as exc:
        raise cr.ReleaseNotFound(str(exc)) from exc
    except tagger.LookupUnavailableError as exc:
        raise cr.ReleaseUnavailable(str(exc), _retry_after(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        # A broker protocol error: MusicBrainz did not answer this click.
        raise cr.ReleaseUnavailable(f"{type(exc).__name__}: {exc}") from exc
    return release_values(raw), str(raw.get("country") or "")
