"""One process sends every MusicBrainz request the daemon makes (KAMP-861).

Before KAMP-861 up to five processes called MusicBrainz at once: four
pipeline spawn workers, each with musicbrainzngs's own 1 request/s limiter,
plus the daemon process (the album-edit picker). Together they could send
five requests a second from one IP, which is how a user gets rate limited.

``kamp daemon`` now starts one long-lived spawn process, the broker, and
every ``tagger._mb_call`` in the daemon and its pipeline workers goes
through it (:class:`BrokerTransport`). Its single executor thread and
musicbrainzngs's limiter keep the whole daemon at 1 request/s, and the
picker's requests (``Priority.INTERACTIVE``) run before queued imports.

Failure never fails an import: anything that goes wrong before a reply
makes that one call fall back to the caller's in-process client, with one
warning per outage. CLI paths with no daemon keep the in-process client.

Design notes (the review that shaped them is KAMP-861-2-review.md):

- **Queue time is free** (KAMP-893). A request waits as long as the broker
  keeps making progress, and its call is never counted as failed for it.
  While it is queued the broker says so every ``heartbeat_s``, but only
  while its executor is moving; a client that hears nothing for three
  beats stops waiting.
- **Nothing is sent without a go.** When its turn comes the broker says
  ``started`` and waits for the caller's ``go``. A caller that already gave
  up never sends one, so it can fall back in process without the request
  also being sent, and without being charged for it. After ``go`` the
  client waits :attr:`BrokerConfig.call_budget_s` (musicbrainzngs's own
  retries, socket timeouts and back-off, or a busy server's retries) plus
  a grace, so a retry from ``_mb_call`` never duplicates a request that is
  still in flight.
- **The caller's limits travel with the call** (KAMP-895): how many
  requests, for how long, and for a click until when
  (``mb_retry.RetryLimits``). The reply to a failed call carries how many
  requests it sent, so a lookup's attempts share one ceiling.
- **The handshake is ours, outside accept.** ``multiprocessing``'s authkey
  handshake runs inside ``Listener.accept()``, so one stalled or bad peer
  would wedge every caller. The listener has no authkey; each accepted
  connection gets its own thread, which runs a mutual HMAC-SHA256
  challenge with every read guarded by ``poll``. Nothing is unpickled
  before both sides have proved the key.
- **One stable endpoint.** Workers that started earlier keep the endpoint,
  so a restarted broker must bind the same path: a stale socket file left
  by a SIGKILL is unlinked first (only a socket, only in our own 0700
  directory).
- **Supervised by health, not liveness.** ``is_alive()`` says nothing
  about a wedged accept loop or executor; the supervisor pings, and the
  pong says whether the executor is still moving.
"""

from __future__ import annotations

import enum
import functools
import hashlib
import hmac
import itertools
import logging
import logging.handlers
import multiprocessing
import multiprocessing.connection
import os
import queue
import secrets
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import mb_http_log, mb_retry

logger = logging.getLogger(__name__)

#: The musicbrainzngs functions the broker calls. Both ends check it: the
#: client refuses to send anything else, and the server never calls a name
#: outside it. ``get_recording_by_id`` is tier 0's (AcoustID).
ALLOWED: frozenset[str] = frozenset(
    {
        "search_recordings",
        "search_releases",
        "get_release_by_id",
        "get_recording_by_id",
    }
)

#: macOS's sun_path limit (Linux allows 108); the socket path must fit it.
MAX_SOCKET_PATH = 104

_PROTOCOL = b"KMB1"
_NONCE_BYTES = 32
_HANDSHAKE_MAX = 256
#: Slack on every client wait: past a call's budget, or past the heartbeats
#: a queued request should have had.
_REPLY_GRACE_S = 5.0
#: How long a process stays on its in-process client after a broker that
#: never answered (it is wedged; the supervisor will restart it).
_UNHEALTHY_S = 30.0


class Priority(enum.IntEnum):
    """Queue order: the picker (a person waiting) before imports."""

    INTERACTIVE = 0
    BATCH = 1


