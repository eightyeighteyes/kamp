"""The one MusicBrainz client a tag-compare run has (KAMP-834).

Every MusicBrainz request of a run, the reference stage's and the Kamp
child's alike, goes to :class:`CacheServer`, a loopback HTTP server in the
harness parent. It answers from a per-URL JSON cache and only on a miss
asks the upstream, one request at a time and no faster than
``min_interval`` (1.1 s; MusicBrainz allows one per second). That makes the
run polite, and it makes a second run reproducible: with ``offline=True``
nothing leaves the machine, and a miss answers HTTP 400 (which musicbrainzngs
fails fast on) and sets :attr:`MusicBrainzCache.aborted` so the parent stops
the run instead of producing a report with holes.

Online mode requires an explicit ``user_agent``. There is deliberately no
default: the product's own identity embeds a personal contact address, and
which identity a 2,000-request baseline goes out under is the user's call.

The cache directory is held under an exclusive lock for the whole run, so
two runs can't double the request rate. Entries are
``<cache>/<sha[:2]>/<sha>.json`` with ``{url, status, content_type, body,
fetched_at}``. 200 and 404 are cached (both are answers); 5xx and network
failures are retried a bounded number of times and never cached, and a run
that saw one is incomplete (its offline replay would abort).
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import IO, Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit

from ..netguard import is_loopback_host

#: The real service, used only when the user runs online without --upstream.
MUSICBRAINZ_URL = "https://musicbrainz.org"

#: Seconds between upstream requests: MusicBrainz's 1/s plus a margin.
MIN_INTERVAL = 1.1

#: Upstream attempts per miss before it counts as a failure.
MAX_ATTEMPTS = 4

#: Seconds before the first retry after a 5xx, doubling each time (2, 4, 8).
#: MusicBrainz sheds load with 503s; retrying at the normal pace just meets
#: the same limit again (KAMP-854's full run lost 928 lookups that way).
RETRY_BACKOFF = 2.0

#: Statuses that are answers, so they are cached.
_CACHED_STATUSES = (200, 404)

#: serve_forever's poll: shutdown() waits up to one interval, and the
#: default 0.5 s per server added seconds to every harness test (KAMP-854).
_POLL = {"poll_interval": 0.05}


class CacheLocked(RuntimeError):
    """Another run holds this cache directory."""


def cache_key(path: str) -> str:
    """``/ws/2/...?<sorted query>``: the same request in any argument order."""
    parts = urlsplit(path)
    query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
    return parts.path + (f"?{query}" if query else "")


@dataclass
class CacheStats:
    hits: int = 0
    misses: int = 0
    upstream_calls: int = 0
    upstream_failures: int = 0
    #: Answers the cache forced itself (KAMP-862's ``force``).
    forced: int = 0
    #: ``"<status> <key>"`` for the first few failures: a bare count can't
    #: tell MusicBrainz rate limiting (503) from an outage or a timeout (502).
    failure_samples: list[str] = field(default_factory=list)
    offline_misses: list[str] = field(default_factory=list)


class _DirLock:
    """An exclusive, non-blocking lock on ``<dir>/.lock`` (flock or msvcrt)."""

    def __init__(self, directory: Path) -> None:
        self._path = directory / ".lock"
        self._fh: IO[bytes] | None = None

    def acquire(self) -> None:
        fh = open(self._path, "a+b")
        try:
            if sys.platform == "win32":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise CacheLocked(
                f"{self._path.parent} is in use by another tag-compare run"
            ) from exc
        self._fh = fh

    def release(self) -> None:
        if self._fh is None:
            return
        if sys.platform == "win32":
            import msvcrt

            self._fh.seek(0)
            msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        self._fh.close()
        self._fh = None


class MusicBrainzCache:
    """Per-URL cache with a rate-limited upstream; a context manager (lock)."""

    max_attempts = MAX_ATTEMPTS

    def __init__(
        self,
        cache_dir: Path,
        *,
        offline: bool = False,
        upstream: str = MUSICBRAINZ_URL,
        user_agent: str = "",
        min_interval: float = MIN_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        withhold: Callable[[str], bool] | None = None,
        force: Callable[[str], int] | None = None,
    ) -> None:
        """*withhold* answers matching keys as an offline miss, cached or
        not: the evidence harness's positive control for a cache miss
        (KAMP-839).

        *force* (KAMP-862) maps a key to an HTTP status the cache answers
        itself (0: not forced), online or offline, never cached and never
        counted as a miss: the lookup outcomes the evidence controls and
        the daemon harness force (a 503, a 400) are the same in every mode."""
        if not offline and not user_agent.strip():
            raise ValueError(
                "online mode needs an explicit user-agent (--user-agent); there"
                " is no default, so no identity goes out unchosen"
            )
        host = urlsplit(upstream).hostname
        if not offline and min_interval < MIN_INTERVAL and not is_loopback_host(host):
            raise ValueError(
                f"an interval below {MIN_INTERVAL}s is only for a loopback stand-in"
            )
        self.dir = cache_dir
        self.offline = offline
        self.upstream = upstream.rstrip("/")
        self.user_agent = user_agent
        self.min_interval = min_interval
        self.stats = CacheStats()
        self.withhold = withhold
        self.force = force
        self.aborted = threading.Event()
        self._clock = clock
        self._sleep = sleep
        self._last_upstream: float | None = None
        self._lock = threading.Lock()  # one upstream request at a time
        self._failed: dict[str, tuple[int, str, bytes]] = {}
        self._stats_lock = threading.Lock()
        self._dir_lock = _DirLock(cache_dir)
        # No proxies: a loopback stand-in must not be routed through the
        # system proxy, and the real service needs none.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def __enter__(self) -> "MusicBrainzCache":
        self.dir.mkdir(parents=True, exist_ok=True)
        self._dir_lock.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self._dir_lock.release()

    # ------------------------------------------------------------ entries

    def _entry_path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.dir / digest[:2] / f"{digest}.json"

    def _load(self, key: str) -> tuple[int, str, bytes] | None:
        path = self._entry_path(key)
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        return (
            int(entry["status"]),
            str(entry["content_type"]),
            str(entry["body"]).encode("utf-8"),
        )

    def _store(self, key: str, status: int, ctype: str, body: bytes) -> None:
        path = self._entry_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "url": key,
                    "status": status,
                    "content_type": ctype,
                    "body": body.decode("utf-8", errors="replace"),
                    "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        os.replace(tmp, path)

    def cached_body(self, key: str) -> bytes | None:
        """The cached 200 body for *key*, or None; never asks upstream
        (KAMP-856's vote replay reads search bodies with it)."""
        entry = self._load(key)
        if entry is None or entry[0] != 200:
            return None
        return entry[2]

    def identity(self) -> dict[str, Any]:
        """Entry count and a hash over every key and body, for run.json."""
        digest = hashlib.sha256()
        count = 0
        for path in sorted(self.dir.glob("*/*.json")):
            entry = json.loads(path.read_text(encoding="utf-8"))
            digest.update(f"{entry['url']}\0{entry['status']}\0".encode())
            digest.update(str(entry["body"]).encode("utf-8"))
            count += 1
        return {"entries": count, "sha256": digest.hexdigest()}

    # ------------------------------------------------------------ requests

    def _bump(self, name: str) -> None:
        with self._stats_lock:
            setattr(self.stats, name, getattr(self.stats, name) + 1)

    def _fetch(self, key: str) -> tuple[int, str, bytes]:
        if self._last_upstream is not None:
            wait = self._last_upstream + self.min_interval - self._clock()
            if wait > 0:
                self._sleep(wait)
        self._last_upstream = self._clock()
        self._bump("upstream_calls")
        req = urllib.request.Request(
            self.upstream + key, headers={"User-Agent": self.user_agent}
        )
        try:
            with self._opener.open(req, timeout=30) as resp:
                ctype = resp.headers.get("Content-Type", "application/xml")
                return int(resp.status), ctype, resp.read()
        except urllib.error.HTTPError as exc:
            ctype = exc.headers.get("Content-Type", "application/xml")
            return int(exc.code), ctype, exc.read()
        except (urllib.error.URLError, OSError) as exc:
            return 502, "text/plain", f"upstream unreachable: {exc}".encode()

    def get(self, path: str) -> tuple[int, str, bytes]:
        """``(status, content_type, body)`` for a ``/ws/2`` path + query."""
        key = cache_key(path)
        forced = self.force(key) if self.force is not None else 0
        if forced:
            self._bump("forced")
            return forced, "application/xml", b"<error><text>forced</text></error>"
        withheld = self.withhold is not None and self.withhold(key)
        cached = None if withheld else self._load(key)
        if cached is not None:
            self._bump("hits")
            return cached
        self._bump("misses")
        if self.offline or withheld:
            with self._stats_lock:
                self.stats.offline_misses.append(key)
            self.aborted.set()
            return 400, "text/plain", b"offline cache miss"
        with self._lock:
            cached = self._load(key)  # another thread may have fetched it
            if cached is not None:
                return cached
            # A 503 means slow down: a key that already failed this run is
            # answered from memory, so a client's own retries (beets makes
            # six) never cost MusicBrainz another round of attempts.
            if key in self._failed:
                return self._failed[key]
            for attempt in range(self.max_attempts):
                if attempt:
                    self._sleep(RETRY_BACKOFF * 2 ** (attempt - 1))
                status, ctype, body = self._fetch(key)
                if status < 500:
                    break
            if status in _CACHED_STATUSES:
                self._store(key, status, ctype, body)
            elif status >= 500:
                self._failed[key] = (status, ctype, body)
                self._bump("upstream_failures")
                with self._stats_lock:
                    if len(self.stats.failure_samples) < 20:
                        self.stats.failure_samples.append(f"{status} {key}")
            return status, ctype, body


#: A status and headers the server answers itself, without the cache.
Answer = tuple[int, dict[str, str]]


@dataclass(frozen=True)
class CacheRequest:
    """One request a client made to the cache server (KAMP-854)."""

    path: str
    user_agent: str
    #: The status the client got, and when it asked (wall clock, to line up
    #: with the beets probe's records): which album a failure belongs to.
    status: int = 0
    at: float = 0.0

    @property
    def fmt(self) -> str:
        """The ``fmt`` argument: ``json`` for beets, "" for musicbrainzngs."""
        return dict(parse_qsl(urlsplit(self.path).query)).get("fmt", "")


class CacheServer:
    """:class:`MusicBrainzCache` behind a loopback HTTP server.

    ``requests`` logs every request, hit or miss, with the client's
    User-Agent (which never goes upstream). ``CacheStats`` is run-wide and
    only one cache can hold a directory, so a stage that must prove what
    *it* asked for (a beets pass) takes ``len(requests)`` before it starts
    and reads :meth:`requests_since` after.

    *answer* (KAMP-895) may answer a request itself, by its path: a 503 with
    a Retry-After, now and then or always. Unlike the cache's ``force`` it
    sees every request, in order, and sets headers. None lets it through.
    """

    def __init__(
        self,
        cache: MusicBrainzCache,
        answer: Callable[[str], Answer | None] | None = None,
    ) -> None:
        self.cache = cache
        self.answer = answer
        self.requests: list[CacheRequest] = []
        self._log_lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    def requests_since(self, mark: int) -> list[CacheRequest]:
        with self._log_lock:
            return list(self.requests[mark:])

    @property
    def port(self) -> int:
        assert self._server is not None
        return int(self._server.server_address[1])

    def __enter__(self) -> "CacheServer":
        cache = self.cache
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API
                at = time.time()
                headers: dict[str, str] = {}
                own = outer.answer(self.path) if outer.answer is not None else None
                if own is not None:
                    status, headers = own
                    ctype, body = "application/json", b'{"error": "busy"}'
                elif not self.path.startswith("/ws/2/"):
                    status, ctype, body = 400, "text/plain", b"not a /ws/2 path"
                else:
                    status, ctype, body = cache.get(self.path)
                with outer._log_lock:
                    outer.requests.append(
                        CacheRequest(
                            self.path,
                            self.headers.get("User-Agent", ""),
                            status=status,
                            at=at,
                        )
                    )
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(
            target=self._server.serve_forever, kwargs=_POLL, daemon=True
        ).start()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
