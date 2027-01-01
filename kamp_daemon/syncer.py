"""Polling thread that periodically syncs new Bandcamp purchases to staging."""

from __future__ import annotations

import logging
import logging.handlers
import multiprocessing
import queue
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .config import BandcampConfig, Config, _state_dir

if TYPE_CHECKING:
    from kamp_core.library import LibraryIndex


class NeedsLoginError(Exception):
    """No valid Bandcamp session — user must log in before syncing."""


class RateLimited(Exception):
    """Bandcamp is rate-limiting the account — stop working and back off.

    Raised by :func:`process_next_download` instead of failing the item, because
    a 429 is account-wide rather than a property of the item being downloaded.
    The item is returned to 'queued' in place, so the caller resumes it once the
    limiter relaxes (KAMP-639).
    """


logger = logging.getLogger(__name__)


# ------------------------------------------------------------------
# Subprocess worker functions
#
# These run inside an isolated child process spawned by _spawn_worker.
# The bandcamp module is imported only inside the subprocess — process
# isolation provides a clean memory slate and prevents any leaked state
# (open sockets, caches) from affecting the parent daemon.
# ------------------------------------------------------------------


def _sync_worker(
    bc_config: BandcampConfig,
    watch_dir: Path,
    db_path: Path,
    notify_q: Any,
    stop_event: Any,
    status_q: Any,
    log_q: Any,
    result_q: Any,
) -> None:
    """Entry point for the sync subprocess."""
    # Route all log records to the parent via log_q for a consolidated log stream.
    _root = logging.getLogger()
    _root.setLevel(logging.DEBUG)
    handler = logging.handlers.QueueHandler(log_q)
    _root.addHandler(handler)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("musicbrainzngs").setLevel(logging.WARNING)
    try:
        from kamp_core.library import LibraryIndex

        index = LibraryIndex(db_path)
        try:
            if bc_config.collection_mode == "stream":
                from .bandcamp import sync_collection_stream
                from .config import Config

                # Read the "apply Bandcamp labels as genres" toggle from the DB
                # (subprocess: no inherited config) so a disabled toggle stops the
                # labels reaching the library while sync still caches them.
                apply_bc_genres = Config.load(index).tagging.bandcamp_genres
                album_count, track_count, new_album_keys = sync_collection_stream(
                    bc_config=bc_config,
                    watch_dir=watch_dir,
                    index=index,
                    status_callback=lambda msg: status_q.put(msg),
                    art_cache_dir=_state_dir() / "art_cache",
                    batch_indexed_callback=lambda: notify_q.put(True),
                    apply_bandcamp_genres=apply_bc_genres,
                    # Lets a rate-limit pause end the moment the parent wants
                    # to stop. This subprocess is NOT a daemon, so without it a
                    # five-minute cooldown would hold up app quit (KAMP-729).
                    stop_event=stop_event,
                )
                result_q.put(("ok_stream", (album_count, track_count, new_album_keys)))
            else:
                from .bandcamp import sync_new_purchases

                paths = sync_new_purchases(
                    bc_config=bc_config,
                    watch_dir=watch_dir,
                    index=index,
                    status_callback=lambda msg: status_q.put(msg),
                )
                result_q.put(("ok", paths))
        finally:
            index.close()
    except Exception as exc:  # noqa: BLE001
        # NeedsLoginError is identified by class name so the parent process
        # does not need to import bandcamp to handle the login-needed case.
        if type(exc).__name__ == "NeedsLoginError":
            result_q.put(("needs_login", str(exc)))
        else:
            result_q.put(("error", str(exc)))
    finally:
        # Remove the QueueHandler so it doesn't linger when the worker runs
        # in-process during tests — otherwise _replay_log_queue would loop.
        _root.removeHandler(handler)


