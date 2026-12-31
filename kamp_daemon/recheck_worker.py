"""Run a Re-check plan or apply in a spawn subprocess (KAMP-838).

The daemon's API thread must not read or write a whole album's tags itself:
mutagen and the file I/O would sit on the server process, and a crash in a
damaged file would take it down. This mirrors the ingest pipeline's wrapper
(``pipeline.py``) and reuses its spawn and log-replay helpers. The child
gets a picklable :class:`~kamp_core.recheck.RecheckUnit` and returns plain
JSON; it never opens the DB and never imports musicbrainzngs (Re-check is
local only), so unlike the pipeline worker it sets no MusicBrainz agent.
"""

from __future__ import annotations

import logging
import logging.handlers
import queue
import time
from typing import Any, Callable, Iterable

from kamp_core.recheck import RecheckUnit

from .pipeline import _replay_log_queue, _spawn_worker

logger = logging.getLogger(__name__)

#: A unit is at most MAX_UNIT_FILES files; reading and writing that many
#: takes seconds. A child still running after this is stuck (a hung network
#: share), and is killed so the API request returns.
TIMEOUT_SECONDS = 120.0


def _recheck_worker(
    op: str,
    unit: RecheckUnit,
    token: str,
    locked: list[str],
    stage_q: Any,
    log_q: Any,
    result_q: Any,
) -> None:
    """Child entry point: ``("ok", json)`` or ``("error", message)``."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    handler = logging.handlers.QueueHandler(log_q)
    root.addHandler(handler)
    try:
        from kamp_core.recheck import apply_unit, plan_unit, to_json

        if op == "plan":
            result_q.put(("ok", to_json(plan_unit(unit))))
        elif op == "apply":
            result = apply_unit(unit, expected_token=token, locked_paths=locked)
            result_q.put(("ok", to_json(result)))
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
    timeout: float = TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Plan (``op="plan"``) or apply (``op="apply"``) *unit* in a child.

    Blocks until the child returns; call it off the event loop. Raises
    ``RuntimeError`` when the child fails, times out or returns nothing.
    """
    payload: dict[str, Any] = call_in_subprocess(
        _recheck_worker,
        (op, unit, token, list(locked)),
        timeout=timeout,
        label="Re-check",
        spawn=_spawn_worker,
    )
    return payload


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
