"""When a busy MusicBrainz is asked again, and when Kamp stops (KAMP-895).

Real musicbrainzngs (its ``_safe_read`` and its rate limiter) over a scripted
opener and a fake clock, so the waits are exact and nothing is slept. Nothing
here opens a socket.
"""

from __future__ import annotations

import inspect
import random
import socket
import types
import urllib.error
from email.message import Message
from typing import Any, Callable

import musicbrainzngs
import pytest

from kamp_core import review_api
from kamp_daemon import mb_http_log, mb_retry, tagger

mbz: Any = musicbrainzngs.musicbrainz

#: How long the fake server takes to answer.
LATENCY = 0.25


class Clock:
    """``time`` for musicbrainzngs and for Kamp's loop: one moment, moved
    only by sleeping and by the fake server."""

    def __init__(self) -> None:
        self.now = 1_800_000_000.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.sleeps.append(seconds)
        self.now += seconds


#: One scripted answer: a status, a status with Retry-After, or an exception.
Answer = int | tuple[int, str] | Exception


class Upstream:
    """The opener musicbrainzngs builds for each call. The last answer of the
    script repeats; an empty script answers 200."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.script: list[Answer] = []
        self.choose: Callable[[], Answer] | None = None
        self.sent: list[float] = []
        self.latency = LATENCY

    def open(self, req: Any, body: Any = None) -> Any:
        self.sent.append(self.clock.now)
        self.clock.now += self.latency
        answer: Answer = 200
        if self.choose is not None:
            answer = self.choose()
        elif self.script:
            answer = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(answer, Exception):
            raise answer
        status, retry_after = answer if isinstance(answer, tuple) else (answer, None)
        if status == 200:
            return types.SimpleNamespace(read=lambda: b"")
        headers = Message()
        if retry_after is not None:
            headers["Retry-After"] = retry_after
        raise urllib.error.HTTPError(req.full_url, status, "x", headers, None)

    def gaps(self) -> list[float]:
        return [b - a for a, b in zip(self.sent, self.sent[1:])]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock()
    for module in (mbz, mb_http_log, mb_retry, tagger):
        monkeypatch.setattr(module, "time", c)
    monkeypatch.setattr(mb_retry, "_jitter", lambda: 0.0)
    return c


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch, clock: Clock) -> Upstream:
    server = Upstream(clock)
    monkeypatch.setattr(mbz, "_useragent", "kamp-test/0 ( retry test )")
    monkeypatch.setattr(mbz, "_client", "kamp-test-0")
    monkeypatch.setattr(mbz, "hostname", "127.0.0.1:9")
    monkeypatch.setattr(mbz, "https", False)
    monkeypatch.setattr(mbz, "do_rate_limit", True)
    monkeypatch.setattr(mbz, "parser_fun", lambda _resp: {"release": {"id": "r"}})
    monkeypatch.setattr(mbz.compat, "build_opener", lambda *_h: server)
    monkeypatch.setattr(mbz._mb_request, "last_call", 0.0)
    monkeypatch.setattr(mbz._mb_request, "remaining_requests", None)
    monkeypatch.setattr(mbz, "_safe_read", inspect.unwrap(mbz._safe_read))
    mb_http_log.install()
    return server


def _get() -> Any:
    return musicbrainzngs.get_release_by_id("r1")


def _lookup() -> Any:
    return tagger._mb_call(musicbrainzngs.get_release_by_id, "r1")


class TestTheWait:
    @pytest.mark.parametrize(
        "header, wait",
        [
            ("1", 1.0),
            ("5", 5.0),
            ("10", 10.0),
            ("0", 1.0),  # never under musicbrainzngs's own 1 request/s
            ("-3", 1.0),
            (None, 1.0),
            ("soon", 1.0),
            ("nan", 1.0),
            ("inf", 1.0),
        ],
    )
    def test_a_503_is_retried_after_what_the_server_asked(
        self, header: str | None, wait: float, upstream: Upstream, clock: Clock
    ) -> None:
        upstream.script = [503 if header is None else (503, header), 200]
        _get()
        assert clock.sleeps == [wait]

    def test_an_http_date_is_read(self, upstream: Upstream, clock: Clock) -> None:
        clock.now = 1445412480.0 - LATENCY - 4  # 2015-10-21 07:28:00 GMT
        upstream.script = [(503, "Wed, 21 Oct 2015 07:28:00 GMT"), 200]
        _get()
        assert clock.sleeps == [4.0]

    def test_over_ten_seconds_gives_up_at_once(
        self, upstream: Upstream, clock: Clock
    ) -> None:
        upstream.script = [(503, "11")]
        with pytest.raises(musicbrainzngs.NetworkError) as raised:
            _get()
        assert raised.value.cause.code == 503
        assert len(upstream.sent) == 1 and clock.sleeps == []

    def test_the_wait_grows_after_four_retries_up_to_eight_seconds(
        self, clock: Clock
    ) -> None:
        waits = [mb_retry.next_wait(1.0, n, floor=1.0) for n in range(1, 10)]
        assert waits == [1, 1, 1, 1, 2, 4, 8, 8, 8]

    def test_a_longer_retry_after_is_not_cut_to_eight_seconds(
        self, clock: Clock
    ) -> None:
        assert mb_retry.next_wait(9.0, 7, floor=1.0) == 9.0

    def test_jitter_only_ever_adds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mb_retry, "_jitter", lambda: mb_retry.JITTER)
        assert mb_retry.next_wait(2.0, 1, floor=1.0) == 2.5
        assert mb_retry.next_wait(0.0, 1, floor=1.0) == 1.25
        assert mb_retry.next_wait(1.0, 9, floor=1.0) == 8.0  # still capped
        assert mb_retry.next_wait(10.0, 1, floor=1.0) == 12.5

    def test_the_real_jitter_is_up_to_a_quarter(self) -> None:
        drawn = [mb_retry._jitter() for _ in range(500)]
        assert 0.0 <= min(drawn) and max(drawn) <= mb_retry.JITTER == 0.25
        assert max(drawn) - min(drawn) > 0.1


class TestAnImportLookup:
    def test_a_busy_server_is_asked_for_about_ninety_seconds(
        self, upstream: Upstream, clock: Clock
    ) -> None:
        upstream.script = [(503, "1")]
        start = clock.now
        with pytest.raises(tagger.LookupUnavailableError, match="busy") as raised:
            _lookup()
        assert 75 <= clock.now - start <= 90
        assert len(upstream.sent) <= mb_retry.BUSY_REQUESTS
        # It is one run of retries, not one repeated four times.
        assert len(upstream.sent) == 1 + len(clock.sleeps)
        assert "503" in str(raised.value)

    def test_twenty_requests_is_the_most(
        self, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A budget that never ends, so only the ceiling can stop it.
        monkeypatch.setattr(mb_retry, "IMPORT_BUDGET_S", 1e9)
        upstream.script = [(503, "1")]
        with pytest.raises(tagger.LookupUnavailableError):
            _lookup()
        assert len(upstream.sent) == mb_retry.BUSY_REQUESTS == 20

    def test_no_retry_starts_that_cannot_finish_in_the_budget(
        self, upstream: Upstream, clock: Clock
    ) -> None:
        upstream.script = [(503, "10")]
        start = clock.now
        with pytest.raises(tagger.LookupUnavailableError):
            _lookup()
        last = upstream.sent[-1] - start
        assert last + mb_retry.REQUEST_S <= mb_retry.IMPORT_BUDGET_S
        assert last + 10 + LATENCY + mb_retry.REQUEST_S > mb_retry.IMPORT_BUDGET_S

    def test_a_503_then_an_answer_is_an_answer(self, upstream: Upstream) -> None:
        upstream.script = [(503, "1"), (503, "1"), 200]
        assert _lookup() == {"release": {"id": "r"}}
        assert len(upstream.sent) == 3

    def test_most_lookups_survive_three_refusals_in_four(
        self, upstream: Upstream
    ) -> None:
        rng = random.Random(895)
        upstream.choose = lambda: (503, "1") if rng.random() < 0.75 else 200
        failed = 0
        for _ in range(300):
            before = len(upstream.sent)
            try:
                _lookup()
            except tagger.LookupUnavailableError:
                failed += 1
            assert len(upstream.sent) - before <= mb_retry.BUSY_REQUESTS
        # 0.75 ** 16 is 1%; the eight tries of a click would fail 10%.
        assert failed <= 9
        assert min(upstream.gaps()) >= 0.99


class TestMixedFailures:
    def test_other_failures_cost_what_they_did(
        self, upstream: Upstream, clock: Clock
    ) -> None:
        for answer in (500, 502, socket.timeout("slow")):
            upstream.sent.clear()
            clock.sleeps.clear()
            upstream.script = [answer]
            with pytest.raises(musicbrainzngs.NetworkError) as raised:
                _get()
            assert raised.value.message == "retried 8 times"
            assert len(upstream.sent) == 8
            assert clock.sleeps[-7:] == [2.0, 4.0, 6.0, 8.0, 10.0, 12.0, 14.0]

    @pytest.mark.parametrize("status", [400, 401, 404])
    def test_a_final_answer_is_one_request(
        self, status: int, upstream: Upstream
    ) -> None:
        upstream.script = [status]
        with pytest.raises(musicbrainzngs.WebServiceError):
            _get()
        assert len(upstream.sent) == 1

    def test_a_404_after_a_503_is_still_not_found(self, upstream: Upstream) -> None:
        upstream.script = [(503, "1"), 404]
        with pytest.raises(tagger.ReleaseNotFoundError):
            _lookup()

    @pytest.mark.parametrize("seed", range(40))
    def test_no_mix_costs_more_than_32_requests(
        self, seed: int, upstream: Upstream, clock: Clock
    ) -> None:
        rng = random.Random(seed)
        busy_share = rng.random()

        def choose() -> Answer:
            return (503, "0") if rng.random() < busy_share else 502

        upstream.choose = choose
        with pytest.raises(tagger.LookupUnavailableError):
            _lookup()
        assert len(upstream.sent) <= mb_retry.LOOKUP_REQUESTS == 32

    def test_502s_then_a_busy_server_stay_within_32(self, upstream: Upstream) -> None:
        # The review's case: three calls of eight 502s, then only 503s. Each
        # layer's own limit would have let this reach 44.
        upstream.script = [*([502] * 24), (503, "1")]
        with pytest.raises(tagger.LookupUnavailableError):
            _lookup()
        assert len(upstream.sent) == 32

    def test_other_failures_end_with_the_budget_once_it_was_busy(
        self, upstream: Upstream, clock: Clock
    ) -> None:
        # The broker's client waits for one bounded call; a 503 run that
        # turns into timeouts must not add eight more of them on top.
        upstream.script = [*([(503, "10")] * 7), socket.timeout("slow")]
        upstream.latency = 2.0
        start = clock.now
        with pytest.raises(musicbrainzngs.NetworkError) as raised:
            _get()
        assert isinstance(raised.value.cause, socket.timeout)
        assert clock.now - start <= mb_retry.IMPORT_BUDGET_S + 14

    def test_one_try_means_one_try(self, upstream: Upstream) -> None:
        # The harness's knob (inner_retries=1): a 503 isn't retried either.
        upstream.script = [(503, "1")]
        with pytest.raises(musicbrainzngs.NetworkError):
            mbz._safe_read(upstream, types.SimpleNamespace(full_url="u"), None, 1)
        assert len(upstream.sent) == 1


class TestAClick:
    def _pick(self) -> None:
        with pytest.raises(tagger.LookupUnavailableError):
            tagger.fetch_release_raw_once("r1")

    @pytest.mark.parametrize("retry_after", ["0", "1", "3", "10", "30"])
    def test_a_refused_pick_ends_inside_the_deadline(
        self, retry_after: str, upstream: Upstream, clock: Clock
    ) -> None:
        upstream.script = [(503, retry_after)]
        start = clock.now
        self._pick()
        assert clock.now - start < review_api.FETCH_DEADLINE_S
        assert upstream.sent[-1] + mb_retry.REQUEST_S <= start + 20
        assert len(upstream.sent) <= mb_retry.CLICK_REQUESTS == 8

    def test_eight_requests_is_the_most(
        self, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(mb_retry, "CLICK_BUDGET_S", 1e9)
        upstream.script = [(503, "1")]
        self._pick()
        assert len(upstream.sent) == 8

    def test_a_pick_that_waited_too_long_sends_nothing(
        self, upstream: Upstream, clock: Clock
    ) -> None:
        # Behind an import's retries in the broker's queue, its caller has
        # stopped waiting by the time it gets its turn.
        limits = mb_retry.click_limits()
        clock.now += 19
        with mb_retry.limited(limits):
            with pytest.raises(musicbrainzngs.NetworkError):
                _get()
        assert upstream.sent == []

    def test_other_failures_send_nothing_after_the_deadline(
        self, upstream: Upstream, clock: Clock
    ) -> None:
        upstream.script = [502]
        start = clock.now
        self._pick()
        assert upstream.sent[-1] < start + review_api.FETCH_DEADLINE_S

    def test_the_click_ends_before_the_api_stops_waiting(self) -> None:
        assert mb_retry.CLICK_BUDGET_S < review_api.FETCH_DEADLINE_S

    def test_the_limits_do_not_outlive_the_pick(self, upstream: Upstream) -> None:
        upstream.script = [(503, "30")]
        self._pick()
        assert mb_retry.current() == mb_retry.import_limits()


class TestSpacing:
    """Retries run inside one limiter call, which was stamped when it began:
    a call that took over a second left a full token, and the next queued
    request went out at once, straight after a 503 (the review's blocker)."""

    def test_the_request_after_a_retried_call_is_spaced(
        self, upstream: Upstream
    ) -> None:
        upstream.script = [(503, "1"), 200, (503, "1"), 200, 200]
        for _ in range(3):
            _get()
        assert len(upstream.sent) == 5
        assert min(upstream.gaps()) >= 0.99

    def test_so_is_the_request_after_giving_up(
        self, upstream: Upstream, clock: Clock
    ) -> None:
        upstream.script = [(503, "1"), (503, "30"), 200]
        upstream.latency = 1.5  # slower than the limit: the start alone is stale
        with pytest.raises(musicbrainzngs.NetworkError):
            _get()
        gave_up = clock.now
        _get()
        assert upstream.sent[-1] - gave_up >= 0.99

    def test_the_limiter_is_left_alone_when_it_is_off(
        self, upstream: Upstream, clock: Clock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(mbz, "do_rate_limit", False)
        upstream.script = [503, 200]
        _get()
        assert clock.sleeps == [0.0]
        assert mbz._mb_request.remaining_requests is None

    def test_musicbrainzngs_still_has_the_limiter_we_stamp(self) -> None:
        # Private attributes: an upgrade that renames them fails here.
        assert hasattr(mbz._mb_request, "last_call")
        assert hasattr(mbz._mb_request, "remaining_requests")
        assert (mbz.limit_interval, mbz.limit_requests) == (1.0, 1)