def _download_album_worker(
    bc_config: BandcampConfig,
    watch_dir: Path,
    db_path: Path,
    sale_item_id: str,
    status_q: Any,
    log_q: Any,
    result_q: Any,
) -> None:
    """Entry point for the single-album download subprocess."""
    _root = logging.getLogger()
    _root.setLevel(logging.DEBUG)
    handler = logging.handlers.QueueHandler(log_q)
    _root.addHandler(handler)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    try:
        from kamp_core.library import LibraryIndex

        from .bandcamp import download_single_album

        index = LibraryIndex(db_path)
        try:
            dest = download_single_album(
                bc_config=bc_config,
                watch_dir=watch_dir,
                index=index,
                sale_item_id=sale_item_id,
                status_callback=lambda msg: status_q.put(msg),
                # KAMP-436/566: byte-progress rides the same queue with a
                # "progress:<downloaded>:<total>" prefix so the parent can demux it
                # to progress_callback(sale_item_id, downloaded, total).
                on_progress=lambda dl, tot: status_q.put(f"progress:{dl}:{tot}"),
            )
            result_q.put(("ok", str(dest)))
        finally:
            index.close()
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ == "NeedsLoginError":
            result_q.put(("needs_login", str(exc)))
        else:
            result_q.put(("error", str(exc)))
    finally:
        _root.removeHandler(handler)


def _mark_synced_worker(
    bc_config: BandcampConfig,
    db_path: Path,
    status_q: Any,
    log_q: Any,
    result_q: Any,
) -> None:
    """Entry point for the mark-synced subprocess."""
    _root = logging.getLogger()
    _root.setLevel(logging.DEBUG)
    handler = logging.handlers.QueueHandler(log_q)
    _root.addHandler(handler)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("musicbrainzngs").setLevel(logging.WARNING)
    try:
        from kamp_core.library import LibraryIndex

        from .bandcamp import mark_collection_synced

        index = LibraryIndex(db_path)
        try:
            mark_collection_synced(bc_config=bc_config, index=index)
            result_q.put(("ok", None))
        finally:
            index.close()
    except Exception as exc:  # noqa: BLE001
        result_q.put(("error", str(exc)))
    finally:
        _root.removeHandler(handler)


def _spawn_worker(  # pragma: no cover
    target: Any,
    args: tuple[Any, ...],
) -> tuple[Any, Any, Any, Any]:
    """Spawn an isolated subprocess running target(*args, status_q, log_q, result_q).

    Uses 'spawn' (not 'fork') so the child starts with a clean interpreter —
    no inherited file descriptors, threads, or loaded modules.

    Returns (proc, status_q, log_q, result_q).
    """
    ctx = multiprocessing.get_context("spawn")
    status_q: Any = ctx.Queue()
    log_q: Any = ctx.Queue()
    result_q: Any = ctx.Queue()
    # Not daemon=True: the parent cleans up via proc.join() so the subprocess
    # terminates naturally rather than being killed when the parent exits.
    proc = ctx.Process(target=target, args=(*args, status_q, log_q, result_q))
    proc.start()
    return proc, status_q, log_q, result_q


def _replay_log_queue(log_q: Any) -> None:
    """Re-emit log records from the subprocess into the parent's log handlers.

    Called after the subprocess exits.  QueueHandler.prepare() serialises
    exc_info into exc_text before pickling, so every record is safe to handle.
    """
    while True:
        try:
            record = log_q.get_nowait()
            logging.getLogger(record.name).handle(record)
        except queue.Empty:
            break


