"""The MusicBrainz broker's server and client, in process (KAMP-861).

``serve()`` runs on a thread here, against a loopback MusicBrainz
stand-in that records every request's path, User-Agent and start time, so
each test asserts exactly what reached "upstream". Only the spawn wrapper
(``_broker_main``) is left to tests/test_mb_broker_spawn.py.

Nothing here reaches musicbrainz.org: musicbrainzngs is pointed at the
stand-in for the test and restored afterwards.
"""

from __future__ import annotations

import contextlib
import dataclasses
import inspect
import logging
import multiprocessing.connection
import os
import pickle
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest.mock import patch
from urllib.parse import unquote_plus

import musicbrainzngs
import pytest

from kamp_daemon import mb_broker, mb_http_log, mb_retry, tagger
from kamp_daemon.mb_broker import (
    BrokerConfig,
    BrokerEndpoint,
    BrokerListener,
    BrokerTransport,
    Priority,
)
from scripts.harness.tagcompare.standin import Catalogue, StandInMusicBrainz
from tests.test_release_choice import ALBUM, ARTIST, TITLES, _mbid, _release

mbz: Any = musicbrainzngs.musicbrainz

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="AF_UNIX socket files (KAMP-281 for Windows ACLs)"
)

_RECORDING_XML = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<metadata xmlns="http://musicbrainz.org/ns/mmd-2.0#">'
    b'<recording id="00000000-0000-4000-8000-000000007001"><title>Alpha</title>'
    b"</recording></metadata>"
)


class StandIn:
    """A loopback MusicBrainz answering from a catalogue.

    ``log`` has ``(path, user_agent, start_time)`` for every request.
    ``gate`` holds any request whose decoded path contains ``gate_word``
    until it is set; ``slow_word`` requests sleep ``slow_s`` first.
    """

    def __init__(self, catalogue: Catalogue) -> None:
        self.answers = StandInMusicBrainz(catalogue)  # its respond() only
        self.log: list[tuple[str, str, float]] = []
        self.gate = threading.Event()
        self.gate_word = ""
        self.slow_word = ""
        self.slow_s = 0.0
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API
                path = unquote_plus(self.path)
                with outer._lock:
                    outer.log.append(
                        (path, self.headers.get("User-Agent", ""), time.time())
                    )
                if outer.gate_word and outer.gate_word in path:
                    outer.gate.wait(30)
                if outer.slow_word and outer.slow_word in path:
                    time.sleep(outer.slow_s)
                if re.fullmatch(r"/ws/2/recording/[0-9a-f-]{36}.*", path):
                    status, body = 200, _RECORDING_XML
                else:
                    status, body, _ = outer.answers.respond(self.path)
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/xml")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass  # the client timed out and left; nothing to answer

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        ).start()

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.server.server_address[1]}"

    def paths(self) -> list[str]:
        with self._lock:
            return [p for p, _, _ in self.log]

    def close(self) -> None:
        self.gate.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def standin() -> Iterator[StandIn]:
    s = StandIn(Catalogue.of([_release(n, "CD") for n in range(1, 4)]))
    yield s
    s.close()


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    mb_broker._health.reset()
    monkeypatch.setattr(mbz, "_useragent", "kamp-test/0 ( broker unit test )")
    monkeypatch.setattr(mbz, "_client", "kamp-test-0")
    # A safety net: a fallback in a test that forgot apply_config reaches a
    # dead loopback port, never musicbrainz.org.
    monkeypatch.setattr(mbz, "hostname", "127.0.0.1:9")
    monkeypatch.setattr(mbz, "https", False)
    before = tagger.get_mb_transport()
    yield
    tagger.set_mb_transport(before)
    mb_broker._health.reset()


def fast(standin: StandIn, **kw: Any) -> BrokerConfig:
    """Production config pointed at the stand-in, without the waits."""
    base: dict[str, Any] = dict(
        hostname=standin.host,
        use_https=False,
        rate_limit=False,
        retry_delay_s=0.0,
        handshake_timeout_s=2.0,
    )
    base.update(kw)
    return BrokerConfig(**base)


@contextlib.contextmanager
def broker(config: BrokerConfig) -> Iterator[BrokerEndpoint]:
    """An in-thread broker on a fresh endpoint; musicbrainzngs (shared by
    the broker's executor and any in-process fallback) points at *config*."""
    undo = mb_broker.apply_config(config)
    endpoint = BrokerEndpoint.create()
    listener = BrokerListener(endpoint)
    stop = threading.Event()
    thread = threading.Thread(
        target=mb_broker.serve, args=(listener, stop, config), daemon=True
    )
    thread.start()
    try:
        yield endpoint
    finally:
        stop.set()
        listener.wake()
        thread.join(timeout=5)
        listener.close()
        undo()
        if endpoint.directory:
            shutil.rmtree(endpoint.directory, ignore_errors=True)


def _wait(predicate: Callable[[], bool], timeout: float = 10.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition never held")


def _seqs(caplog: pytest.LogCaptureFixture, verb: str) -> list[int]:
    out = []
    for m in list(caplog.messages):
        hit = re.match(rf"mb-broker: {verb} seq=(\d+)", m)
        if hit:
            out.append(int(hit.group(1)))
    return out


def _fallback_warnings(caplog: pytest.LogCaptureFixture) -> int:
    return sum("broker unreachable" in m for m in list(caplog.messages))


def _get(mbid: str) -> tuple[Callable[..., Any], tuple[Any, ...], dict[str, Any]]:
    return (
        musicbrainzngs.get_release_by_id,
        (mbid,),
        {"includes": tagger._RELEASE_INCLUDES},
    )


@pytest.fixture
def debug_logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.DEBUG, logger="kamp_daemon.mb_broker")
    return caplog


