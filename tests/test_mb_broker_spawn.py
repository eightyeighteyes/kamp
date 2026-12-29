"""The broker as a real spawn process, and its supervisor (KAMP-861).

Kept to a few tests: each starts real interpreters. Everything else about
the broker runs in process (tests/test_mb_broker.py). The broker and every
client process point musicbrainzngs at a loopback stand-in; nothing here
can reach musicbrainz.org.
"""

from __future__ import annotations

import logging
import multiprocessing
import os
import time
from typing import Any, Iterator

import musicbrainzngs
import pytest

from kamp_daemon import mb_broker, mb_identity
from kamp_daemon.mb_broker import (
    BrokerConfig,
    BrokerEndpoint,
    BrokerSupervisor,
    BrokerTransport,
    Priority,
)
from tests.test_mb_broker import StandIn, _fallback_warnings, _get, _wait, fast
from tests.test_mb_broker import _clean_state  # noqa: F401 - autouse fixture
from tests.test_mb_broker import standin  # noqa: F401 - fixture
from tests.test_release_choice import _mbid


@pytest.fixture
def supervised(standin: StandIn) -> Iterator[Any]:  # noqa: F811
    started: list[BrokerSupervisor] = []
    undo: list[Any] = []

    def start(config: BrokerConfig | None = None, **kw: Any) -> BrokerSupervisor:
        config = config or fast(standin)
        # The in-process fallback must reach the stand-in too.
        undo.append(mb_broker.apply_config(config))
        kw.setdefault("ping_interval_s", 0.2)
        kw.setdefault("backoff_initial_s", 0.1)
        sup = BrokerSupervisor(BrokerEndpoint.create(), config, **kw)
        started.append(sup)
        sup.start()
        return sup

    yield start
    for sup in started:
        sup.stop()
    for u in reversed(undo):
        u()


def _client_process(
    endpoint: BrokerEndpoint, config: BrokerConfig, calls: int, out: Any
) -> None:
    """A pipeline-worker-like client in its own interpreter."""
    mb_broker.apply_config(config)  # so even a fallback hits the stand-in
    mb_identity.apply_user_agent()
    transport = BrokerTransport(endpoint, Priority.BATCH, config)
    for n in range(calls):
        transport(*_get(_mbid(1 + n % 3)))
    out.put(os.getpid())


class TestTheRealBroker:
    def test_it_sends_the_product_user_agent(
        self, standin: StandIn, supervised: Any  # noqa: F811
    ) -> None:
        sup = supervised()
        assert sup.started.wait(30)
        BrokerTransport(sup.endpoint, Priority.BATCH)(*_get(_mbid(1)))
        assert [ua for _, ua, _ in standin.log] == [mb_identity.user_agent()]

    def test_two_client_processes_share_one_limiter(
        self, standin: StandIn, supervised: Any  # noqa: F811
    ) -> None:
        # Before KAMP-861 each worker had its own 1 req/s limiter, so two
        # workers sent two requests a second.
        config = fast(standin, rate_limit=True)
        sup = supervised(config)
        assert sup.started.wait(30)
        ctx = multiprocessing.get_context("spawn")
        out = ctx.Queue()
        procs = [
            ctx.Process(target=_client_process, args=(sup.endpoint, config, 3, out))
            for _ in range(2)
        ]
        for p in procs:
            p.start()
        for p in procs:
            p.join(60)
            assert p.exitcode == 0
        starts = sorted(t for _, _, t in standin.log)
        assert len(starts) == 6
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        assert min(gaps) >= 0.95, gaps