def process_next_download(
    index: "LibraryIndex",
    download_fn: Callable[[str], Any],
    *,
    provider: str = "bandcamp",
    on_state: Callable[[str, str], None] | None = None,
    prepare: Callable[[], None] | None = None,
    retry_delays: Sequence[int] = (5, 10, 20),
    sleep: Callable[[float], None] = time.sleep,
) -> str | None:
    """Process the next queued download through the persistent state machine.

    The enqueue-then-process-in-order engine (KAMP-565). Pops the lowest-position
    'queued' item, marks it 'downloading', runs *download_fn* (the per-item
    downloader, e.g. ``Syncer.download_album``) with 429 back-off, then either
    removes it on success ('done' has no row state) or leaves it 'failed' with its
    error text. **A failed item never aborts the batch** — the failure is captured
    and the function returns normally so the caller can pull the next item.

    *on_state* (if given) is called ``(provider_item_id, state)`` on each
    transition ('downloading' | 'done' | 'failed') for WebSocket broadcast.

    *prepare* (if given) runs before the next item is claimed — while every
    pending row is still 'queued', which is the state the URL prefetch filters
    on. It runs per item, not once per batch, because items enqueued while a
    drain is already in flight need preparing too (KAMP-637).

    Returns the processed provider_item_id, or None when the queue is empty.
    """
    if prepare is not None:
        prepare()
    pid = index.next_queued_download(provider=provider)
    if pid is None:
        return None

    index.mark_downloading(pid, provider=provider)
    if on_state is not None:
        on_state(pid, "downloading")

    # 429 back-off: retry the whole item after a delay; the trailing None is the
    # final attempt with no further retry. Non-429 errors fail immediately.
    for delay in list(retry_delays) + [None]:
        try:
            download_fn(pid)
        except NeedsLoginError:
            logger.warning("Download: no valid session for %s", pid)
            index.mark_download_failed(pid, "Login required", provider=provider)
            if on_state is not None:
                on_state(pid, "failed")
            return pid
        except Exception as exc:
            rate_limited = "429" in str(exc)
            if rate_limited and delay is not None:
                logger.warning(
                    "Download rate-limited for %s; retrying in %ds", pid, delay
                )
                sleep(delay)
                continue
            if rate_limited:
                # KAMP-639: a 429 is account-wide, not this item's fault. Failing
                # it and letting the caller pull the next item is what turned one
                # rate-limited download into a queue-wide cascade — every
                # remaining item burned its own retries and collection walks
                # against an endpoint already refusing us. Put it back where it
                # stands (keeping its URL, which a 429 does not implicate) and
                # make the caller stop and back off.
                logger.warning("Download rate-limited for %s; pausing the queue", pid)
                index.requeue_download(pid, provider=provider)
                if on_state is not None:
                    on_state(pid, "queued")
                raise RateLimited(str(exc)[:200]) from exc
            logger.exception("Download failed for %s", pid)
            index.mark_download_failed(pid, str(exc)[:200], provider=provider)
            if on_state is not None:
                on_state(pid, "failed")
            return pid
        else:
            index.mark_download_done(pid, provider=provider)
            if on_state is not None:
                on_state(pid, "done")
            return pid

    return pid  # pragma: no cover - loop always returns inside