@dataclass(frozen=True)
class BrokerConfig:
    """Every time knob in one place; the defaults are production's.

    *inner_retries* and *retry_delay_s* are musicbrainzngs's own ``_safe_read``
    defaults (8 tries, ``retry_num * 2`` s apart), reached through a
    broker-local wrapper, so production behaviour is unchanged. They don't
    govern a 503 (``mb_retry`` does), except that one try means one. Tests
    set the delay to 0. *hostname* empty leaves musicbrainzngs's host alone.
    *stall_handler_s* is test-only: every connection handler sleeps that
    long first, which is how a health-ping failure is produced.

    *heartbeat_s* is how often a queued caller is told it is still queued.
    *stall_s* is how long the executor may go without progress (idle and
    not looking at its queue, or past a call's budget) before the broker
    stops saying so and the supervisor restarts it. It must exceed
    *handshake_timeout_s*, which the executor can spend waiting for a go.
    """

    hostname: str = ""
    use_https: bool = True
    rate_limit: bool = True
    retry_delay_s: float = 2.0
    inner_retries: int = 8
    socket_timeout_s: float = 20.0
    heartbeat_s: float = 5.0
    stall_s: float = 30.0
    handshake_timeout_s: float = 5.0
    stall_handler_s: float = 0.0

    @property
    def call_budget_s(self) -> float:
        """The worst case for one call, plus 1 s of rate limit.

        Either every try times out, with musicbrainzngs's back-off between
        tries; or the server was busy until the retry budget ran out, and
        the last request it allowed timed out into one more back-off.
        """
        n = self.inner_retries
        tries = n * self.socket_timeout_s + self.retry_delay_s * n * (n - 1) / 2
        busy = 0.0
        if n > 1:
            busy = mb_retry.IMPORT_BUDGET_S + self.socket_timeout_s
            busy += self.retry_delay_s * (n - 1)
        return max(tries, busy) + 1.0

    @property
    def wedged_after_s(self) -> float:
        """A call running longer than this is stuck, not slow."""
        return self.call_budget_s + self.stall_s


@dataclass(frozen=True)
class BrokerEndpoint:
    """Where the broker listens and the key that proves a peer is ours.

    Picklable: it travels to the broker and the pipeline workers only as
    spawn arguments, never through the environment or a file, so sandboxed
    extension workers never see it.
    """

    address: str
    family: str  # "AF_UNIX" or "AF_PIPE"
    authkey: bytes
    directory: str = ""  # the private socket directory (POSIX only)

    @classmethod
    def create(cls) -> "BrokerEndpoint":
        authkey = secrets.token_bytes(32)
        if sys.platform == "win32":
            name = rf"\\.\pipe\kamp-mb-{secrets.token_hex(8)}"
            return cls(name, "AF_PIPE", authkey)
        # mkdtemp makes the directory 0700, so only this user can reach the
        # socket. A short root keeps the path inside sun_path's limit.
        directory = tempfile.mkdtemp(prefix="kmb-", dir=_short_tmp())
        path = os.path.join(directory, "s")
        if len(path.encode()) >= MAX_SOCKET_PATH:
            shutil.rmtree(directory, ignore_errors=True)
            raise OSError(f"broker socket path too long: {path}")
        return cls(path, "AF_UNIX", authkey, directory)

    def __repr__(self) -> str:  # never print the key
        return f"BrokerEndpoint({self.address!r}, {self.family})"


def _short_tmp() -> str:
    """``/tmp`` when writable (short, so the socket path fits), else the
    platform temp dir."""
    if os.path.isdir("/tmp") and os.access("/tmp", os.W_OK):
        return "/tmp"
    return tempfile.gettempdir()


# ---------------------------------------------------------------- sockets


class HandshakeError(Exception):
    """A peer that does not hold the endpoint's key, or broke the protocol."""


def _digest(key: bytes, label: bytes, nonce: bytes) -> bytes:
    return hmac.new(key, label + nonce, hashlib.sha256).digest()


def _read(conn: Any, timeout: float, maxlength: int | None = _HANDSHAKE_MAX) -> bytes:
    if not conn.poll(timeout):
        raise TimeoutError("broker peer did not answer in time")
    data: bytes = conn.recv_bytes(maxlength)
    return data


def _server_handshake(conn: Any, key: bytes, timeout: float) -> None:
    """Prove the peer holds *key*, and prove we do (mutual, before any
    pickle is read in either direction)."""
    server_nonce = secrets.token_bytes(_NONCE_BYTES)
    conn.send_bytes(_PROTOCOL + server_nonce)
    answer = _read(conn, timeout)
    digest, client_nonce = answer[:32], answer[32:]
    if len(client_nonce) != _NONCE_BYTES or not hmac.compare_digest(
        digest, _digest(key, b"client", server_nonce)
    ):
        raise HandshakeError("peer failed the broker handshake")
    conn.send_bytes(_digest(key, b"server", client_nonce))


def _client_handshake(conn: Any, key: bytes, timeout: float) -> None:
    challenge = _read(conn, timeout)
    if not challenge.startswith(_PROTOCOL):
        raise HandshakeError("not a Kamp MusicBrainz broker")
    server_nonce = challenge[len(_PROTOCOL) :]
    client_nonce = secrets.token_bytes(_NONCE_BYTES)
    conn.send_bytes(_digest(key, b"client", server_nonce) + client_nonce)
    proof = _read(conn, timeout)
    if not hmac.compare_digest(proof, _digest(key, b"server", client_nonce)):
        raise HandshakeError("broker failed the handshake")