class TestSupervisor:
    def test_a_killed_broker_restarts_on_the_same_endpoint(
        self,
        standin: StandIn,  # noqa: F811
        supervised: Any,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="kamp_daemon.mb_broker")
        sup = supervised()
        assert sup.started.wait(30)
        first = sup.pid
        sup._proc.kill()
        _wait(lambda: len(sup.ready_pids) == 2, timeout=30)
        assert sup.ready_pids[1] != first
        assert sup.restarts == 1
        assert "MusicBrainz broker exited code=" in caplog.text
        # A fresh log queue per generation (review item 10).
        assert len(sup.log_queues) == 2
        assert sup.log_queues[0] is not sup.log_queues[1]
        served_before = caplog.text.count("mb-broker: served")
        BrokerTransport(sup.endpoint, Priority.BATCH)(*_get(_mbid(1)))
        # Served by the new broker (its log arrives over the new queue), not
        # by a fallback.
        _wait(lambda: caplog.text.count("mb-broker: served") == served_before + 1)
        assert _fallback_warnings(caplog) == 0

    def test_a_death_is_noticed_at_once_not_at_the_next_ping(
        self,
        standin: StandIn,  # noqa: F811
        supervised: Any,
    ) -> None:
        # The broker harness (B4) found a 5 s ping interval meant up to 5 s
        # of every worker in fallback after a crash. The supervisor waits on
        # the process sentinel instead.
        sup = supervised(ping_interval_s=30.0)
        assert sup.started.wait(30)
        sup._proc.kill()
        killed = time.monotonic()
        _wait(lambda: len(sup.ready_pids) == 2, timeout=25)
        assert time.monotonic() - killed < 10

    def test_a_broker_that_stops_answering_pings_is_restarted(
        self,
        standin: StandIn,  # noqa: F811
        supervised: Any,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Alive but wedged: every handler stalls before the handshake, so
        # is_alive() is True and every ping times out.
        config = fast(standin, stall_handler_s=30.0, handshake_timeout_s=0.3)
        sup = supervised(config)
        assert sup.started.wait(30)
        _wait(lambda: sup.restarts >= 1, timeout=30)
        assert "MusicBrainz broker unhealthy (missed 2 health pings)" in caplog.text

    def test_stop_kills_the_broker_and_removes_its_directory(
        self, standin: StandIn, supervised: Any  # noqa: F811
    ) -> None:
        sup = supervised()
        assert sup.started.wait(30)
        proc = sup._proc
        sup.stop()
        assert not proc.is_alive()
        if sup.endpoint.directory:
            assert not os.path.exists(sup.endpoint.directory)

    def test_a_broker_that_never_gets_ready_is_reported(
        self,
        standin: StandIn,  # noqa: F811
        supervised: Any,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        sup = supervised(ready_timeout_s=0.0)
        _wait(lambda: "not ready after" in caplog.text, timeout=30)
        assert not sup.started.is_set()


def test_the_daemon_wiring_falls_back_until_the_broker_is_up(
    standin: StandIn,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    """start_for_daemon installs the transport and the workers' endpoint at
    once; calls before the broker is ready fall back, later ones use it."""
    from kamp_daemon import pipeline, tagger

    caplog.set_level(logging.DEBUG, logger="kamp_daemon.mb_broker")
    config = fast(standin)
    undo = mb_broker.apply_config(config)
    sup = None
    try:
        sup = mb_broker.start_for_daemon(config, ping_interval_s=0.2)
        assert sup is not None
        transport = tagger.get_mb_transport()
        assert isinstance(transport, BrokerTransport)
        assert transport.priority is Priority.INTERACTIVE
        assert pipeline._mb_endpoint == sup.endpoint
        # Not ready yet (a spawn takes a moment): this one falls back.
        tagger._mb_call(musicbrainzngs.get_release_by_id, _mbid(1))
        assert _fallback_warnings(caplog) == 1
        assert sup.started.wait(30)
        tagger._mb_call(musicbrainzngs.get_release_by_id, _mbid(2))
        _wait(lambda: "mb-broker: served" in caplog.text)
        assert "broker reachable again" in caplog.text
    finally:
        if sup is not None:
            sup.stop()
        pipeline.set_mb_endpoint(None)
        undo()


def test_the_daemon_wiring_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from kamp_daemon import tagger

    before = tagger.get_mb_transport()

    def no_tmp() -> BrokerEndpoint:
        raise OSError("no writable temp dir")

    monkeypatch.setattr(BrokerEndpoint, "create", staticmethod(no_tmp))
    assert mb_broker.start_for_daemon() is None
    assert tagger.get_mb_transport() is before


def test_ready_timing_is_bounded() -> None:
    # The daemon never blocks on the broker: start() returns at once.
    # A dead loopback host: this broker is never asked anything.
    config = BrokerConfig(hostname="127.0.0.1:9", use_https=False)
    sup = BrokerSupervisor(BrokerEndpoint.create(), config)
    t0 = time.monotonic()
    sup.start()
    try:
        assert time.monotonic() - t0 < 0.5
    finally:
        sup.stop()