class Syncer:
    """Run Bandcamp collection sync on a configurable interval.

    If ``poll_interval_minutes`` is 0 the syncer is a no-op daemon — use
    ``sync_once()`` directly (e.g. from the ``kamp sync`` subcommand).
    """

    def __init__(self, config: Config) -> None:
        self._config = config
        self._stop_event = threading.Event()
        # KAMP-726: set by reload() to break the polling sleep early so a
        # shortened interval takes effect now rather than after the old one
        # elapses. Distinct from _stop_event, which ends the loop entirely.
        self._wake = threading.Event()
        # One-way latch. stop() is the last thing before shutdown, so once it
        # has run nothing may start a thread that would outlive the daemon.
        self._stopped = False
        # KAMP-728: serialises the sync itself, independently of which thread
        # asked. The poller, the manual-sync endpoint and sync-all all converge
        # on one collection walk, and concurrent walks multiply traffic to the
        # endpoint that rate-limits hardest.
        #
        # A plain Lock is safe despite the KAMP-720 signal-reentrancy lesson,
        # on one invariant: pause()/resume() arrive via SIGUSR1/SIGUSR2 on the
        # main thread and touch only _stop_event, _wake and join(). NEVER
        # acquire this lock from pause(), resume() or stop(), or a signal
        # delivered mid-sync deadlocks the main thread.
        self._sync_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.status_callback: Callable[[str], None] | None = None
        # KAMP-436/566: per-album byte-progress (sale_item_id, downloaded_bytes,
        # total_bytes), addressed by sale_item_id. Distinct from status_callback,
        # which drives the global menu-bar sync indicator and carries no identity.
        self.progress_callback: Callable[[str, int, int], None] | None = None
        self.error_callback: Callable[[str, str, str], None] | None = None
        self.on_tracks_indexed: Callable[[], None] | None = None
        # KAMP-618: fired ONCE at the end of a stream sync with the (album_artist,
        # album) keys of albums indexed for the first time this run, so the daemon
        # can auto-enrich them with Last.fm genres. Distinct from on_tracks_indexed
        # (a per-batch UI ping that can fire mid-sync).
        self.on_stream_albums_added: Callable[[list[tuple[str, str]]], None] | None = (
            None
        )
        # KAMP-654: fired once after any successful collection walk, in the parent
        # process. Named for what happened rather than "after a sync", because the
        # thing a listener cares about is that bandcamp_collection changed --
        # purchase attribution is a pure-DB join over it.
        #
        # The parent, not the subprocess: the child cannot broadcast, its index is
        # closed in a finally, and marshalling a toast payload back through
        # result_q to do the same work is strictly worse.
        self.on_collection_synced: Callable[[], None] | None = None

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def _interval_seconds(self) -> float:
        """The current poll interval, read live so reload() needs no restart."""
        bc = self._config.bandcamp
        return (bc.poll_interval_minutes * 60) if bc else 0.0

    def start(self) -> bool:
        """Start the polling thread. Return True only if this call started it.

        Exactly one thread owns sync management (KAMP-726). A caller that finds
        one already running gets False rather than a second thread — two
        generations polling at once doubles the request rate against the
        Bandcamp collection endpoint, which is the hardest-rate-limited one.
        """
        if self._stopped:
            return False
        bc = self._config.bandcamp
        if bc is None or bc.poll_interval_minutes <= 0:
            return False
        if self._thread is not None and self._thread.is_alive():
            # Deliberately not an error: reload()/resume() and `kamp daemon
            # resume` all route here, and "one is already running" is the
            # correct outcome for each.
            return False
        self._wake.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="syncer")
        self._thread.start()
        logger.info(
            "Bandcamp syncer started — polling every %d minute(s).",
            bc.poll_interval_minutes,
        )
        return True

    def stop(self) -> None:
        """Signal the polling thread to exit and wait for it.

        The join is deliberately bounded: _run only checks the stop event
        between iterations, so a sync already in flight cannot be interrupted
        and a wedged one must not block daemon shutdown. The thread is a daemon
        thread, so anything still running is reaped at interpreter exit. This
        means stop() returning does NOT guarantee the thread has exited — do
        not write tests that assume it does (KAMP-721).

        Terminal: after this, start() will not spawn again (KAMP-726). reload()
        and resume() are reachable from HTTP handlers on the anyio worker pool
        while this arrives on the main thread via SIGTERM, so without the latch
        a start() can win that race and leave a thread polling after shutdown.
        """
        self._stopped = True
        self._stop_event.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def reload(self, config: Config) -> None:
        """Apply a new config live.

        A changed ``poll_interval_minutes`` takes effect immediately without
        restarting the thread: _run reads the interval live and _wake breaks
        the current sleep.

        This used to stop the thread, join it with a 5s bound, CLEAR the stop
        event and start a replacement. A sync outlasting that join — a real
        collection walk easily does — left the old thread looping against a
        cleared event, so two generations polled at once (KAMP-726). Not
        restarting at all is the fix: there is no second generation to race.
        """
        old_interval = (
            self._config.bandcamp.poll_interval_minutes if self._config.bandcamp else 0
        )
        new_interval = config.bandcamp.poll_interval_minutes if config.bandcamp else 0
        self._config = config

        if old_interval != new_interval:
            logger.info(
                "Poll interval changed (%d → %d min); applying to the syncer thread.",
                old_interval,
                new_interval,
            )
            # Wake a sleeping thread so it re-reads the interval now. start()
            # is a no-op while one is running, and covers the case where the
            # interval rose from 0 and there is no thread yet.
            self._wake.set()
            self.start()
        else:
            logger.info("Syncer config reloaded.")

    def pause(self) -> None:
        """Stop the polling thread temporarily.

        The stop event is set and the thread is joined, but the event is *not*
        cleared — call resume() to restart polling.

        Deliberately does NOT clear self._thread (KAMP-726). The join is
        bounded, so a sync still in flight outlives it; nulling the reference
        would hide that live thread from start()'s liveness check and let
        resume() spawn a second one alongside it.
        """
        self._stop_event.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        logger.info("Syncer paused")

    def resume(self) -> None:
        """Resume polling after a pause.

        If the paused thread is still winding down it simply picks up again
        once the event is clear — start() declines to add a second.
        """
        self._stop_event.clear()
        self._wake.clear()
        self.start()
        logger.info("Syncer resumed")

    def sync_once(self, *, skip_auto_mark: bool = False) -> None:
        """Download any new purchases in an isolated subprocess.

        The bandcamp module is loaded only inside the child process.
        Log records emitted inside the subprocess are replayed into the
        parent's log stream after the process exits.

        If no state file exists and ``skip_auto_mark`` is False, the entire
        collection is marked as already synced before downloading.  This
        prevents re-downloading the full collection on a first run where the
        user already has their Bandcamp purchases locally.  Pass
        ``skip_auto_mark=True`` (e.g. via ``kamp sync --download-all``)
        to bypass this behaviour and download everything from scratch.

        Declines, rather than queues, when a sync is already running
        (KAMP-728). Returns None either way: BaseSyncer.sync_once is the public
        extension contract and widening it to bool would be an incompatible
        override. Callers that need to know should read ``is_syncing`` first.
        """
        bc = self._config.bandcamp
        if bc is None:
            logger.warning("No [bandcamp] section in config — nothing to sync.")
            return
        # Non-blocking: a manual press landing on a running sync should return
        # at once, not stack up behind a multi-minute collection walk.
        if not self._sync_lock.acquire(blocking=False):
            logger.info("Bandcamp sync already running — ignoring this request.")
            return
        try:
            self._sync_once_locked(bc, skip_auto_mark=skip_auto_mark)
        finally:
            self._sync_lock.release()

    @property
    def is_syncing(self) -> bool:
        """True while a sync holds the lock.

        Deliberately NOT derived from the sync-status string the UI shows:
        download_album drives that too, so guarding on it would make a queued
        album download block a manual sync.
        """
        return self._sync_lock.locked()

    def _sync_once_locked(self, bc: Any, *, skip_auto_mark: bool = False) -> None:
        """The body of sync_once. Caller must hold _sync_lock."""
        db_path = _state_dir() / "library.db"

        if not skip_auto_mark and bc.collection_mode != "stream":
            # First-run detection for download mode: if bandcamp_collection has
            # no rows, mark the entire existing collection as synced before
            # downloading to avoid re-downloading a library the user already has.
            # Skipped in stream mode (stream sync indexes everything as remote
            # directly; auto-mark would incorrectly set items to mode='local').
            # Use --download-all (skip_auto_mark=True) to bypass.
            from kamp_core.library import LibraryIndex as _LI

            _idx = _LI(db_path)
            _is_first_run = not _idx.get_collection_state()
            _idx.close()
            if _is_first_run:
                logger.info(
                    "No sync state found — marking existing collection as already synced "
                    "before first download.  Use --download-all to re-download everything."
                )
                self.mark_synced()

        logger.info("Starting Bandcamp sync…")
        # Signal "sync in progress" immediately — the subprocess spends most
        # of its time logging in and fetching the collection before any per-item
        # status_callback is invoked, so without this the menu bar would show
        # "Idle" for the entire sync unless there are actual downloads.
        if self.status_callback is not None:
            self.status_callback("Syncing\u2026")

        _ctx = multiprocessing.get_context("spawn")
        notify_q: Any = _ctx.Queue()
        # Bridges this thread's stop event into the subprocess so a rate-limit
        # pause in there ends immediately on shutdown (KAMP-729). A plain
        # threading.Event cannot cross a process boundary.
        child_stop: Any = _ctx.Event()
        proc, status_q, log_q, result_q = _spawn_worker(
            _sync_worker,
            (bc, self._config.paths.watch_folder, db_path, notify_q, child_stop),
        )

        # Drain both queues while the subprocess runs.  log_q MUST be drained
        # here — if the subprocess fills it without the parent consuming it,
        # the subprocess blocks on put() and proc.is_alive() never becomes
        # False (deadlock).  Draining here also surfaces logs in real time.
        while proc.is_alive():  # pragma: no cover
            if self._stop_event.is_set():
                child_stop.set()
            try:
                msg = status_q.get(timeout=0.1)
                if self.status_callback is not None:
                    self.status_callback(msg)
            except queue.Empty:
                pass
            _replay_log_queue(log_q)
            while True:
                try:
                    notify_q.get_nowait()
                except queue.Empty:
                    break
                self._notify_tracks_indexed()

        # Drain any messages that arrived just before the process exited.
        while True:
            try:
                msg = status_q.get_nowait()
                if self.status_callback is not None:
                    self.status_callback(msg)
            except queue.Empty:
                break
        while True:
            try:
                notify_q.get_nowait()
            except queue.Empty:
                break
            self._notify_tracks_indexed()

        proc.join(timeout=10)
        _replay_log_queue(log_q)

        try:
            status, value = result_q.get_nowait()
        except queue.Empty:  # pragma: no cover
            raise RuntimeError("Sync subprocess exited without returning a result")

        if status == "needs_login":
            if self.status_callback is not None:
                self.status_callback("")
            raise NeedsLoginError(value)

        if status == "error":
            raise RuntimeError(f"Bandcamp sync failed: {value}")

        if status == "ok_stream":
            album_count, track_count, new_album_keys = value
            if track_count:
                logger.info(
                    "Sync complete: %d album(s), %d track(s) indexed as remote.",
                    album_count,
                    track_count,
                )
                self._notify_tracks_indexed()
            else:
                logger.info(
                    "Sync complete: %d album(s) already up to date.", album_count
                )
            # Fire ONCE, after the subprocess has fully completed, with the newly
            # indexed albums (KAMP-618). on_tracks_indexed above can fire per-batch
            # mid-sync, so it is the wrong hook for a one-shot enrichment trigger.
            if new_album_keys and self.on_stream_albums_added is not None:
                self.on_stream_albums_added(new_album_keys)
        else:
            paths = value or []
            if paths:
                logger.info(
                    "Sync complete: %d file(s) downloaded to watch folder.", len(paths)
                )
            else:
                logger.info("Sync complete: nothing new.")
        # Clear the status display in the menu bar (applies to both automatic
        # and manual syncs — an empty string signals "no active sync").
        if self.status_callback is not None:
            self.status_callback("")

        # The ONE place this fires, deliberately. Both result branches converge
        # here, and the other two entry points route through this method:
        # sync_all_purchases() delegates to sync_once() in both modes, and
        # mark_synced() is invoked from *inside* sync_once()'s first-run branch
        # above. Firing at those sites too would double-fire, and firing in
        # mark_synced() would fire before the sync that produces the purchases.
        #
        # A listener that raises must not fail the sync -- the collection is
        # already written and this is bookkeeping on top of it.
        if self.on_collection_synced is not None:
            try:
                self.on_collection_synced()
            except Exception:  # noqa: BLE001
                logger.warning("on_collection_synced failed", exc_info=True)

    def _notify_tracks_indexed(self) -> None:
        """Tell listeners new tracks landed, without letting one break the sync.

        These fire from inside the notify_q drain, and _broadcast ends in
        call_soon_threadsafe, which raises on a closed event loop. A shutdown
        race used to take the whole sync down mid-drain — and a parent that
        stops draining makes the subprocess block on put(). Mirrors the guard
        on_collection_synced already has (KAMP-730).
        """
        if self.on_tracks_indexed is None:
            return
        try:
            self.on_tracks_indexed()
        except Exception:  # noqa: BLE001
            logger.warning("on_tracks_indexed failed", exc_info=True)

    def sync_all_purchases(self) -> None:
        """Re-sync or re-download the entire Bandcamp collection.

        In stream mode: re-indexes all purchases as remote (no state reset needed;
        stream sync is unconditional).  In download mode: resets sync state so the
        next sync re-downloads everything.

        Takes the sync lock around BOTH halves and calls the already-locked
        body, rather than going through sync_once (KAMP-728). Two reasons: a
        non-reentrant lock taken twice would self-deadlock, and more
        importantly the reset must be atomic with the sync. Resetting and then
        declining would leave the collection state wiped with no re-download —
        and with poll_interval_minutes at 0 there is no next poll to recover
        it, so that loss would be permanent.
        """
        bc = self._config.bandcamp
        if bc is None:
            logger.warning("No [bandcamp] section in config — nothing to sync.")
            return
        if not self._sync_lock.acquire(blocking=False):
            logger.info("Bandcamp sync already running — ignoring this re-sync.")
            return
        try:
            if bc.collection_mode == "stream":
                logger.info(
                    "Bandcamp re-sync (stream): re-indexing all purchases as remote."
                )
                self._sync_once_locked(bc, skip_auto_mark=True)
                return

            from kamp_core.library import LibraryIndex as _LI

            db_path = _state_dir() / "library.db"
            idx = _LI(db_path)
            try:
                idx.reset_collection_sync_state()
            finally:
                idx.close()
            logger.info("Bandcamp sync-all: reset collection sync state.")
            self._sync_once_locked(bc, skip_auto_mark=True)
        finally:
            self._sync_lock.release()

    def _dispatch_download_msg(self, msg: str, sale_item_id: str) -> None:
        """Route a status_q message from the download subprocess.

        Byte-progress arrives as ``"progress:<downloaded>:<total>"`` and is demuxed
        to ``progress_callback(sale_item_id, downloaded, total)``; a malformed
        payload is ignored. Every other message is a human-readable status string
        for the global sync indicator (KAMP-436/566).
        """
        if msg.startswith("progress:"):
            if self.progress_callback is not None:
                parts = msg[len("progress:") :].split(":")
                try:
                    downloaded, total = int(parts[0]), int(parts[1])
                except (ValueError, IndexError):
                    return
                self.progress_callback(sale_item_id, downloaded, total)
            return
        if self.status_callback is not None:
            self.status_callback(msg)

    def download_album(self, sale_item_id: str) -> str:
        """Download a single Bandcamp album by its sale_item_id.

        Runs in an isolated subprocess.  Returns the path to the downloaded
        ZIP on success.  Raises ``RuntimeError`` or ``NeedsLoginError`` on
        failure.
        """
        bc = self._config.bandcamp
        if bc is None:
            raise RuntimeError("No [bandcamp] section in config — cannot download.")

        db_path = _state_dir() / "library.db"

        if self.status_callback is not None:
            self.status_callback(f"Downloading {sale_item_id}…")

        proc, status_q, log_q, result_q = _spawn_worker(
            _download_album_worker,
            (bc, self._config.paths.watch_folder, db_path, sale_item_id),
        )

        while proc.is_alive():  # pragma: no cover
            try:
                msg = status_q.get(timeout=0.1)
                self._dispatch_download_msg(msg, sale_item_id)
            except queue.Empty:
                pass
            _replay_log_queue(log_q)

        while True:
            try:
                msg = status_q.get_nowait()
                self._dispatch_download_msg(msg, sale_item_id)
            except queue.Empty:
                break

        proc.join(timeout=10)
        _replay_log_queue(log_q)

        if self.status_callback is not None:
            self.status_callback("")

        try:
            status, value = result_q.get_nowait()
        except queue.Empty:  # pragma: no cover
            raise RuntimeError("Download subprocess exited without returning a result")

        if status == "needs_login":
            raise NeedsLoginError(value)
        if status == "error":
            raise RuntimeError(f"Album download failed: {value}")

        return str(value)  # path to the downloaded ZIP

    def mark_synced(self) -> None:
        """Mark the entire collection as already downloaded without fetching anything."""
        bc = self._config.bandcamp
        if bc is None:
            logger.warning("No [bandcamp] section in config — nothing to mark.")
            return
        db_path = _state_dir() / "library.db"

        proc, _status_q, log_q, result_q = _spawn_worker(
            _mark_synced_worker,
            (bc, db_path),
        )

        # Drain log_q while the subprocess runs — same pattern as sync_once().
        # Without draining, a verbose subprocess can fill the queue and block
        # on put(), preventing it from ever writing its result.
        while proc.is_alive():  # pragma: no cover
            _replay_log_queue(log_q)

        proc.join(timeout=10)
        _replay_log_queue(log_q)

        try:
            status, value = result_q.get_nowait()
        except queue.Empty:  # pragma: no cover
            raise RuntimeError(
                "Mark-synced subprocess exited without returning a result"
            )

        if status == "error":
            raise RuntimeError(f"Bandcamp mark-synced failed: {value}")

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _run(self) -> None:
        me = threading.current_thread()

        while not self._stop_event.is_set():
            # Backstop (KAMP-726). start()'s liveness guard should make this
            # unreachable, but a thread outliving its owner is expensive to
            # diagnose and this is the cheapest possible tripwire. The
            # is-not-None arm matters: _run is also called directly, on the
            # main thread, by tests that drive one iteration by hand.
            if self._thread is not None and self._thread is not me:
                logger.info("Syncer thread retired — another generation owns sync.")
                break
            # Cleared BEFORE the sync, not before the wait: a reload() landing
            # while sync_once() runs must survive to the wait below, or the
            # wake-up is lost and the thread sleeps out the whole old interval.
            self._wake.clear()
            try:
                self.sync_once()
            except NeedsLoginError:
                # No session — surface via status callback and stop polling.
                # The user must log in (via menu bar or Preferences) before
                # automatic syncing can resume.
                logger.warning(
                    "Bandcamp sync paused: no valid session. Log in to resume."
                )
                if self.status_callback is not None:
                    self.status_callback("Login required")
                break
            except Exception as exc:
                if self._stop_event.is_set():
                    # Shutdown killed the worker subprocess mid-walk, so
                    # sync_once correctly reports that it vanished. Expected,
                    # not a fault: logging it as an unhandled error with a
                    # traceback sends the next person debugging a real problem
                    # chasing a shutdown artefact.
                    logger.info("Bandcamp sync interrupted by shutdown.")
                    break
                logger.exception("Unhandled error during Bandcamp sync")
                if self.error_callback is not None:
                    self.error_callback(
                        "Kamp",
                        "Bandcamp sync failed",
                        str(exc)[:120],
                    )
            # Read the interval live so reload() needs no restart, and wait on
            # _wake so a shortened interval does not sit out the old sleep.
            interval = self._interval_seconds()
            if interval <= 0:
                # Polling turned off at runtime. Retire rather than loop: a
                # zero timeout would return instantly and spin the sync.
                # Checked here, after the sync, so a direct _run() call at
                # interval 0 still performs its single iteration.
                logger.info("Bandcamp polling disabled; syncer thread exiting.")
                break
            # A pause()/stop() landing before the clear() above had its wake-up
            # wiped, so check the stop event rather than sleep on _wake alone.
            if not self._stop_event.is_set():
                self._wake.wait(timeout=interval)