# ------------------------------------------------------------------ round trip


class TestRoundTrip:
    def test_every_allowed_function_answers_as_in_process(
        self, standin: StandIn
    ) -> None:
        calls: list[tuple[Callable[..., Any], tuple[Any, ...], dict[str, Any]]] = [
            (
                musicbrainzngs.search_recordings,
                (),
                {
                    "recording": TITLES[0],
                    "artist": ARTIST,
                    "release": ALBUM,
                    "limit": 3,
                },
            ),
            (
                musicbrainzngs.search_releases,
                (),
                {"artist": ARTIST, "release": ALBUM, "limit": 5},
            ),
            _get(_mbid(1)),
            (musicbrainzngs.get_recording_by_id, (_mbid(7001),), {"includes": []}),
        ]
        assert {fn.__name__ for fn, _, _ in calls} == mb_broker.ALLOWED
        with broker(fast(standin)) as ep:
            transport = BrokerTransport(ep, Priority.BATCH, fast(standin))
            for fn, args, kwargs in calls:
                assert transport(fn, args, kwargs) == fn(*args, **kwargs)

    def test_the_broker_sends_the_agent_its_process_set(self, standin: StandIn) -> None:
        with broker(fast(standin)) as ep:
            BrokerTransport(ep, Priority.BATCH)(*_get(_mbid(1)))
        assert [ua for _, ua, _ in standin.log] == [mbz._useragent]


# ------------------------------------------------------------------ refusals


class TestRefusals:
    def test_the_client_sends_only_real_allowlisted_functions(
        self, standin: StandIn
    ) -> None:
        with broker(fast(standin)) as ep:
            transport = BrokerTransport(ep, Priority.BATCH)
            with pytest.raises(ValueError):
                transport(musicbrainzngs.browse_releases, (), {"artist": "x"})

            def closure(*a: Any, **k: Any) -> Any:  # what a spy would send
                return musicbrainzngs.get_release_by_id(*a, **k)

            closure.__name__ = "get_release_by_id"
            with pytest.raises(ValueError):
                transport(closure, (_mbid(1),), {})
        assert standin.log == []

    def test_the_server_never_calls_a_name_outside_the_allowlist(
        self, standin: StandIn
    ) -> None:
        with broker(fast(standin)) as ep:
            conn = mb_broker.connect(ep)
            limits = mb_retry.import_limits()
            conn.send(("call", 1, "browse_releases", (), {}, limits))
            assert conn.poll(5)
            assert conn.recv() == ("refused", "browse_releases")
            conn.close()
        assert standin.log == []


# ------------------------------------------------------------------ handshake


class TestHandshake:
    def test_a_wrong_key_is_refused_before_any_pickle_is_read(
        self, standin: StandIn
    ) -> None:
        recv = multiprocessing.connection._ConnectionBase.recv
        reads: list[Any] = []

        def spy(self: Any) -> Any:
            reads.append(self)
            return recv(self)

        with broker(fast(standin)) as ep:
            wrong = dataclasses.replace(ep, authkey=b"\x00" * 32)
            with patch.object(multiprocessing.connection._ConnectionBase, "recv", spy):
                with pytest.raises((EOFError, mb_broker.HandshakeError, OSError)):
                    mb_broker.connect(wrong, timeout=2)
                time.sleep(0.3)  # give the server's handler time to (not) read
        assert reads == []
        assert standin.log == []

    def test_bad_peers_do_not_stop_the_next_good_client(self, standin: StandIn) -> None:
        # Blocker 2: multiprocessing's handshake runs inside accept(), so one
        # silent peer used to wedge every caller.
        with broker(fast(standin, handshake_timeout_s=10.0)) as ep:
            silent = mb_broker._raw_connect(ep, 2)
            dropper = mb_broker._raw_connect(ep, 2)
            assert dropper.poll(2)
            dropper.recv_bytes(256)  # the challenge, then hang up mid-handshake
            dropper.close()
            with pytest.raises((EOFError, mb_broker.HandshakeError, OSError)):
                mb_broker.connect(dataclasses.replace(ep, authkey=b"x" * 32), 2)
            started = time.monotonic()
            result = BrokerTransport(ep, Priority.BATCH)(*_get(_mbid(1)))
            assert time.monotonic() - started < 1.0
            assert result["release"]["id"] == _mbid(1)
            silent.close()

    def test_the_default_handshake_timeout_is_five_seconds(self) -> None:
        assert BrokerConfig().handshake_timeout_s == 5.0

    def test_a_silent_listener_times_the_client_out_and_it_falls_back(
        self, standin: StandIn, caplog: pytest.LogCaptureFixture
    ) -> None:
        config = fast(standin, handshake_timeout_s=0.3)
        undo = mb_broker.apply_config(config)
        endpoint = BrokerEndpoint.create()
        listener = BrokerListener(endpoint)
        held: list[Any] = []
        stop = threading.Event()

        def accept_and_say_nothing() -> None:
            while not stop.is_set():
                conn = listener.accept()
                if conn is not None:
                    held.append(conn)

        thread = threading.Thread(target=accept_and_say_nothing, daemon=True)
        thread.start()
        try:
            started = time.monotonic()
            result = BrokerTransport(endpoint, Priority.BATCH, config)(*_get(_mbid(1)))
            assert time.monotonic() - started < 3.0
            assert result["release"]["id"] == _mbid(1)
            assert _fallback_warnings(caplog) == 1
            assert "TimeoutError" in caplog.text
        finally:
            stop.set()
            listener.wake()
            thread.join(5)
            listener.close()
            undo()
            shutil.rmtree(endpoint.directory, ignore_errors=True)


