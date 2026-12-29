"""Subprocess-isolated entry point for the ingest pipeline.

Imports of mutagen, musicbrainzngs, requests, and Pillow are deferred to
_pipeline_worker so that watcher.py can import this module without loading
any heavy dependencies into the parent process.  The actual pipeline logic
lives in pipeline_impl.py; this module is only the IPC wrapper.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import multiprocessing
import queue
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .config import Config

if TYPE_CHECKING:
    from .mb_broker import BrokerEndpoint

logger = logging.getLogger(__name__)

# Prefix written to stage_q when the pipeline calls its _on_directory callback.
# Encodes the directory path so the parent can invoke _claim_directory without
# sharing mutable state across the process boundary.
_DIR_SENTINEL = "__dir__:"

# Prefix written to stage_q when the pipeline wants the parent to fire a macOS
# notification.  Payload is a compact JSON object with "title", "subtitle", and
# "message" keys so path separators / colons in the message don't cause parsing
# ambiguity.
_NOTIFY_SENTINEL = "__notify__:"

# Prefix written to stage_q for a pipeline stage update (KAMP-562). Payload is a
# compact JSON object with "stage", "sale_item_id" (str | null), "committed"
# (bool), and "album" (str; KAMP-558, the album label for the indicator tooltip)
# so the parent can route the stage to the right album card. The old bare stage
# string is still accepted by _handle_stage_msg for defensiveness.
_STAGE_SENTINEL = "__stage__:"

# KAMP-861: the MusicBrainz broker's endpoint, set once by the daemon
# (mb_broker.start_for_daemon) and passed to every pipeline worker as a
# spawn argument. A module global rather than a DaemonCore/watcher argument:
# the watcher calls run_in_subprocess from several places, and this keeps
# the endpoint (which carries the broker's key) out of the environment.
# None (CLI paths with no daemon) keeps the workers' in-process client.
_mb_endpoint: "BrokerEndpoint | None" = None


def set_mb_endpoint(endpoint: "BrokerEndpoint | None") -> None:
    global _mb_endpoint
    _mb_endpoint = endpoint


def _pipeline_worker(
    path: Path,
    config: Config,
    mb_endpoint: "BrokerEndpoint | None",
    stage_q: Any,
    log_q: Any,
    result_q: Any,
) -> None:
    """Entry point for the pipeline subprocess.

    All heavy imports (mutagen, musicbrainzngs, requests, Pillow) are deferred
    here — they are never loaded into the parent process.

    With *mb_endpoint* (a daemon's import), every MusicBrainz request goes
    through the broker at ``BATCH`` priority (KAMP-861); without one (a CLI
    path), the worker's own in-process client is used.
    """
    restore: Any = None
    _root = logging.getLogger()
    _root.setLevel(logging.DEBUG)
    _queue_handler = logging.handlers.QueueHandler(log_q)
    _root.addHandler(_queue_handler)
    # Suppress chatty third-party library loggers — the root is at DEBUG so
    # kamp_daemon logs are captured, but urllib3 and musicbrainzngs generate
    # substantial noise at DEBUG/INFO that is not useful in the parent stream.
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("musicbrainzngs").setLevel(logging.WARNING)
    try:
        from .config import _state_dir
        from .mb_identity import apply_user_agent
        from .pipeline_impl import run

        # The subprocess starts with a clean interpreter, so the parent's
        # user agent does not carry over (KAMP-861: one identity source). The
        # broker sets its own; this one is for the per-call fallback.
        apply_user_agent()
        if mb_endpoint is not None:
            from . import tagger
            from .mb_broker import BrokerTransport, Priority

            restore = tagger.set_mb_transport(
                BrokerTransport(mb_endpoint, Priority.BATCH)
            )

        run(
            path,
            config,
            _on_directory=lambda d: stage_q.put(f"{_DIR_SENTINEL}{d}"),
            stage_callback=lambda s, sid, c, alb: stage_q.put(
                f"{_STAGE_SENTINEL}"
                f"{json.dumps({'stage': s, 'sale_item_id': sid, 'committed': c, 'album': alb})}"
            ),
            notify_callback=lambda s: stage_q.put(s),
            # KAMP-523: the live DB path so the pipeline can consume the
            # download → ingest provenance handoff (see pipeline_impl.run).
            index_path=_state_dir() / "library.db",
        )
        result_q.put(("ok", None))
    except Exception as exc:  # noqa: BLE001
        result_q.put(("error", str(exc)))
    finally:
        if restore is not None:
            from . import tagger

            # Inline in tests the worker shares the test's process.
            tagger.set_mb_transport(restore)
        # Remove the handler so that _replay_log_queue re-emission does not
        # loop back through this queue (matters when running inline in tests).
        _root.removeHandler(_queue_handler)


def _spawn_worker(  # pragma: no cover
    target: Any,
    args: tuple[Any, ...],
) -> tuple[Any, Any, Any, Any]:
    """Spawn an isolated subprocess running target(*args, stage_q, log_q, result_q).

    Uses 'spawn' so the child starts with a clean interpreter — heavy pipeline
    dependencies are never inherited from the parent.

    Returns (proc, stage_q, log_q, result_q).
    """
    ctx = multiprocessing.get_context("spawn")
    stage_q: Any = ctx.Queue()
    log_q: Any = ctx.Queue()
    result_q: Any = ctx.Queue()
    proc = ctx.Process(target=target, args=(*args, stage_q, log_q, result_q))
    proc.start()
    return proc, stage_q, log_q, result_q


def _handle_stage_msg(
    msg: str,
    stage_callback: Callable[[str, str | None, bool, str], None] | None,
    on_directory: Callable[[Path], None] | None,
    notification_callback: Callable[[str, str, str], None] | None = None,
) -> None:
    """Dispatch a single message from stage_q to the appropriate callback."""
    if msg.startswith(_DIR_SENTINEL):
        if on_directory is not None:
            on_directory(Path(msg[len(_DIR_SENTINEL) :]))
    elif msg.startswith(_NOTIFY_SENTINEL):
        if notification_callback is not None:
            try:
                payload = json.loads(msg[len(_NOTIFY_SENTINEL) :])
                notification_callback(
                    payload["title"], payload["subtitle"], payload["message"]
                )
            except Exception:
                logger.warning("Malformed notification sentinel: %r", msg)
    elif msg.startswith(_STAGE_SENTINEL):
        if stage_callback is not None:
            try:
                payload = json.loads(msg[len(_STAGE_SENTINEL) :])
                stage_callback(
                    payload["stage"],
                    payload.get("sale_item_id"),
                    bool(payload.get("committed", False)),
                    payload.get("album", ""),
                )
            except Exception:
                logger.warning("Malformed stage sentinel: %r", msg)
    elif stage_callback is not None:
        # Defensive: a bare (legacy) stage string carries no album identity.
        stage_callback(msg, None, False, "")


def _replay_log_queue(log_q: Any) -> None:
    """Re-emit log records from the subprocess into the parent's log handlers."""
    while True:
        try:
            record = log_q.get_nowait()
            logging.getLogger(record.name).handle(record)
        except queue.Empty:
            break


def run_in_subprocess(
    path: Path,
    config: Config,
    _on_directory: Callable[[Path], None] | None = None,
    stage_callback: Callable[[str, str | None, bool, str], None] | None = None,
    notification_callback: Callable[[str, str, str], None] | None = None,
) -> None:
    """Process a single staging item in an isolated subprocess.

    Drop-in replacement for pipeline_impl.run() — same signature, same
    semantics, but mutagen / musicbrainzngs / requests / Pillow are loaded
    only inside the child process and freed when it exits.
    """
    proc, stage_q, log_q, result_q = _spawn_worker(
        _pipeline_worker,
        (path, config, _mb_endpoint),
    )

    # Drain both queues while the subprocess runs.  _DIR_SENTINEL messages in
    # stage_q are routed to _on_directory; _NOTIFY_SENTINEL messages are routed
    # to notification_callback; everything else goes to stage_callback.
    # log_q MUST also be drained here — multiprocessing.Queue uses an OS pipe
    # with a finite buffer; if the subprocess fills log_q without the parent
    # consuming it, the subprocess blocks on put() and proc.is_alive() never
    # becomes False (deadlock).  Draining here also surfaces log records in
    # real-time rather than only after the subprocess exits.
    while proc.is_alive():  # pragma: no cover
        try:
            msg = stage_q.get(timeout=0.1)
            _handle_stage_msg(msg, stage_callback, _on_directory, notification_callback)
        except queue.Empty:
            pass
        _replay_log_queue(log_q)

    # Drain any messages that arrived just before the process exited.
    while True:
        try:
            msg = stage_q.get_nowait()
            _handle_stage_msg(msg, stage_callback, _on_directory, notification_callback)
        except queue.Empty:
            break

    proc.join()
    _replay_log_queue(log_q)

    try:
        status, value = result_q.get_nowait()
    except queue.Empty:  # pragma: no cover
        raise RuntimeError("Pipeline subprocess exited without returning a result")

    if status == "error":
        raise RuntimeError(f"Pipeline failed: {value}")
