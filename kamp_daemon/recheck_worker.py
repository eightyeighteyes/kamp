"""Run a Re-check plan or apply in a spawn subprocess (KAMP-838, KAMP-863).

The daemon's API thread must not read or write a whole album's tags itself:
mutagen and the file I/O would sit on the server process, and a crash in a
damaged file would take it down. This mirrors the ingest pipeline's wrapper
(``pipeline.py``) and reuses its spawn and log-replay helpers. The child
gets a picklable :class:`~kamp_core.recheck.RecheckUnit` and returns plain
values; it never opens the DB.

**MusicBrainz in the plan child only (KAMP-863).** A preview's child asks
MusicBrainz (``recheck_lookup``) through the daemon's broker when the
daemon passes its endpoint (UI previews ``INTERACTIVE``, CLI previews
``BATCH``), else with its own client (``kamp recheck`` with no daemon). It
re-applies the user agent itself (spawn children inherit nothing) and
restores the tagger's transport when it runs inline in tests. The apply
child never imports the tagger: it re-plans from the preview's cached
lookup. A fresh-interpreter test pins both.
"""

from __future__ import annotations

import logging
import logging.handlers
import queue
import time
from typing import Any, Callable, Iterable

from kamp_core.recheck import RecheckUnit
from kamp_core.recheck_lookup_types import RecheckLookup

from . import pipeline
from .pipeline import _replay_log_queue, _spawn_worker

logger = logging.getLogger(__name__)

#: A unit is at most MAX_UNIT_FILES files; reading and writing that many
#: takes seconds. A child still running after this is stuck (a hung network
#: share), and is killed so the API request returns.
TIMEOUT_SECONDS = 120.0
#: A preview that asks MusicBrainz waits for it. An album search is about 17
#: requests at 1/s (KAMP-856), and a CLI preview is BATCH, queued behind
#: imports; the broker bounds each call itself (``call_budget_s``, 217 s
#: with musicbrainzngs's retries). So a healthy but slow preview can take
#: minutes, and a short timeout would kill it and read as a failure. This
#: only stops a child that is truly stuck; MusicBrainz being down shows up
#: as the lookup's own ``failed`` outcome, which is what starts the
#: cooldown (KAMP-863 review F3), never a timeout.
PLAN_TIMEOUT_SECONDS = 900.0

#: Broker priority by preview origin.
PRIORITIES = ("interactive", "batch")


def _plan(
    unit: RecheckUnit,
    lookup: RecheckLookup | None,
    *,
    local_only: bool,
    mb_endpoint: Any,
    priority: str,
) -> tuple[dict[str, Any], RecheckLookup | None]:
    """The plan op: (the plan's JSON, the lookup it was decided with)."""
    from kamp_core.recheck import plan_unit, to_json

    local = plan_unit(unit)
    if local_only or local.skip:
        # A skip is decided before any lookup: no request, no review row.
        return to_json(local), None
    if lookup is None:
        lookup = _look_up(unit, local, mb_endpoint=mb_endpoint, priority=priority)
    return to_json(plan_unit(unit, lookup)), lookup


def _look_up(
    unit: RecheckUnit, local: Any, *, mb_endpoint: Any, priority: str
) -> RecheckLookup:
    from . import tagger
    from .mb_identity import apply_user_agent
    from .recheck_lookup import lookup_unit

    apply_user_agent()
    restore: Any = None
    if mb_endpoint is not None:
        from .mb_broker import BrokerTransport, Priority

        restore = tagger.set_mb_transport(
            BrokerTransport(
                mb_endpoint,
                Priority.BATCH if priority == "batch" else Priority.INTERACTIVE,
            )
        )
    try:
        return lookup_unit(unit, local)
    finally:
        if restore is not None:
            # Inline in tests the child shares the test's process.
            tagger.set_mb_transport(restore)


def _apply(
    unit: RecheckUnit, token: str, locked: list[str], lookup: RecheckLookup | None
) -> dict[str, Any]:
    """The apply op: the result's JSON, the re-reads and the review payload."""
    from kamp_core.recheck import apply_unit, review_payload, to_json

    result = apply_unit(unit, expected_token=token, locked_paths=locked, lookup=lookup)
    return {
        "result": to_json(result),
        "baselines": dict(result.baselines),
        "rereads": dict(result.rereads),
        "review": review_payload(result),
    }