def _raw_connect(endpoint: BrokerEndpoint, timeout: float) -> Any:
    """A connected, unauthenticated Connection to *endpoint*."""
    if endpoint.family == "AF_PIPE" or sys.platform == "win32":
        # PipeClient waits out ERROR_PIPE_BUSY itself (up to 20 s) and then
        # raises an OSError, which the caller treats like any refusal.
        return multiprocessing.connection.Client(endpoint.address, family="AF_PIPE")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(endpoint.address)
        # Connection reads the fd directly, so it must be in blocking mode;
        # every read is guarded by poll() instead.
        sock.setblocking(True)
        return multiprocessing.connection.Connection(sock.detach())
    finally:
        sock.close()


def connect(endpoint: BrokerEndpoint, timeout: float = 5.0) -> Any:
    """An authenticated Connection to the broker; raises OSError, EOFError,
    TimeoutError or HandshakeError."""
    conn = _raw_connect(endpoint, timeout)
    try:
        _client_handshake(conn, endpoint.authkey, timeout)
    except BaseException:
        conn.close()
        raise
    return conn


def _unlink_stale_socket(endpoint: BrokerEndpoint) -> None:
    """Remove a socket a killed broker left at the endpoint's path.

    ``SocketListener`` binds without unlinking, and its cleanup never runs
    after a SIGKILL, so a restart on the same path got EADDRINUSE. Only a
    socket is removed, and only inside our own private directory.
    """
    # The platform check also lets mypy --platform win32 skip the POSIX calls.
    if endpoint.family != "AF_UNIX" or sys.platform == "win32":
        return
    path = Path(endpoint.address)
    directory = Path(endpoint.directory)
    if path.parent != directory:
        raise ValueError(f"{path} is not inside {directory}")
    dir_stat = os.lstat(directory)
    if dir_stat.st_uid != os.getuid() or dir_stat.st_mode & 0o077:
        raise PermissionError(f"{directory} is not a private directory of ours")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(st.st_mode):
        raise FileExistsError(f"{path} is not a socket; refusing to remove it")
    os.unlink(path)


class BrokerListener:
    """The broker's listening end. POSIX: our own AF_UNIX socket with an
    accept timeout, so ``serve`` can notice ``stop``. Windows: a named-pipe
    ``Listener`` without an authkey, woken by a dummy connect."""

    def __init__(self, endpoint: BrokerEndpoint) -> None:
        self.endpoint = endpoint
        self._pipe: Any = None
        self._sock: socket.socket | None = None
        if endpoint.family == "AF_PIPE" or sys.platform == "win32":
            self._pipe = multiprocessing.connection.Listener(
                endpoint.address, family="AF_PIPE"
            )
            return
        _unlink_stale_socket(endpoint)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(endpoint.address)
        sock.listen(64)
        sock.settimeout(0.25)
        self._sock = sock

    def accept(self) -> Any | None:
        """The next connection, or None when the accept timed out."""
        if self._pipe is not None:
            return self._pipe.accept()
        assert self._sock is not None
        try:
            conn, _ = self._sock.accept()
        except socket.timeout:
            return None
        conn.setblocking(True)
        return multiprocessing.connection.Connection(conn.detach())

    def wake(self) -> None:
        """Unblock a pipe ``accept`` so ``serve`` sees ``stop``."""
        if self._pipe is None:
            return
        try:
            multiprocessing.connection.Client(
                self.endpoint.address, family="AF_PIPE"
            ).close()
        except OSError:
            pass

    def close(self) -> None:
        if self._pipe is not None:
            self._pipe.close()
        if self._sock is not None:
            self._sock.close()


# ---------------------------------------------------------------- server


@dataclass
class _Request:
    seq: int
    priority: int
    fn_name: str
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    enqueued_at: float
    limits: mb_retry.RetryLimits
    # The executor's turn for this request, the caller's go, the reply.
    offered: threading.Event = field(default_factory=threading.Event)
    confirmed: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    reply: Any = None
    cancelled: bool = False


class _BrokerState:
    """What the executor and the handlers share."""

    def __init__(self, config: BrokerConfig) -> None:
        self.config = config
        self.queue: queue.PriorityQueue[tuple[int, int, _Request]] = (
            queue.PriorityQueue()
        )
        self.seq = itertools.count(1)
        self.busy_since: float | None = None
        self.last_served_at: float | None = None
        self.executor: threading.Thread | None = None
        self.ticked_at = time.monotonic()  # the executor's last progress

    def executor_moving(self) -> bool:
        """False once queued requests can no longer expect a turn."""
        if self.executor is None or not self.executor.is_alive():
            return False
        busy_since = self.busy_since
        if busy_since is not None:
            return time.time() - busy_since <= self.config.wedged_after_s
        return time.monotonic() - self.ticked_at <= self.config.stall_s


def _encode_error(exc: BaseException) -> tuple[Any, ...]:
    """An error as a value: the client rebuilds the same musicbrainzngs
    type with the HTTP code where ``_mb_call`` looks for it. The last field
    is how many requests this thread's call sent."""
    import musicbrainzngs

    if isinstance(exc, musicbrainzngs.WebServiceError):
        cause = getattr(exc, "cause", None)
        code = getattr(cause, "code", None)
        return (
            "mberror",
            type(exc).__name__,
            code if isinstance(code, int) else None,
            getattr(exc, "message", None),
            None if cause is None else str(cause),
            mb_http_log.total(),
        )
    return ("other", type(exc).__name__, str(exc))