# ------------------------------------------------------------------ errors


class TestErrorsKeepTheirMeaning:
    def test_a_404_is_release_not_found(self, standin: StandIn) -> None:
        with broker(fast(standin)) as ep:
            tagger.set_mb_transport(BrokerTransport(ep, Priority.BATCH))
            with pytest.raises(tagger.ReleaseNotFoundError) as raised:
                tagger._mb_call(musicbrainzngs.get_release_by_id, _mbid(99))
        assert type(raised.value) is tagger.ReleaseNotFoundError
        assert len(standin.log) == 1

    def test_a_400_is_one_request_and_a_tagging_error(self, standin: StandIn) -> None:
        standin.answers.force_status = {"/ws/2/release/": 400}
        with broker(fast(standin)) as ep:
            tagger.set_mb_transport(BrokerTransport(ep, Priority.BATCH))
            with pytest.raises(tagger.TaggingError) as raised:
                tagger._mb_call(musicbrainzngs.get_release_by_id, _mbid(1))
        # The type survives the broker hop (KAMP-874).
        assert type(raised.value) is tagger.LookupRefusedError
        assert "HTTP 400" in str(raised.value)
        assert len(standin.log) == 1

    @pytest.mark.parametrize("limit", [20, 5])
    def test_a_persistent_503_is_one_call_within_its_limit(
        self, standin: StandIn, monkeypatch: pytest.MonkeyPatch, limit: int
    ) -> None:
        # KAMP-895: the caller's limit crosses to the broker, and _mb_call
        # does not repeat a call that already asked for as long as it may.
        monkeypatch.setattr(mb_retry, "BUSY_REQUESTS", limit)
        standin.answers.force_status = {"/ws/2/release/": 503}
        with broker(fast(standin)) as ep:
            tagger.set_mb_transport(BrokerTransport(ep, Priority.BATCH))
            with pytest.raises(tagger.LookupUnavailableError, match="busy"):
                tagger._mb_call(musicbrainzngs.get_release_by_id, _mbid(1))
        assert len(standin.log) == limit

    def test_a_pick_carries_its_own_limits_and_leaves_none_behind(
        self, standin: StandIn
    ) -> None:
        standin.answers.force_status = {"/ws/2/release/": 503}
        with broker(fast(standin)) as ep:
            tagger.set_mb_transport(BrokerTransport(ep, Priority.INTERACTIVE))
            with pytest.raises(tagger.LookupUnavailableError):
                tagger.fetch_release_raw_once(_mbid(1))
            assert len(standin.log) == mb_retry.CLICK_REQUESTS
            # The next call on the executor's thread is an import's again.
            with pytest.raises(tagger.LookupUnavailableError):
                tagger._mb_call(musicbrainzngs.get_release_by_id, _mbid(2))
        assert len(standin.log) == mb_retry.CLICK_REQUESTS + mb_retry.BUSY_REQUESTS

    def test_a_pick_whose_caller_stopped_waiting_is_never_sent(
        self, standin: StandIn
    ) -> None:
        # It sat behind an import in the queue until its time was up.
        late = dataclasses.replace(mb_retry.click_limits(), deadline=time.time())
        with broker(fast(standin)) as ep:
            with mb_retry.limited(late):
                with pytest.raises(musicbrainzngs.NetworkError, match="0 requests"):
                    BrokerTransport(ep, Priority.INTERACTIVE)(*_get(_mbid(1)))
        assert standin.log == []

    def test_a_lookup_counts_what_the_broker_sent(self, standin: StandIn) -> None:
        # 24 requests of 502s, then a busy server: the fourth attempt is
        # told that 8 of the lookup's 32 are left.
        def failing(path: str) -> tuple[int, bytes, Any]:
            if len(standin.log) <= 24:
                return 502, b"", None
            return 503, b"", None

        with patch.object(standin.answers, "respond", failing):
            with broker(fast(standin)) as ep:
                tagger.set_mb_transport(BrokerTransport(ep, Priority.BATCH))
                with patch("kamp_daemon.tagger.time.sleep"):
                    with pytest.raises(tagger.LookupUnavailableError):
                        tagger._mb_call(musicbrainzngs.get_release_by_id, _mbid(1))
        assert len(standin.log) == mb_retry.LOOKUP_REQUESTS == 32

    def test_a_persistent_502_still_costs_exactly_32_requests(
        self, standin: StandIn
    ) -> None:
        # KAMP-856's ceiling (4 _mb_call attempts x 8 musicbrainzngs tries)
        # holds through the broker; nothing is duplicated or added.
        standin.answers.force_status = {"/ws/2/release/": 502}
        with broker(fast(standin)) as ep:
            tagger.set_mb_transport(BrokerTransport(ep, Priority.BATCH))
            with patch("kamp_daemon.tagger.time.sleep"):
                with pytest.raises(tagger.TaggingError, match="after 3 retries"):
                    tagger._mb_call(musicbrainzngs.get_release_by_id, _mbid(1))
        assert len(standin.log) == 32

    def test_the_served_line_counts_the_attempts_it_made(
        self, standin: StandIn, debug_logs: pytest.LogCaptureFixture
    ) -> None:
        # KAMP-892: one call is not one request, and each call counts its own.
        respond = standin.answers.respond
        refusals = [503, 503]

        def flaky(path: str) -> tuple[int, bytes, Any]:
            if refusals:
                return refusals.pop(), b"", None
            answer: tuple[int, bytes, Any] = respond(path)
            return answer

        with patch.object(standin.answers, "respond", flaky):
            with broker(fast(standin)) as ep:
                transport = BrokerTransport(ep, Priority.BATCH)
                transport(*_get(_mbid(1)))
                transport(*_get(_mbid(1)))
                standin.answers.force_status = {"/ws/2/release/": 503}
                with pytest.raises(musicbrainzngs.NetworkError):
                    transport(*_get(_mbid(1)))
        served = [m for m in debug_logs.messages if m.startswith("mb-broker: served")]
        assert [m.rsplit(" ", 1)[-1] for m in served] == [
            "attempts=3",
            "attempts=1",
            "attempts=20",
        ]

    def test_a_non_musicbrainz_error_comes_back_as_an_error(
        self, standin: StandIn
    ) -> None:
        with broker(fast(standin)) as ep:
            transport = BrokerTransport(ep, Priority.BATCH)
            # musicbrainzngs validates includes before any request.
            with pytest.raises(musicbrainzngs.UsageError):
                transport(
                    musicbrainzngs.get_release_by_id, (_mbid(1),), {"includes": ["x"]}
                )
        assert standin.log == []


