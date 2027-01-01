"""When to ask a busy MusicBrainz again, and when to stop (KAMP-895).

MusicBrainz sheds load with a 503 that says ``Retry-After: 1``, and most
refusals are for everyone, not for us. musicbrainzngs ignores the header: it
waited 2, 4 ... 14 s, 8 times over, and ``tagger._mb_call`` repeated that 4
times, so a lookup slept far longer than asked and could cost 32 requests.

The policy is here; the loop that applies it is ``mb_http_log``'s opener,
the one place that sees every refusal's headers. Limits travel with the
call in a thread-local: the caller sets them with :func:`limited`, and the
broker client carries them to the process that really sends.
"""

from __future__ import annotations

import contextlib
import math
import random
import threading
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, Iterator

#: How long an import lookup keeps asking a busy server before its album is
#: held (the user's choice): refusals come in bursts, and 16 quick tries
#: would all land inside a 20 s one.
IMPORT_BUDGET_S = 90.0
#: The most requests one call sends once it has met a 503.
BUSY_REQUESTS = 20
#: The most requests one lookup sends, over every ``_mb_call`` attempt and
#: every kind of failure. It is what a failing key always could cost.
LOOKUP_REQUESTS = 32

#: A click: someone is waiting, and the Review API stops waiting after
#: ``review_api.FETCH_DEADLINE_S`` (20 s). Shorter, so the answer gets back.
CLICK_BUDGET_S = 18.0
CLICK_REQUESTS = 8

#: Ten times what MusicBrainz was seen to ask for; more is an outage.
MAX_RETRY_AFTER_S = 10.0
#: Room left for the request itself when deciding whether a retry fits.
REQUEST_S = 3.0
#: So clients refused together do not all come back together.
JITTER = 0.25
#: Retries at the asked-for pace before the wait starts doubling...
_STEADY_RETRIES = 4
#: ...and the longest it grows to.
_MAX_GROWN_WAIT_S = 8.0


@dataclass(frozen=True)
class RetryLimits:
    """What one call may spend. Picklable: it crosses to the broker.

    *budget_s* runs from when the call starts, so time in the broker's queue
    is not charged. *deadline* (``time.time()``) is absolute, for a caller
    that stops waiting whatever the queue does; nothing is sent past it.
    """

    requests: int
    budget_s: float
    deadline: float | None = None


def import_limits(already_sent: int = 0) -> RetryLimits:
    """One background call's limits, after *already_sent* of its lookup's."""
    left = max(1, LOOKUP_REQUESTS - already_sent)
    return RetryLimits(min(BUSY_REQUESTS, left), IMPORT_BUDGET_S)


def click_limits() -> RetryLimits:
    return RetryLimits(CLICK_REQUESTS, CLICK_BUDGET_S, time.time() + CLICK_BUDGET_S)


_local = threading.local()


def current() -> RetryLimits:
    """This thread's limits; a background call's unless :func:`limited`."""
    limits: RetryLimits | None = getattr(_local, "limits", None)
    return limits or import_limits()


@contextlib.contextmanager
def limited(limits: RetryLimits) -> Iterator[None]:
    """Apply *limits* to every MusicBrainz call this thread makes inside."""
    before = getattr(_local, "limits", None)
    _local.limits = limits
    try:
        yield
    finally:
        _local.limits = before


def parse_retry_after(value: str | None) -> float | None:
    """Seconds from now in a Retry-After header; None when there is none to
    read (absent or garbage)."""
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(str(value)).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


def _jitter() -> float:
    return random.uniform(0.0, JITTER)


def next_wait(retry_after: float | None, retry: int, *, floor: float) -> float | None:
    """Seconds before the *retry*-th retry (from 1); None to give up.

    The server's figure, never under *floor*. After a few refusals the wait
    doubles, so a long burst is ridden out without spending the requests.
    """
    if retry_after is not None and retry_after > MAX_RETRY_AFTER_S:
        return None
    spread = 1.0 + _jitter()
    asked = max(retry_after or 0.0, floor)
    grown = asked * 2.0 ** max(0, retry - _STEADY_RETRIES)
    # A server that asks for 9 s gets 9 s; only our own growth is capped.
    return max(asked * spread, min(_MAX_GROWN_WAIT_S, grown * spread))


def floor_s(mbz: Any) -> float:
    """musicbrainzngs's own spacing (1 s). A retry skips its limiter, so the
    wait has to keep to it; 0 when a test turned the limiter off."""
    if not mbz.do_rate_limit:
        return 0.0
    return float(mbz.limit_interval) / float(mbz.limit_requests)


def stamp_limiter(mbz: Any) -> None:
    """Tell musicbrainzngs's limiter that a request went out just now.

    It wraps the whole call and notes only when that began. After a call
    that retried for over a second it saw a full token, and let the next
    request go at once, straight after a 503. The lock is ours already: we
    are inside the limited call.
    """
    if mbz.do_rate_limit:
        limiter = mbz._mb_request
        limiter.last_call = time.time()
        limiter.remaining_requests = 0.0