def _execute(state: _BrokerState, req: _Request) -> None:
    import musicbrainzngs

    confirmed = False
    if not req.cancelled:
        # The handler asks the caller; only its go lets the request out.
        state.ticked_at = time.monotonic()
        req.offered.set()
        confirmed = req.confirmed.wait(state.config.handshake_timeout_s)
    if req.cancelled or not confirmed:
        reason = "cancelled" if req.cancelled else "unconfirmed"
        logger.debug("mb-broker: skipped seq=%d reason=%s", req.seq, reason)
        # Only a caller that is still there reads this: nothing was sent.
        req.reply = ("dropped",)
        return
    now = time.time()
    state.busy_since = now
    mb_http_log.reset_total()
    try:
        with mb_retry.limited(req.limits):
            result = getattr(musicbrainzngs, req.fn_name)(*req.args, **req.kwargs)
        req.reply = ("ok", result)
    except Exception as exc:  # noqa: BLE001 - returned to the caller
        req.reply = _encode_error(exc)
    finally:
        # Tick first: a long call must not look like a stall once it ends.
        state.ticked_at = time.monotonic()
        state.busy_since = None
        state.last_served_at = time.time()
    # New fields go on the end: harnesses match this line's prefix.
    logger.debug(
        "mb-broker: served seq=%d waited=%.2fs took=%.2fs attempts=%d",
        req.seq,
        now - req.enqueued_at,
        time.time() - now,
        mb_http_log.total(),
    )


def _executor(state: _BrokerState, stop: threading.Event) -> None:
    while not stop.is_set():
        state.ticked_at = time.monotonic()
        try:
            _, _, req = state.queue.get(timeout=0.25)
        except queue.Empty:
            continue
        try:
            _execute(state, req)
        finally:
            req.done.set()


def _hung_up(conn: Any) -> bool:
    """A readable connection nobody should be writing on is a hang-up (the
    caller died, or gave up). A pipe whose peer closed raises instead."""
    try:
        return bool(conn.poll(0))
    except (OSError, EOFError):
        return True


def _serve_call(
    conn: Any, state: _BrokerState, req: _Request, stop: threading.Event
) -> None:
    """See one queued request through. This thread is the connection's only
    writer. Returning early means the caller is gone."""
    beat_at = time.monotonic() + state.config.heartbeat_s
    while not req.offered.wait(0.2):
        if stop.is_set() or _hung_up(conn):
            return
        # Silence is the signal: no beat from an executor that isn't moving.
        if time.monotonic() >= beat_at and state.executor_moving():
            conn.send(("queued",))
            beat_at = time.monotonic() + state.config.heartbeat_s
    conn.send(("started",))
    # done without confirmed: the executor stopped waiting for the go.
    while not req.done.is_set():
        if conn.poll(0.2):
            if conn.recv() != ("go",) or _hung_up(conn):
                return
            req.confirmed.set()
            break
        if stop.is_set():
            return
    while not req.done.wait(0.2):
        if stop.is_set() or _hung_up(conn):
            return
    conn.send(req.reply)


def _handle(conn: Any, state: _BrokerState, key: bytes, stop: threading.Event) -> None:
    config = state.config
    try:
        if config.stall_handler_s:
            time.sleep(config.stall_handler_s)
        _server_handshake(conn, key, config.handshake_timeout_s)
        if not conn.poll(config.handshake_timeout_s):
            return
        # Authenticated: only now is a pickle read.
        msg = conn.recv()
        if msg == ("ping",):
            conn.send(
                (
                    "pong",
                    state.busy_since,
                    state.queue.qsize(),
                    state.last_served_at,
                    state.executor_moving(),
                )
            )
            return
        _kind, priority, fn_name, args, kwargs, limits = msg
        if fn_name not in ALLOWED:
            logger.warning("mb-broker: refused %r (not allowlisted)", fn_name)
            conn.send(("refused", str(fn_name)))
            return
        req = _Request(
            next(state.seq),
            int(priority),
            fn_name,
            tuple(args),
            dict(kwargs),
            time.time(),
            limits,
        )
        state.queue.put((req.priority, req.seq, req))
        logger.debug(
            "mb-broker: enqueued seq=%d priority=%d fn=%s depth=%d",
            req.seq,
            req.priority,
            fn_name,
            state.queue.qsize(),
        )
        try:
            _serve_call(conn, state, req, stop)
        finally:
            # However we leave, the executor must not wait for this caller,
            # and a request it never confirmed must never run.
            if not req.confirmed.is_set():
                req.cancelled = True
                req.confirmed.set()
    except Exception as exc:  # noqa: BLE001 - one connection, one thread
        logger.debug("mb-broker: connection dropped: %s: %s", type(exc).__name__, exc)
    finally:
        conn.close()