def _recheck_worker(
    op: str,
    unit: RecheckUnit,
    token: str,
    locked: list[str],
    lookup: RecheckLookup | None,
    options: dict[str, Any],
    stage_q: Any,
    log_q: Any,
    result_q: Any,
) -> None:
    """Child entry point: ``("ok", value)`` or ``("error", message)``.

    *options*: ``local_only``, ``mb_endpoint`` and ``priority`` (plan only).
    """
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    handler = logging.handlers.QueueHandler(log_q)
    root.addHandler(handler)
    try:
        if op == "plan":
            result_q.put(
                (
                    "ok",
                    _plan(
                        unit,
                        lookup,
                        local_only=bool(options.get("local_only")),
                        mb_endpoint=options.get("mb_endpoint"),
                        priority=str(options.get("priority", "interactive")),
                    ),
                )
            )
        elif op == "apply":
            result_q.put(("ok", _apply(unit, token, locked, lookup)))
        else:
            result_q.put(("error", f"unknown Re-check operation {op!r}"))
    except Exception as exc:  # noqa: BLE001
        result_q.put(("error", f"{type(exc).__name__}: {exc}"))
    finally:
        # Same rule as the pipeline worker: run inline (tests), the handler
        # would otherwise loop replayed records back into the queue.
        root.removeHandler(handler)


def run_recheck_in_subprocess(
    op: str,
    unit: RecheckUnit,
    *,
    token: str = "",
    locked: Iterable[str] = (),
    lookup: RecheckLookup | None = None,
    local_only: bool = False,
    priority: str = "interactive",
    timeout: float | None = None,
) -> Any:
    """Plan (``op="plan"``) or apply (``op="apply"``) *unit* in a child.

    ``plan`` returns ``(json, lookup)``: with *lookup* given (the server's
    cooldown stand-in) the child plans with it and asks nothing; with
    *local_only* it plans the KAMP-838 way and returns no lookup. ``apply``
    returns ``{"result", "baselines", "rereads", "review"}``. The daemon's
    broker endpoint (``pipeline._mb_endpoint``) is read here, at call time.

    Blocks until the child returns; call it off the event loop. Raises
    ``RuntimeError`` when the child fails, times out or returns nothing.
    """
    if timeout is None:
        timeout = (
            PLAN_TIMEOUT_SECONDS if op == "plan" and not local_only else TIMEOUT_SECONDS
        )
    options = {
        "local_only": local_only,
        "mb_endpoint": pipeline._mb_endpoint if op == "plan" else None,
        "priority": priority,
    }
    return call_in_subprocess(
        _recheck_worker,
        (op, unit, token, list(locked), lookup, options),
        timeout=timeout,
        label="Re-check",
        spawn=_spawn_worker,
    )


def call_in_subprocess(
    target: Any,
    args: tuple[Any, ...],
    *,
    timeout: float,
    label: str,
    spawn: Callable[..., tuple[Any, Any, Any, Any]],
) -> Any:
    """Run *target* in a spawn child and return its ``("ok", value)`` value.

    Shared by Re-check and the Review API's writes (KAMP-845). *spawn* is
    the caller's module-level ``_spawn_worker``, passed in so each module's
    tests can replace their own. Raises ``RuntimeError`` (worded with
    *label*) when the child fails, times out or returns nothing.
    """
    proc, _stage_q, log_q, result_q = spawn(target, args)
    deadline = time.monotonic() + timeout
    outcome: tuple[str, Any] | None = None
    # Drain the log queue while waiting: a full pipe would block the child's
    # put() forever (see run_in_subprocess). The result is read as soon as it
    # arrives, for the same reason: a large payload fills its pipe too.
    while outcome is None and proc.is_alive():
        try:
            outcome = result_q.get(timeout=0.1)
        except queue.Empty:
            pass
        _replay_log_queue(log_q)
        if time.monotonic() > deadline:
            proc.terminate()
            proc.join()
            raise RuntimeError(f"{label} timed out after {timeout:.0f} s")
    if outcome is None:
        try:
            outcome = result_q.get(timeout=1.0)
        except queue.Empty:
            outcome = None
    proc.join()
    _replay_log_queue(log_q)
    if outcome is None:
        raise RuntimeError(f"{label} subprocess exited without a result")
    status, value = outcome
    if status != "ok":
        raise RuntimeError(f"{label} failed: {value}")
    return value
