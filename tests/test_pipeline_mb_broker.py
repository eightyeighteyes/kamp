"""Pipeline workers and the MusicBrainz broker (KAMP-861).

The daemon sets the broker's endpoint once (``pipeline.set_mb_endpoint``);
``run_in_subprocess`` hands it to each worker as a spawn argument, and the
worker installs ``BrokerTransport(BATCH)`` for its run and restores the
previous transport afterwards, so an inline worker in a test leaves no
state behind. CLI paths without a daemon keep the in-process client.
"""

from __future__ import annotations

import queue
import shutil
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

import pytest

from kamp_daemon import pipeline, tagger
from kamp_daemon.mb_broker import BrokerEndpoint, BrokerTransport, Priority
from tests.test_pipeline_subprocess import _inline_worker, _make_config


@pytest.fixture(autouse=True)
def offline() -> Iterator[None]:
    # tests/CLAUDE.md (KAMP-836): a pipeline test must never reach the real
    # lookup; fail loudly instead.
    def no_network(*_a: object, **_k: object) -> None:
        raise AssertionError("a test reached MusicBrainz")

    with patch("kamp_daemon.tagger._mb_call", no_network):
        yield


@pytest.fixture
def endpoint() -> Iterator[BrokerEndpoint]:
    ep = BrokerEndpoint.create()
    yield ep
    pipeline.set_mb_endpoint(None)
    if ep.directory:
        shutil.rmtree(ep.directory, ignore_errors=True)


def _queues() -> tuple[Any, Any, Any]:
    return queue.Queue(), queue.Queue(), queue.Queue()


class TestTheEndpointReachesTheWorker:
    def test_run_in_subprocess_passes_the_daemon_endpoint(
        self, tmp_path: Path, endpoint: BrokerEndpoint
    ) -> None:
        pipeline.set_mb_endpoint(endpoint)
        seen: list[tuple[Any, ...]] = []

        def capture(target: Any, args: tuple[Any, ...]) -> Any:
            seen.append(args)
            return _inline_worker(target, args)

        with (
            patch("kamp_daemon.pipeline._spawn_worker", side_effect=capture),
            patch("kamp_daemon.pipeline_impl.run"),
        ):
            pipeline.run_in_subprocess(tmp_path / "album", _make_config(tmp_path))
        assert seen[0][2] == endpoint

    def test_without_a_daemon_no_endpoint_is_passed(self, tmp_path: Path) -> None:
        seen: list[tuple[Any, ...]] = []

        def capture(target: Any, args: tuple[Any, ...]) -> Any:
            seen.append(args)
            return _inline_worker(target, args)

        with (
            patch("kamp_daemon.pipeline._spawn_worker", side_effect=capture),
            patch("kamp_daemon.pipeline_impl.run"),
        ):
            pipeline.run_in_subprocess(tmp_path / "album", _make_config(tmp_path))
        assert seen[0][2] is None


class TestTheWorkerInstallsTheBrokerForItsRun:
    def _run_worker(
        self, tmp_path: Path, ep: BrokerEndpoint | None, *, fail: bool = False
    ) -> tuple[Any, Any]:
        during: list[Any] = []

        def run(*_a: Any, **_k: Any) -> None:
            during.append(tagger.get_mb_transport())
            if fail:
                raise RuntimeError("import failed")

        stage_q, log_q, result_q = _queues()
        with patch("kamp_daemon.pipeline_impl.run", run):
            pipeline._pipeline_worker(
                tmp_path, _make_config(tmp_path), ep, stage_q, log_q, result_q
            )
        return during[0], result_q.get_nowait()

    def test_a_worker_with_an_endpoint_uses_the_broker_as_batch(
        self, tmp_path: Path, endpoint: BrokerEndpoint
    ) -> None:
        before = tagger.get_mb_transport()
        transport, result = self._run_worker(tmp_path, endpoint)
        assert isinstance(transport, BrokerTransport)
        assert transport.priority is Priority.BATCH
        assert transport.endpoint == endpoint
        assert result == ("ok", None)
        assert tagger.get_mb_transport() is before  # restored after success

    def test_the_transport_is_restored_when_the_run_raises(
        self, tmp_path: Path, endpoint: BrokerEndpoint
    ) -> None:
        before = tagger.get_mb_transport()
        transport, result = self._run_worker(tmp_path, endpoint, fail=True)
        assert isinstance(transport, BrokerTransport)
        assert result == ("error", "import failed")
        assert tagger.get_mb_transport() is before

    def test_a_worker_without_an_endpoint_stays_in_process(
        self, tmp_path: Path
    ) -> None:
        before = tagger.get_mb_transport()
        transport, _ = self._run_worker(tmp_path, None)
        assert transport is before
        assert not isinstance(transport, BrokerTransport)


@pytest.mark.parametrize("notify_type", ["artwork", "move"])
def test_test_notify_makes_no_musicbrainz_request(notify_type: str) -> None:
    # Its fixture files carry an MBID, so the pipeline takes the all-tagged
    # skip; the autouse fixture fails the test on any _mb_call.
    from kamp_daemon import __main__ as cli

    with (
        patch("kamp_daemon.__main__.platform.system", return_value="Darwin"),
        patch("kamp_daemon.pipeline._spawn_worker", side_effect=_inline_worker),
        patch("musicbrainzngs.set_useragent"),
        patch("kamp_daemon.pipeline_impl._fetch_and_embed_via_extension"),
    ):
        cli._cmd_test_notify(notify_type)