def serve(
    listener: BrokerListener,
    stop: threading.Event,
    config: BrokerConfig,
    on_ready: Callable[[], None] | None = None,
) -> None:
    """Accept and answer broker connections until *stop* is set.

    Plain in-process code: the broker process runs it on its main thread,
    and unit tests run it on a thread against a loopback stand-in. Accept
    does no I/O beyond accepting; each connection's handshake and request
    run on its own thread, so a bad peer costs only that thread.
    """
    state = _BrokerState(config)
    key = listener.endpoint.authkey
    executor = threading.Thread(
        target=_executor, args=(state, stop), daemon=True, name="mb-broker-executor"
    )
    state.executor = executor
    executor.start()
    if on_ready is not None:
        on_ready()
    while not stop.is_set():
        try:
            conn = listener.accept()
        except Exception as exc:  # noqa: BLE001 - per connection, keep going
            logger.debug("mb-broker: accept failed: %s: %s", type(exc).__name__, exc)
            continue
        if conn is None:
            continue
        if stop.is_set():
            conn.close()
            break
        threading.Thread(
            target=_handle,
            args=(conn, state, key, stop),
            daemon=True,
            name="mb-broker-conn",
        ).start()
    executor.join(timeout=1.0)


def apply_config(config: BrokerConfig) -> Callable[[], None]:
    """Point this process's musicbrainzngs at *config*; returns an undo.

    The retry knobs reach musicbrainzngs through a wrapper around its
    private ``_safe_read(opener, req, body=None, max_retries=8,
    retry_delay_delta=2.0)``, whose signature a test pins so an upgrade
    fails loudly. The broker process never undoes it; tests do.
    """
    import musicbrainzngs

    mbz = musicbrainzngs.musicbrainz
    saved = (
        mbz.hostname,
        mbz.https,
        mbz.do_rate_limit,
        mbz._safe_read,
        socket.getdefaulttimeout(),
    )
    if config.hostname:
        musicbrainzngs.set_hostname(config.hostname, use_https=config.use_https)
    mbz.do_rate_limit = config.rate_limit
    # After *saved*, so undo removes it; before *original*, so the knobs wrap
    # the logging (KAMP-892). It is what counts the served line's attempts.
    mb_http_log.install()
    original = mbz._safe_read

    # wraps also copies the logging marker, so a later install() is a no-op.
    @functools.wraps(original)
    def _safe_read(
        opener: Any,
        req: Any,
        body: Any = None,
        max_retries: int = 8,
        retry_delay_delta: float = 2.0,
    ) -> Any:
        return original(opener, req, body, config.inner_retries, config.retry_delay_s)

    mbz._safe_read = _safe_read
    # Process-wide, as musicbrainzngs's urllib opener takes no timeout.
    socket.setdefaulttimeout(config.socket_timeout_s)

    def undo() -> None:
        mbz.hostname, mbz.https, mbz.do_rate_limit, mbz._safe_read = saved[:4]
        socket.setdefaulttimeout(saved[4])

    return undo


def _broker_main(  # pragma: no cover - runs only in the spawn child
    endpoint: BrokerEndpoint, config: BrokerConfig, log_q: Any, ready: Any
) -> None:
    """The broker process: a thin wrapper around :func:`serve`."""
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    root.addHandler(logging.handlers.QueueHandler(log_q))
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("musicbrainzngs").setLevel(logging.WARNING)

    from .mb_identity import apply_user_agent

    # A spawn child starts clean: the daemon's user agent does not carry over.
    apply_user_agent()
    apply_config(config)
    parent = multiprocessing.parent_process()
    if parent is not None:
        # An orphaned broker (the daemon was SIGKILLed) must not linger.
        def _exit_with_parent() -> None:
            parent.join()
            os._exit(0)

        threading.Thread(target=_exit_with_parent, daemon=True).start()
    listener = BrokerListener(endpoint)
    serve(listener, threading.Event(), config, on_ready=ready.set)


# ---------------------------------------------------------------- client