def logout() -> None:
    """Clear the Bandcamp session from the DB, preserving the collection ledger.

    Only the session is cleared. The bandcamp_collection table is the file→purchase
    provenance map (which local files came from which sale_item_id, KAMP-528), so
    wiping it on every logout needlessly destroys that mapping — and, with the FK
    from provenanced albums/tracks, the bare DELETE would raise. The next sync after
    re-authentication reconciles the ledger instead of rebuilding it from scratch.
    """
    from kamp_core.library import LibraryIndex

    state = _state_dir()
    db_path = state / "library.db"

    if db_path.exists():
        index = LibraryIndex(db_path)
        try:
            index.clear_session("bandcamp")
        finally:
            index.close()
        logger.info("Bandcamp logout: session cleared; collection ledger preserved.")

    import shutil

    art_cache = state / "art_cache"
    if art_cache.exists():
        shutil.rmtree(art_cache)
        logger.info("Bandcamp logout: art cache cleared.")

    # Remove legacy files left over from pre-v19 installs.
    session_file = state / "bandcamp_session.json"
    state_file = state / "bandcamp_state.json"
    removed: list[str] = []
    for f in (session_file, state_file):
        if f.exists():
            f.unlink()
            removed.append(f.name)

    if removed:
        logger.info("Bandcamp logout: removed legacy files %s.", ", ".join(removed))