# ------------------------------------------------------------------ budget


class TestCallBudget:
    def test_call_budget_matches_the_formula(self) -> None:
        assert BrokerConfig().call_budget_s == 8 * 20 + 2.0 * 8 * 7 / 2 + 1 == 217
        assert BrokerConfig(inner_retries=1, socket_timeout_s=5).call_budget_s == 6

    def test_call_budget_covers_a_busy_server(self) -> None:
        # KAMP-895: with short timeouts the retry budget is the longer path:
        # 90 s busy, one last request timing out, and the back-off after it.
        quick = BrokerConfig(socket_timeout_s=1.0)
        assert quick.call_budget_s == 90 + 1 + 14 + 1

    def test_a_caller_that_hung_up_never_has_its_request_sent(
        self, standin: StandIn, debug_logs: pytest.LogCaptureFixture
    ) -> None:
        standin.gate_word = _mbid(1)
        with broker(fast(standin)) as ep:
            first = threading.Thread(
                target=BrokerTransport(ep, Priority.BATCH), args=_get(_mbid(1))
            )
            first.start()
            _wait(lambda: len(standin.log) == 1)
            conn = mb_broker.connect(ep)
            conn.send(
                (
                    "call",
                    1,
                    "get_release_by_id",
                    (_mbid(2),),
                    {},
                    mb_retry.import_limits(),
                )
            )
            _wait(lambda: 2 in _seqs(debug_logs, "enqueued"))
            conn.close()
            time.sleep(0.5)  # the handler polls every 0.2 s
            standin.gate.set()
            first.join(10)
            _wait(
                lambda: "mb-broker: skipped seq=2 reason=cancelled"
                in debug_logs.messages
            )
        assert not any(_mbid(2) in p for p in standin.paths())

    def test_a_slow_upstream_never_doubles_one_attempt(
        self, standin: StandIn, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The client waits the call's budget plus grace once it has said go,
        # and the call's own timeouts end it within the budget, so the client
        # never gives up while the broker's request is still in flight.
        config = fast(standin, inner_retries=1, socket_timeout_s=0.5)
        standin.slow_word = _mbid(1)
        standin.slow_s = 2.0
        with broker(config) as ep:
            transport = BrokerTransport(ep, Priority.BATCH, config)
            with pytest.raises(musicbrainzngs.NetworkError):
                transport(*_get(_mbid(1)))
            assert len(standin.log) == 1
            with pytest.raises(musicbrainzngs.NetworkError):
                transport(*_get(_mbid(1)))
            assert len(standin.log) == 2
        assert _fallback_warnings(caplog) == 0
        assert "did not answer" not in caplog.text


# ------------------------------------------------------------------ queue time


class TestQueueTime:
    def test_a_long_queue_costs_no_caller_anything(
        self,
        standin: StandIn,
        debug_logs: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # KAMP-893: 12 x 0.4 s queues the last caller for longer than both a
        # call's budget and the client's patience with silence.
        monkeypatch.setattr(mb_broker, "_REPLY_GRACE_S", 2.0)
        config = fast(standin, inner_retries=1, socket_timeout_s=2.0, heartbeat_s=0.2)
        standin.slow_word = "/ws/2/release/"
        standin.slow_s = 0.4
        # Several beats inside the queue, so only they keep the callers there.
        results: list[Any] = []
        errors: list[BaseException] = []

        def call() -> None:
            try:
                results.append(
                    tagger._mb_call(musicbrainzngs.get_release_by_id, _mbid(1))
                )
            except BaseException as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)

        with broker(config) as ep:
            tagger.set_mb_transport(BrokerTransport(ep, Priority.BATCH, config))
            threads = [threading.Thread(target=call) for _ in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(60)
        assert errors == []
        assert len(results) == 12
        assert len(standin.log) == 12
        assert len(_seqs(debug_logs, "served")) == 12
        assert _fallback_warnings(debug_logs) == 0
        assert "request failed" not in debug_logs.text


# ------------------------------------------------------------------ the go


def _raw_call(ep: BrokerEndpoint, mbid: str) -> Any:
    """A caller that has sent its request and says nothing more."""
    conn = mb_broker.connect(ep)
    conn.send(("call", 1, "get_release_by_id", (mbid,), {}, mb_retry.import_limits()))
    return conn


def _read(conn: Any) -> Any:
    """The next message that is not a heartbeat."""
    while True:
        assert conn.poll(5)
        message = conn.recv()
        if message != ("queued",):
            return message


@dataclasses.dataclass
class _FromPoll:
    """A dead Windows pipe raises from poll, not recv."""

    error: Exception


class _Scripted:
    """A connection that answers from a script; None is silence, an
    exception is raised."""

    def __init__(self, *script: Any) -> None:
        self.script = list(script)
        self.sent: list[Any] = []
        self.closed = False
        self.go_error: Exception | None = None

    def send(self, obj: Any) -> None:
        if obj == ("go",) and self.go_error:
            raise self.go_error
        self.sent.append(obj)

    def poll(self, timeout: float) -> bool:
        if self.script and isinstance(self.script[0], _FromPoll):
            raise self.script.pop(0).error
        return bool(self.script) and self.script[0] is not None

    def recv(self) -> Any:
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self) -> None:
        self.closed = True


def _through(
    conn: _Scripted, standin: StandIn
) -> tuple[Any, BaseException | None, int]:
    """One transport call over *conn*: (result, error, requests charged)."""
    result: Any = None
    error: BaseException | None = None
    undo = mb_broker.apply_config(fast(standin))
    try:
        with patch.object(mb_broker, "connect", return_value=conn):
            mb_http_log.reset_total()
            try:
                ep = BrokerEndpoint("unused", "AF_UNIX", b"")
                result = BrokerTransport(ep, Priority.BATCH)(*_get(_mbid(1)))
            except musicbrainzngs.NetworkError as exc:
                error = exc
    finally:
        undo()
    assert conn.closed
    return result, error, mb_http_log.total()


class TestNothingIsSentWithoutAGo:
    def test_a_caller_that_never_says_go_is_never_sent(
        self, standin: StandIn, debug_logs: pytest.LogCaptureFixture
    ) -> None:
        # A suspended caller: it may have given up, so nothing may go out.
        with broker(fast(standin, handshake_timeout_s=0.3)) as ep:
            conn = _raw_call(ep, _mbid(2))
            assert _read(conn) == ("started",)
            assert _read(conn) == ("dropped",)
            conn.close()
        assert standin.log == []
        assert "mb-broker: skipped seq=1 reason=unconfirmed" in debug_logs.messages

    def test_a_caller_that_hangs_up_on_its_turn_is_never_sent(
        self, standin: StandIn, debug_logs: pytest.LogCaptureFixture
    ) -> None:
        with broker(fast(standin, handshake_timeout_s=5.0)) as ep:
            conn = _raw_call(ep, _mbid(2))
            assert _read(conn) == ("started",)
            started = time.monotonic()
            conn.close()
            _wait(
                lambda: "mb-broker: skipped seq=1 reason=cancelled"
                in debug_logs.messages
            )
            # The executor is released at once, not after the go's timeout.
            assert time.monotonic() - started < 2.0
        assert standin.log == []

    def test_a_dropped_request_falls_back_and_costs_nothing(
        self, standin: StandIn
    ) -> None:
        conn = _Scripted(("started",), ("dropped",))
        result, error, charged = _through(conn, standin)
        assert error is None and result["release"]["id"] == _mbid(1)
        assert charged == 1 == len(standin.log)  # the fallback's own request

    @pytest.mark.parametrize(
        "failure", [EOFError(), OSError("reset"), _FromPoll(BrokenPipeError())]
    )
    def test_losing_the_broker_while_queued_costs_nothing(
        self, standin: StandIn, failure: Any
    ) -> None:
        # A supervisor restart ends every queued caller's connection at once;
        # charging each would hold albums that never sent a request.
        result, error, charged = _through(_Scripted(("queued",), failure), standin)
        assert error is None and result["release"]["id"] == _mbid(1)
        assert charged == 1 == len(standin.log)

    def test_a_request_that_cannot_be_sent_costs_nothing(
        self, standin: StandIn
    ) -> None:
        conn = _Scripted()
        with patch.object(conn, "send", side_effect=BrokenPipeError):
            result, error, charged = _through(conn, standin)
        assert error is None and result["release"]["id"] == _mbid(1)
        assert charged == 1

    def test_a_go_that_cannot_be_sent_costs_nothing(self, standin: StandIn) -> None:
        conn = _Scripted(("started",))
        conn.go_error = BrokenPipeError()
        result, error, charged = _through(conn, standin)
        assert error is None and result["release"]["id"] == _mbid(1)
        assert charged == 1

    def test_silence_while_queued_falls_back_and_marks_the_broker_unhealthy(
        self, standin: StandIn, caplog: pytest.LogCaptureFixture
    ) -> None:
        result, error, charged = _through(_Scripted(("queued",), None), standin)
        assert error is None and result["release"]["id"] == _mbid(1)
        assert charged == 1
        assert "did not answer" in caplog.text
        assert mb_broker._health.unhealthy_until > time.time()

    @pytest.mark.parametrize(
        ("end", "match"), [(None, "did not answer"), (EOFError(), "mid-call")]
    )
    def test_losing_the_broker_after_the_go_is_charged(
        self, standin: StandIn, end: Any, match: str
    ) -> None:
        # It may have sent the request, so it must not also run in process;
        # it can't say what it sent, so the lookup is charged the most
        # (KAMP-895).
        conn = _Scripted(("started",), end)
        _, error, charged = _through(conn, standin)
        assert error is not None and match in str(error)
        assert conn.sent[-1] == ("go",)
        assert charged == mb_retry.BUSY_REQUESTS
        assert standin.log == []

    def test_a_final_reply_needs_no_started_first(self, standin: StandIn) -> None:
        result, error, _ = _through(_Scripted(("ok", "answer")), standin)
        assert (result, error) == ("answer", None)
        assert standin.log == []


# ------------------------------------------------------------------ a stuck executor


def _dead(state: Any, stop: threading.Event) -> None:
    return


def _idle_forever(state: Any, stop: threading.Event) -> None:
    stop.wait(30)  # alive, never looks at its queue


class TestAStuckExecutor:
    """Queued callers must not wait on an executor that will not reach them."""

    def _gives_up(
        self,
        standin: StandIn,
        ep: BrokerEndpoint,
        config: BrokerConfig,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        started = time.monotonic()
        result = BrokerTransport(ep, Priority.BATCH, config)(*_get(_mbid(2)))
        assert time.monotonic() - started < 15.0
        assert result["release"]["id"] == _mbid(2)  # in process
        assert "did not answer" in caplog.text
        assert mb_broker._health.unhealthy_until > time.time()
        assert sum(_mbid(2) in p for p in standin.paths()) == 1

    @pytest.mark.parametrize("executor", [_dead, _idle_forever])
    def test_an_executor_that_takes_no_work(
        self,
        standin: StandIn,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
        executor: Callable[..., None],
    ) -> None:
        monkeypatch.setattr(mb_broker, "_REPLY_GRACE_S", 0.5)
        monkeypatch.setattr(mb_broker, "_executor", executor)
        config = fast(standin, heartbeat_s=0.1, stall_s=0.3)
        with broker(config) as ep:
            self._gives_up(standin, ep, config, caplog)
            pong = mb_broker.ping(ep, 2)
            assert pong is not None and pong[4] is False

    def test_a_call_that_never_ends(
        self,
        standin: StandIn,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(mb_broker, "_REPLY_GRACE_S", 0.5)
        # A budget of 2 s and a call held by the stand-in's gate past it.
        config = fast(
            standin,
            inner_retries=1,
            socket_timeout_s=1.0,
            heartbeat_s=0.1,
            stall_s=0.0,
        )
        release = threading.Event()

        def stuck(*args: Any, **kwargs: Any) -> Any:
            release.wait(30)
            return {}

        with broker(config) as ep:
            with patch.object(musicbrainzngs, "search_releases", stuck):
                # By hand, so its own timeout marks nothing in this process.
                first = mb_broker.connect(ep)
                limits = mb_retry.import_limits()
                first.send(("call", 1, "search_releases", (), {}, limits))
                assert _read(first) == ("started",)
                first.send(("go",))
                _wait(lambda: (mb_broker.ping(ep, 2) or (0, None))[1] is not None)
                self._gives_up(standin, ep, config, caplog)
                release.set()
                first.close()


class TestSupervisorWatchesTheExecutor:
    def test_a_pong_from_a_dead_executor_restarts_the_broker(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pong = ("pong", None, 3, None, False)
        monkeypatch.setattr(mb_broker, "ping", lambda *a: pong)
        alive, _keep = multiprocessing.Pipe(duplex=False)
        ep = BrokerEndpoint("unused", "AF_UNIX", b"")
        sup = mb_broker.BrokerSupervisor(ep, ping_interval_s=0.05)
        sup._proc = type("Proc", (), {"sentinel": alive, "exitcode": None})()
        assert sup._watch() == "its request thread stopped"


# ------------------------------------------------------------------ priority


class TestPriority:
    def test_the_picker_jumps_the_import_queue(
        self, standin: StandIn, debug_logs: pytest.LogCaptureFixture
    ) -> None:
        standin.gate_word = _mbid(1)
        with broker(fast(standin)) as ep:
            threads = []

            def call(priority: Priority, mbid: str, seq: int) -> None:
                t = threading.Thread(
                    target=BrokerTransport(ep, priority), args=_get(mbid)
                )
                t.start()
                threads.append(t)
                _wait(lambda: seq in _seqs(debug_logs, "enqueued"))

            call(Priority.BATCH, _mbid(1), 1)
            _wait(lambda: len(standin.log) == 1)  # batch 1 is running
            call(Priority.BATCH, _mbid(2), 2)
            call(Priority.BATCH, _mbid(3), 3)
            call(Priority.INTERACTIVE, _mbid(2), 4)
            standin.gate.set()
            for t in threads:
                t.join(10)
        assert _seqs(debug_logs, "served") == [1, 4, 2, 3]


# ------------------------------------------------------------------ fallback


class TestFallback:
    def _expect_fallback(
        self, endpoint: BrokerEndpoint, caplog: pytest.LogCaptureFixture
    ) -> None:
        result = BrokerTransport(endpoint, Priority.BATCH)(*_get(_mbid(1)))
        assert result["release"]["id"] == _mbid(1)
        assert _fallback_warnings(caplog) == 1

    @posix_only
    def test_a_refused_socket_falls_back(
        self, standin: StandIn, caplog: pytest.LogCaptureFixture
    ) -> None:
        undo = mb_broker.apply_config(fast(standin))
        ep = BrokerEndpoint.create()
        dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dead.bind(ep.address)
        dead.close()  # the file stays; nobody listens: ECONNREFUSED
        try:
            self._expect_fallback(ep, caplog)
            assert "ConnectionRefusedError" in caplog.text
        finally:
            undo()
            shutil.rmtree(ep.directory)

    def test_a_missing_endpoint_falls_back(
        self, standin: StandIn, caplog: pytest.LogCaptureFixture
    ) -> None:
        undo = mb_broker.apply_config(fast(standin))
        ep = BrokerEndpoint.create()
        try:
            self._expect_fallback(ep, caplog)
        finally:
            undo()
            if ep.directory:
                shutil.rmtree(ep.directory)

    @pytest.mark.parametrize("winerror", [231, 121])
    def test_windows_pipe_busy_and_semaphore_timeout_fall_back(
        self, standin: StandIn, caplog: pytest.LogCaptureFixture, winerror: int
    ) -> None:
        # PipeClient waits out ERROR_PIPE_BUSY for 20 s, then raises these.
        err = OSError(f"pipe error {winerror}")
        err.winerror = winerror  # type: ignore[attr-defined]
        with broker(fast(standin)) as ep:
            with patch.object(mb_broker, "_raw_connect", side_effect=err):
                self._expect_fallback(ep, caplog)

    def test_a_listener_that_hangs_up_falls_back(
        self, standin: StandIn, caplog: pytest.LogCaptureFixture
    ) -> None:
        undo = mb_broker.apply_config(fast(standin))
        ep = BrokerEndpoint.create()
        listener = BrokerListener(ep)
        stop = threading.Event()

        def accept_and_close() -> None:
            while not stop.is_set():
                conn = listener.accept()
                if conn is not None:
                    conn.close()

        thread = threading.Thread(target=accept_and_close, daemon=True)
        thread.start()
        try:
            self._expect_fallback(ep, caplog)
            # Why either: a peer that closes right after accept surfaces as EOFError
            # on POSIX but as BrokenPipeError (WinError 109) on a Windows named
            # pipe. Both mean "the listener hung up", which is what this pins.
            assert "EOFError" in caplog.text or "BrokenPipeError" in caplog.text
        finally:
            stop.set()
            listener.wake()
            thread.join(5)
            listener.close()
            undo()
            shutil.rmtree(ep.directory, ignore_errors=True)

    def test_an_unhealthy_broker_is_not_even_tried(
        self, standin: StandIn, caplog: pytest.LogCaptureFixture
    ) -> None:
        with broker(fast(standin)) as ep:
            mb_broker._health.unhealthy_until = time.time() + 30
            with patch.object(
                mb_broker, "_raw_connect", side_effect=AssertionError("tried")
            ):
                self._expect_fallback(ep, caplog)
        assert "marked unhealthy" in caplog.text

    def test_one_warning_per_outage_and_a_success_ends_it(
        self, standin: StandIn, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="kamp_daemon.mb_broker")
        with broker(fast(standin)) as ep:
            transport = BrokerTransport(ep, Priority.BATCH)
            with patch.object(mb_broker, "_raw_connect", side_effect=OSError("down")):
                transport(*_get(_mbid(1)))
                transport(*_get(_mbid(2)))
            assert _fallback_warnings(caplog) == 1
            transport(*_get(_mbid(1)))  # reaches the broker: outage over
            assert "broker reachable again" in caplog.text
            with patch.object(mb_broker, "_raw_connect", side_effect=OSError("down")):
                transport(*_get(_mbid(1)))
            assert _fallback_warnings(caplog) == 2


# ------------------------------------------------------------------ concurrency


class TestConcurrency:
    def test_sixteen_callers_at_once_are_all_served_by_the_broker(
        self, standin: StandIn, debug_logs: pytest.LogCaptureFixture
    ) -> None:
        # Review item 4: up to 4 workers plus the picker's threadpool connect
        # at once. Runs on the Windows CI job too, where it exercises pipes.
        results: list[Any] = []
        with broker(fast(standin)) as ep:
            transport = BrokerTransport(ep, Priority.BATCH)
            threads = [
                threading.Thread(
                    target=lambda m=n: results.append(
                        transport(*_get(_mbid(1 + m % 3)))
                    )
                )
                for n in range(16)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
        assert len(results) == 16
        assert _fallback_warnings(debug_logs) == 0
        assert len(_seqs(debug_logs, "served")) == 16
        assert len(standin.log) == 16


# ------------------------------------------------------------------ health


class TestPing:
    def test_a_ping_reports_the_executor_without_touching_it(
        self, standin: StandIn
    ) -> None:
        standin.gate_word = _mbid(1)
        with broker(fast(standin)) as ep:
            assert mb_broker.ping(ep, 2) == ("pong", None, 0, None, True)
            worker = threading.Thread(
                target=BrokerTransport(ep, Priority.BATCH), args=_get(_mbid(1))
            )
            worker.start()
            _wait(lambda: len(standin.log) == 1)
            pong = mb_broker.ping(ep, 2)
            assert pong is not None and pong[1] is not None  # busy since
            standin.gate.set()
            worker.join(10)
            pong = mb_broker.ping(ep, 2)
            assert pong is not None and pong[1] is None and pong[3] is not None

    def test_no_broker_is_no_pong(self) -> None:
        ep = BrokerEndpoint.create()
        try:
            assert mb_broker.ping(ep, 0.5) is None
        finally:
            if ep.directory:
                shutil.rmtree(ep.directory)


# ------------------------------------------------------------------ endpoint


class TestEndpoint:
    def test_it_pickles_and_never_shows_its_key(self) -> None:
        ep = BrokerEndpoint.create()
        try:
            assert pickle.loads(pickle.dumps(ep)) == ep
            assert ep.authkey.hex() not in repr(ep)
            assert len(ep.authkey) == 32
        finally:
            if ep.directory:
                shutil.rmtree(ep.directory)

    @posix_only
    def test_the_socket_path_fits_and_its_dir_is_private(self) -> None:
        ep = BrokerEndpoint.create()
        try:
            assert len(ep.address.encode()) < mb_broker.MAX_SOCKET_PATH
            assert os.stat(ep.directory).st_mode & 0o777 == 0o700
            assert Path(ep.address).parent == Path(ep.directory)
        finally:
            shutil.rmtree(ep.directory)

    @posix_only
    def test_a_stale_socket_left_by_a_kill_is_replaced(self, standin: StandIn) -> None:
        # Blocker 3: SocketListener binds without unlinking, so a restart on
        # the same path got EADDRINUSE after a SIGKILL.
        ep = BrokerEndpoint.create()
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(ep.address)
        stale.close()
        assert Path(ep.address).exists()
        try:
            listener = BrokerListener(ep)
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.connect(ep.address)
            probe.close()
            listener.close()
        finally:
            shutil.rmtree(ep.directory)

    @posix_only
    def test_a_file_that_is_not_a_socket_is_refused_not_removed(self) -> None:
        ep = BrokerEndpoint.create()
        Path(ep.address).write_text("not a socket")
        try:
            with pytest.raises(FileExistsError):
                BrokerListener(ep)
            assert Path(ep.address).read_text() == "not a socket"
        finally:
            shutil.rmtree(ep.directory)

    @posix_only
    def test_nothing_is_unlinked_outside_a_private_dir(self) -> None:
        ep = BrokerEndpoint.create()
        os.chmod(ep.directory, 0o755)
        try:
            with pytest.raises(PermissionError):
                mb_broker._unlink_stale_socket(ep)
            outside = dataclasses.replace(ep, address="/tmp/elsewhere/s")
            with pytest.raises(ValueError):
                mb_broker._unlink_stale_socket(outside)
        finally:
            shutil.rmtree(ep.directory)

    def test_the_musicbrainzngs_seam_is_pinned(self) -> None:
        # The broker wraps this private function to set its retry knobs; an
        # upgrade that changes it must fail here, not silently in production.
        params = inspect.signature(mbz._safe_read).parameters
        assert list(params) == [
            "opener",
            "req",
            "body",
            "max_retries",
            "retry_delay_delta",
        ]
        assert params["max_retries"].default == BrokerConfig().inner_retries
        assert params["retry_delay_delta"].default == BrokerConfig().retry_delay_s

    def test_apply_config_is_undone(self, standin: StandIn) -> None:
        before = (mbz.hostname, mbz.https, mbz.do_rate_limit, mbz._safe_read)
        undo = mb_broker.apply_config(fast(standin))
        assert mbz.hostname == standin.host and mbz.do_rate_limit is False
        undo()
        assert (mbz.hostname, mbz.https, mbz.do_rate_limit, mbz._safe_read) == before


@posix_only
class TestSweep:
    def test_only_dead_dirs_of_ours_are_removed(self) -> None:
        root = tempfile.mkdtemp(prefix="kmbtest-", dir=mb_broker._short_tmp())
        try:
            live = Path(root, "kmb-live")
            dead = Path(root, "kmb-dead")
            empty_old = Path(root, "kmb-empty")
            empty_new = Path(root, "kmb-fresh")
            other = Path(root, "not-ours")
            for d in (live, dead, empty_old, empty_new, other):
                d.mkdir()
            listening = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listening.bind(str(live / "s"))
            listening.listen(1)
            gone = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            gone.bind(str(dead / "s"))
            gone.close()
            old = time.time() - 3600
            os.utime(empty_old, (old, old))
            removed = mb_broker.sweep_stale_dirs(root)
            listening.close()
            assert sorted(Path(p).name for p in removed) == ["kmb-dead", "kmb-empty"]
            assert live.exists() and empty_new.exists() and other.exists()
        finally:
            shutil.rmtree(root)