class _ProcessHealth:
    """Per process: is the broker known to be wedged, and is an outage
    already reported (one warning per outage, reset by a success)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.unhealthy_until = 0.0
        self.in_outage = False

    def reset(self) -> None:
        with self.lock:
            self.unhealthy_until = 0.0
            self.in_outage = False


_health = _ProcessHealth()


class _Unsent(Exception):
    """The broker call ended before our go, so no request left for it."""


class RemoteHTTPError(Exception):
    """The HTTP failure a broker call ended in; ``code`` is where
    ``_mb_call`` reads the status (404 not found, 400/401 refused)."""

    def __init__(self, code: int | None, message: str) -> None:
        super().__init__(message)
        self.code = code


def _rebuild(reply: tuple[Any, ...]) -> BaseException:
    import musicbrainzngs

    # musicbrainzngs is untyped, so its classes are Any; typed locals keep
    # this free of type: ignore on every platform (root CLAUDE.md, KAMP-749).
    rebuilt: BaseException
    if reply[0] == "mberror":
        _, type_name, code, message, cause_text, _sent = reply
        cls = getattr(musicbrainzngs, type_name, None)
        if not (
            isinstance(cls, type) and issubclass(cls, musicbrainzngs.WebServiceError)
        ):
            cls = musicbrainzngs.WebServiceError
        cause = None
        if cause_text is not None or code is not None:
            cause = RemoteHTTPError(code, cause_text or "")
        rebuilt = cls(message, cause)
        return rebuilt
    if reply[0] == "other":
        _, type_name, message = reply
        found = getattr(musicbrainzngs, type_name, None)
        if isinstance(found, type) and issubclass(found, Exception):
            rebuilt = found(message)
            return rebuilt
        return RuntimeError(f"{type_name}: {message}")
    if reply[0] == "refused":
        return ValueError(f"the broker refused {reply[1]!r}")
    return RuntimeError(f"unexpected broker reply {reply[0]!r}")


class BrokerTransport:
    """A ``tagger`` transport that sends each attempt to the broker.

    One connection per call, so it is safe from the picker's threadpool.
    Any failure before our go (connecting, or while queued) falls back to
    the in-process client for that call (the worker already applied the
    user agent), charged nothing. A broker that fails after the go may
    have sent the request, so that raises NetworkError instead, and
    ``_mb_call``'s next attempt reconnects or falls back.
    """

    def __init__(
        self,
        endpoint: BrokerEndpoint,
        priority: Priority,
        config: BrokerConfig | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.priority = priority
        self.config = config or BrokerConfig()

    def __call__(
        self, fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> Any:
        import musicbrainzngs

        name = getattr(fn, "__name__", "")
        if name not in ALLOWED or getattr(musicbrainzngs, name, None) is not fn:
            # A programming error, not an outage: only real allowlisted
            # functions can be named across a process boundary.
            raise ValueError(f"{fn!r} is not an allowlisted musicbrainzngs function")
        if time.time() < _health.unhealthy_until:
            return self._fallback(fn, args, kwargs, "marked unhealthy")
        limits = mb_retry.current()
        try:
            conn = connect(self.endpoint, self.config.handshake_timeout_s)
        except (OSError, EOFError, TimeoutError, HandshakeError) as exc:
            return self._fallback(fn, args, kwargs, f"{type(exc).__name__}: {exc}")
        unsent = ""
        reply: tuple[Any, ...] = ()
        try:
            message = ("call", int(self.priority), name, args, kwargs, limits)
            reply = self._exchange(conn, message, limits)
        except _Unsent as exc:
            unsent = str(exc)
        finally:
            # Before falling back: a broker that wakes up must find us gone.
            conn.close()
        if unsent:
            return self._fallback(fn, args, kwargs, unsent)
        self._recovered()
        if reply[0] == "ok":
            return reply[1]
        if reply[0] == "mberror":
            mb_http_log.add_to_total(reply[-1])
        raise _rebuild(reply)

    def _exchange(
        self, conn: Any, message: tuple[Any, ...], limits: mb_retry.RetryLimits
    ) -> tuple[Any, ...]:
        """Send *message* and return the broker's final reply; :class:`_Unsent`
        when the request certainly never went out."""
        import musicbrainzngs

        try:
            conn.send(message)
        except (OSError, EOFError) as exc:
            raise _Unsent(f"{type(exc).__name__}: {exc}") from exc
        # Queued: any number of heartbeats, so only silence ends the wait.
        patience = 3 * self.config.heartbeat_s + _REPLY_GRACE_S
        gone = False  # our go is sent: the request may be going out
        while True:
            try:
                # Inside the try: a Windows pipe whose peer died raises from
                # poll itself rather than reading as readable.
                answered = conn.poll(patience)
                if answered:
                    reply: tuple[Any, ...] = conn.recv()
                    if reply[0] == "started":
                        conn.send(("go",))
                        gone = True
                        patience = self.config.call_budget_s + _REPLY_GRACE_S
                        continue
            except (OSError, EOFError) as exc:
                if not gone:
                    raise _Unsent(f"{type(exc).__name__} while queued") from exc
                mb_http_log.add_to_total(limits.requests)
                raise musicbrainzngs.NetworkError(
                    f"broker died mid-call: {type(exc).__name__}"
                ) from exc
            if not answered:
                # Only a wedged broker gets here. Stay off it for a while.
                with _health.lock:
                    _health.unhealthy_until = time.time() + _UNHEALTHY_S
                logger.warning("MusicBrainz broker did not answer; marked unhealthy")
                if not gone:
                    raise _Unsent("silent with the request still queued")
                # It can't say what it sent: assume all it was allowed.
                mb_http_log.add_to_total(limits.requests)
                raise musicbrainzngs.NetworkError("broker did not answer")
            if reply[0] == "dropped":
                raise _Unsent("the broker dropped the request unsent")
            if reply[0] != "queued":
                return reply

    def _fallback(
        self,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        reason: str,
    ) -> Any:
        with _health.lock:
            first = not _health.in_outage
            _health.in_outage = True
        if first:
            logger.warning(
                "MusicBrainz broker unreachable (%s); using an in-process client",
                reason,
            )
        return fn(*args, **kwargs)

    def _recovered(self) -> None:
        with _health.lock:
            if _health.in_outage:
                logger.info("MusicBrainz broker reachable again")
            _health.in_outage = False


def ping(endpoint: BrokerEndpoint, timeout: float) -> tuple[Any, ...] | None:
    """``("pong", busy_since, queued, last_served_at, executor_moving)``, or
    None when the broker did not answer a full handshake and request in
    *timeout*."""
    try:
        conn = connect(endpoint, timeout)
    except (OSError, EOFError, TimeoutError, HandshakeError):
        return None
    try:
        conn.send(("ping",))
        if not conn.poll(timeout):
            return None
        reply = conn.recv()
    except (OSError, EOFError):
        return None
    finally:
        conn.close()
    return tuple(reply) if isinstance(reply, tuple) else None


# ---------------------------------------------------------------- supervisor


class BrokerSupervisor:
    """Starts the broker, keeps it healthy, restarts it on the same
    endpoint, and stops it with the daemon."""

    def __init__(
        self,
        endpoint: BrokerEndpoint,
        config: BrokerConfig | None = None,
        *,
        ping_interval_s: float = 5.0,
        ready_timeout_s: float = 10.0,
        backoff_initial_s: float = 1.0,
        backoff_max_s: float = 30.0,
        healthy_reset_s: float = 60.0,
    ) -> None:
        self.endpoint = endpoint
        self.config = config or BrokerConfig()
        self.ping_interval_s = ping_interval_s
        self.ready_timeout_s = ready_timeout_s
        self.backoff_initial_s = backoff_initial_s
        self.backoff_max_s = backoff_max_s
        self.healthy_reset_s = healthy_reset_s
        self.restarts = 0
        self._ctx = multiprocessing.get_context("spawn")
        self._stop = threading.Event()
        self._proc: Any = None
        self._drain_stop: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self.started = threading.Event()  # set once a broker reports ready
        #: The pid of every broker that reported ready, in order.
        self.ready_pids: list[int | None] = []
        #: The log queue of every generation (each restart makes a new one).
        self.log_queues: list[Any] = []

    @property
    def pid(self) -> int | None:
        proc = self._proc
        return None if proc is None else proc.pid

    def start(self) -> None:
        """Start supervising; returns at once (never blocks daemon start)."""
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="mb-broker-supervisor"
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._kill()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        # Again: a thread that was mid-spawn may have started one more.
        self._kill()
        if self.endpoint.directory:
            shutil.rmtree(self.endpoint.directory, ignore_errors=True)

    # -- one generation

    def _spawn(self) -> Any:
        # A fresh log queue and drain thread for every broker: a process
        # killed while holding the old queue's lock could wedge its reader.
        log_q = self._ctx.Queue()
        self.log_queues.append(log_q)
        ready = self._ctx.Event()
        drain_stop = threading.Event()
        self._drain_stop = drain_stop
        threading.Thread(
            target=_drain_logs,
            args=(log_q, drain_stop),
            daemon=True,
            name="mb-broker-logs",
        ).start()
        proc = self._ctx.Process(
            target=_broker_main,
            args=(self.endpoint, self.config, log_q, ready),
            daemon=True,
            name="mb-broker",
        )
        proc.start()
        self._proc = proc
        return ready

    def _kill(self) -> None:
        proc = self._proc
        if proc is not None and proc.is_alive():
            proc.kill()  # SIGKILL on POSIX, TerminateProcess on Windows
        if proc is not None:
            proc.join(timeout=5.0)
        if self._drain_stop is not None:
            self._drain_stop.set()

    def _wait_ready(self, ready: Any) -> bool:
        end = time.monotonic() + self.ready_timeout_s
        while not self._stop.is_set() and time.monotonic() < end:
            if ready.wait(0.1):
                return True
            if self._proc is not None and not self._proc.is_alive():
                return False
        return False

    def _watch(self) -> str | None:
        """Block until the broker needs a restart (the reason) or stop.

        A death is seen at once through the process sentinel, not at the
        next ping: every caller is in fallback (its own client, its own
        limiter) until the broker is back, so that window must be short.
        Pings, every *ping_interval_s*, catch a broker that is alive but
        wedged.
        """
        missed = 0
        wedged_after = self.config.wedged_after_s
        next_ping = time.monotonic() + self.ping_interval_s
        while not self._stop.is_set():
            proc = self._proc
            if proc is None:
                return "exited code=None"
            slice_s = min(0.25, max(0.0, next_ping - time.monotonic()))
            if multiprocessing.connection.wait([proc.sentinel], slice_s):
                return f"exited code={proc.exitcode}"
            if time.monotonic() < next_ping or self._stop.is_set():
                continue
            next_ping = time.monotonic() + self.ping_interval_s
            pong = ping(self.endpoint, self.config.handshake_timeout_s)
            if pong is None or pong[0] != "pong":
                missed += 1
                if missed >= 2:
                    return "missed 2 health pings"
                continue
            missed = 0
            busy_since = pong[1]
            if busy_since is not None and time.time() - busy_since > wedged_after:
                return f"a call has run {time.time() - busy_since:.0f}s"
            # A dead executor still answers pings.
            if not pong[4]:
                return "its request thread stopped"
        return None

    def _run(self) -> None:
        backoff = self.backoff_initial_s
        while not self._stop.is_set():
            try:
                _unlink_stale_socket(self.endpoint)
            except OSError as exc:
                logger.warning("MusicBrainz broker socket: %s", exc)
            ready = self._spawn()
            if self._wait_ready(ready):
                logger.info("MusicBrainz broker started pid=%s", self.pid)
                self.ready_pids.append(self.pid)
                self.started.set()
            elif not self._stop.is_set():
                logger.warning(
                    "MusicBrainz broker pid=%s not ready after %.0fs",
                    self.pid,
                    self.ready_timeout_s,
                )
            up_at = time.monotonic()
            reason = self._watch()
            if self._stop.is_set() or reason is None:
                break
            exitcode = None if self._proc is None else self._proc.exitcode
            self._kill()
            if time.monotonic() - up_at >= self.healthy_reset_s:
                backoff = self.backoff_initial_s
            if reason.startswith("exited"):
                logger.warning(
                    "MusicBrainz broker exited code=%s; restarting in %gs",
                    exitcode,
                    backoff,
                )
            else:
                logger.warning(
                    "MusicBrainz broker unhealthy (%s); restarting in %gs",
                    reason,
                    backoff,
                )
            self.restarts += 1
            if self._stop.wait(backoff):
                break
            backoff = min(backoff * 2, self.backoff_max_s)


def _drain_logs(log_q: Any, stop: threading.Event) -> None:
    """Re-emit the broker's log records in the daemon (daemon.log)."""
    while not stop.is_set():
        try:
            record = log_q.get(timeout=0.25)
        except queue.Empty:
            continue
        except (EOFError, OSError):
            return
        logging.getLogger(record.name).handle(record)


