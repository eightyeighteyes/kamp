"""Say why MusicBrainz refused a request (KAMP-892), and ask again (KAMP-895).

musicbrainzngs retries a 503 or 429 inside its private ``_safe_read`` and
throws the headers and body away, so daemon.log only ever showed "retried 8
times". This wraps that function and passes it an opener that logs each
refusal on its way through.

The opener also retries a 503 itself, because only it sees the Retry-After
that musicbrainzngs ignores; ``mb_retry`` says when and how often. Every
other failure is raised to musicbrainzngs, whose own retries are unchanged.

musicbrainzngs is imported lazily, as in ``mb_identity``.
"""

from __future__ import annotations

import functools
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
from typing import Any
from xml.etree import ElementTree

from . import mb_retry

logger = logging.getLogger(__name__)

#: Set on the wrapper. ``functools.wraps`` copies it to any wrapper put around
#: ours (the broker's), so a later :func:`install` cannot log twice.
MARKER = "_kamp_logs_refusals"

_REFUSALS = (429, 503)
#: Enough for any error document; a hostile one is not read further.
_BODY_LIMIT = 4096
#: Per server-controlled value, so one answer cannot flood a 1 MB log.
_TEXT_LIMIT = 200

_local = threading.local()


def reset_total() -> None:
    """Start counting this thread's HTTP attempts again."""
    _local.total = 0


def total() -> int:
    """HTTP attempts this thread has made since :func:`reset_total`."""
    return int(getattr(_local, "total", 0))


def add_to_total(requests: int) -> None:
    """Count *requests* made for this thread elsewhere (by the broker)."""
    _local.total = total() + requests


def _clean(text: str | None) -> str:
    """Server text made safe for one log line: no newlines or control bytes."""
    joined = " ".join((text or "").split())
    return "".join(c for c in joined if c.isprintable())[:_TEXT_LIMIT] or "-"


def _message(body: bytes) -> str:
    """The server's own words: the JSON or XML error, else the raw start."""
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict) and "error" in parsed:
            return str(parsed["error"])
    except ValueError:
        pass
    try:
        root = ElementTree.fromstring(body)
        if root.tag.rsplit("}", 1)[-1] == "error":
            return " ".join(child.text or "" for child in root)
    except ElementTree.ParseError:
        pass
    return body.decode("utf-8", "replace")


def _function_name(url: str) -> str:
    """The musicbrainzngs function behind *url*. Only the path is read: the
    query string holds the user's artist and title."""
    parts = urllib.parse.urlsplit(url).path.split("/")
    if len(parts) != 5 or parts[1:3] != ["ws", "2"]:
        return "-"
    entity, mbid = _clean(parts[3]), parts[4]
    return f"get_{entity}_by_id" if mbid else f"search_{entity}s"


def _log_refusal(exc: urllib.error.HTTPError, url: str, attempt: int) -> None:
    # A diagnostic must never change how the request ends, so nothing raised
    # here may escape.
    try:
        try:
            # Safe to consume: upstream never reads a refused body.
            message = _message(exc.read(_BODY_LIMIT))
        except Exception:  # noqa: BLE001 - the status is still worth a line
            message = ""
        headers = exc.headers
        logger.info(
            "MusicBrainz refused: status=%d fn=%s attempt=%d zone=%s who=%s "
            "retry_after=%s error=%r",
            exc.code,
            _function_name(url),
            attempt,
            _clean(headers.get("X-RateLimit-Zone")),
            _clean(headers.get("X-RateLimit-Who")),
            _clean(headers.get("Retry-After")),
            _clean(message),
        )
    except Exception:  # noqa: BLE001
        logger.debug("could not log a MusicBrainz refusal", exc_info=True)


class _Opener:
    """The opener for one ``_safe_read`` call, which is one run of retries."""

    def __init__(self, opener: Any, url: str, mbz: Any, retry_busy: bool) -> None:
        self._opener = opener
        self._url = url
        self._mbz = mbz
        self._retry_busy = retry_busy
        self._limits = mb_retry.current()
        self._started = time.time()
        self._attempt = 0
        self._refusals = 0  # 503s met
        self._last: BaseException | None = None

    def open(self, *args: Any, **kwargs: Any) -> Any:
        while True:
            self._check_limits()
            self._attempt += 1
            add_to_total(1)
            mb_retry.stamp_limiter(self._mbz)
            try:
                return self._opener.open(*args, **kwargs)
            except urllib.error.HTTPError as exc:
                self._last = exc
                if exc.code in _REFUSALS:
                    _log_refusal(exc, self._url, self._attempt)
                if exc.code != 503 or not self._retry_busy:
                    raise
                wait = self._busy_wait(exc)
                if wait is None:
                    # The next request must not follow this refusal at once.
                    mb_retry.stamp_limiter(self._mbz)
                    raise self._gave_up() from exc
            except Exception as exc:
                self._last = exc
                raise
            time.sleep(wait)

    def _busy_wait(self, exc: urllib.error.HTTPError) -> float | None:
        """Seconds to wait before asking again, or None to give up."""
        self._refusals += 1
        wait = mb_retry.next_wait(
            mb_retry.parse_retry_after(exc.headers.get("Retry-After")),
            self._refusals,
            floor=mb_retry.floor_s(self._mbz),
        )
        if wait is None or self._attempt >= self._limits.requests:
            return None
        ends = time.time() + wait + mb_retry.REQUEST_S
        if ends > self._started + self._limits.budget_s:
            return None
        if self._limits.deadline is not None and ends > self._limits.deadline:
            return None
        return wait

    def _check_limits(self) -> None:
        """Refuse a request the call may no longer send.

        musicbrainzngs comes back here after its own sleeps, knowing none of
        the limits. Time alone stops a call only once it has met a 503: one
        that never did keeps musicbrainzngs's eight tries.
        """
        now = time.time()
        limits = self._limits
        if (
            self._attempt >= limits.requests
            or (self._refusals and now > self._started + limits.budget_s)
            or (
                limits.deadline is not None
                and now + mb_retry.REQUEST_S > limits.deadline
            )
        ):
            raise self._gave_up()

    def _gave_up(self) -> Exception:
        # None of _safe_read's except clauses catch its own NetworkError, so
        # this ends the call. The cause is what _mb_call reads the status from.
        error: Exception = self._mbz.NetworkError(
            f"gave up after {self._attempt} requests in"
            f" {time.time() - self._started:.0f} s",
            self._last,
        )
        return error


def install() -> None:
    """Wrap this process's ``musicbrainzngs.musicbrainz._safe_read``, once."""
    import musicbrainzngs

    mbz = musicbrainzngs.musicbrainz
    original = mbz._safe_read
    if getattr(original, MARKER, False):
        return

    @functools.wraps(original)
    def _safe_read(
        opener: Any,
        req: Any,
        body: Any = None,
        max_retries: int = 8,
        retry_delay_delta: float = 2.0,
    ) -> Any:
        # One try means one: the harness's knob relies on it.
        ours = _Opener(opener, req.full_url, mbz, retry_busy=max_retries > 1)
        return original(ours, req, body, max_retries, retry_delay_delta)

    setattr(_safe_read, MARKER, True)
    mbz._safe_read = _safe_read