# ---------------------------------------------------------------- daemon wiring


def sweep_stale_dirs(root: str | None = None) -> list[str]:
    """Remove ``kmb-*`` socket dirs of ours that a killed daemon left
    behind (Electron SIGKILLs the process group); returns what was removed.

    A dir is stale when its socket refuses a connection, or when it has no
    socket and is over a minute old (a broker that never bound).
    """
    if sys.platform == "win32":
        return []
    base = Path(root or _short_tmp())
    removed: list[str] = []
    for directory in sorted(base.glob("kmb-*")):
        try:
            st = os.lstat(directory)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
                continue
            sock_path = directory / "s"
            if sock_path.exists():
                probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    probe.settimeout(1.0)
                    probe.connect(str(sock_path))
                    continue  # a live broker owns it
                except OSError:
                    pass
                finally:
                    probe.close()
            elif time.time() - st.st_mtime < 60:
                continue
            shutil.rmtree(directory)
            removed.append(str(directory))
        except OSError as exc:
            logger.debug("mb-broker: could not sweep %s: %s", directory, exc)
    return removed


def start_for_daemon(
    config: BrokerConfig | None = None, **supervisor_kw: Any
) -> BrokerSupervisor | None:
    """Start the broker for ``kamp daemon`` and route MusicBrainz through it.

    The daemon's transport (the picker, ``INTERACTIVE``) and the pipeline
    workers' endpoint are installed at once, before the broker is ready,
    and left in place whatever happens: each call falls back on its own,
    so a broker that starts late or recovers is picked up by the next
    call. Never raises; returns None when no broker could be set up.
    """
    from . import pipeline, tagger

    try:
        sweep_stale_dirs()
        endpoint = BrokerEndpoint.create()
    except Exception as exc:  # noqa: BLE001 - imports work without a broker
        logger.warning("MusicBrainz broker not started: %s", exc)
        return None
    config = config or BrokerConfig()
    tagger.set_mb_transport(BrokerTransport(endpoint, Priority.INTERACTIVE, config))
    pipeline.set_mb_endpoint(endpoint)
    supervisor = BrokerSupervisor(endpoint, config, **supervisor_kw)
    supervisor.start()
    return supervisor


__all__ = [
    "ALLOWED",
    "BrokerConfig",
    "BrokerEndpoint",
    "BrokerListener",
    "BrokerSupervisor",
    "BrokerTransport",
    "HandshakeError",
    "Priority",
    "apply_config",
    "connect",
    "ping",
    "serve",
    "start_for_daemon",
    "sweep_stale_dirs",
]
