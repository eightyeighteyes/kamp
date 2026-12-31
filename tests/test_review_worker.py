"""KAMP-845: the Review API's spawn writer and its one-request fetch."""

from __future__ import annotations

import logging
import queue
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any, Callable, Iterator

import musicbrainzngs
import pytest

from kamp_core import curation_review as cr
from kamp_core.library import LibraryIndex, _read_tags
from kamp_daemon import review_worker, tagger
from kamp_daemon.review_worker import (
    _review_worker,
    fetch_release,
    write_accept_in_subprocess,
    write_undo_in_subprocess,
)
from tests.mb_stubs import raw_release
from tests.test_curation_review_apply import MBID, accept, held, proposal, release
from tests.test_curation_review_db import ids_by_path, scan, tagged_album

MakeAudio = Callable[[Path], Path]


@pytest.fixture
def album(tmp_path: Path, make_audio: MakeAudio) -> Iterator[Any]:
    root = tmp_path / "music"
    paths = tagged_album(root, make_audio)
    index = LibraryIndex(tmp_path / "library.db")
    scan(index, root)
    yield index, root, paths, ids_by_path(index, paths)
    index.close()


def test_a_spawned_accept_then_undo_round_trips(album: Any) -> None:
    index, _root, paths, _ids = album
    rid = held(album)
    out = accept(index, rid, release(), write=write_accept_in_subprocess)
    assert not isinstance(out, cr.ProposalCheck)
    results, status = out
    assert status == cr.RESOLVED
    assert all(r.reread is not None for r in results)
    t = _read_tags(paths[0])
    assert t is not None and t.album == "Real Album"
    undone = index.undo_review(rid, write=write_undo_in_subprocess)
    assert isinstance(undone, list)
    assert {r.status for r in undone} == {cr.UNDO_RESTORED}
    t = _read_tags(paths[0])
    assert t is not None and t.album == "Album"


def _inline(*args: Any) -> tuple[str, Any]:
    qs: list[queue.Queue[Any]] = [queue.Queue() for _ in range(3)]
    before = list(logging.getLogger().handlers)
    _review_worker(*args, *qs)
    assert logging.getLogger().handlers == before
    out: tuple[str, Any] = qs[2].get_nowait()
    return out


def test_the_inline_worker_reports_and_cleans_up(album: Any) -> None:
    index, _root, _paths, _ids = album
    rid = held(album)
    p = proposal(index, rid, release())
    plan = index.plan_apply(rid, release_mbid=MBID, hashes=p.hashes, writes=p.writes)
    assert isinstance(plan, cr.ApplyPlan)
    status, results = _inline("accept", plan)
    assert status == "ok" and {r.status for r in results} == {cr.ACCEPT_WRITTEN}
    index.finish_apply(rid, plan, results)
    status, message = _inline("bogus", plan)
    assert status == "error" and "bogus" in message
    status, message = _inline("undo", object())
    assert status == "error" and "AttributeError" in message


def test_a_failed_child_raises(album: Any) -> None:
    with pytest.raises(RuntimeError, match="Review accept failed"):
        write_accept_in_subprocess(object())  # type: ignore[arg-type]


# ---------------------------------------------------------------- the fetch


class _Count:
    """A transport that records every attempt and answers from *reply*."""

    def __init__(self, reply: Callable[[], Any]) -> None:
        self.calls = 0
        self.reply = reply

    def __call__(self, fn: Any, args: Any, kwargs: Any) -> Any:
        self.calls += 1
        assert fn is musicbrainzngs.get_release_by_id
        assert kwargs["includes"] == tagger._RELEASE_INCLUDES
        return self.reply()


@pytest.fixture
def transport() -> Iterator[Callable[[Callable[[], Any]], _Count]]:
    previous = tagger.get_mb_transport()

    def install(reply: Callable[[], Any]) -> _Count:
        counter = _Count(reply)
        tagger.set_mb_transport(counter)
        return counter

    yield install
    tagger.set_mb_transport(previous)


def _http(code: int, retry_after: str | None = None) -> Exception:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    cause = urllib.error.HTTPError("http://mb", code, "x", headers, None)
    return musicbrainzngs.WebServiceError(f"HTTP {code}", cause)


def test_a_503_sends_exactly_one_request_and_raises(transport: Any) -> None:
    def fail() -> Any:
        raise _http(503)

    counter = transport(fail)
    with pytest.raises(tagger.LookupUnavailableError):
        tagger.fetch_release_raw_once(MBID)
    assert counter.calls == 1
    counter = transport(fail)
    with pytest.raises(cr.ReleaseUnavailable) as info:
        fetch_release(MBID)
    assert counter.calls == 1
    assert info.value.retry_after is None


def test_a_visible_retry_after_is_passed_on(transport: Any) -> None:
    def fail() -> Any:
        raise _http(429, "42")

    transport(fail)
    with pytest.raises(cr.ReleaseUnavailable) as info:
        fetch_release(MBID)
    assert info.value.retry_after == 42.0


@pytest.mark.parametrize("code", [404, 400])
def test_a_missing_or_refused_release_is_not_found_with_one_request(
    transport: Any, code: int
) -> None:
    def fail() -> Any:
        raise _http(code)

    counter = transport(fail)
    with pytest.raises(cr.ReleaseNotFound):
        fetch_release(MBID)
    assert counter.calls == 1


def test_a_broker_protocol_error_is_unavailable(transport: Any) -> None:
    def fail() -> Any:
        raise RuntimeError("unexpected broker reply")

    transport(fail)
    with pytest.raises(cr.ReleaseUnavailable):
        fetch_release(MBID)


def test_a_found_release_returns_its_values_and_country(transport: Any) -> None:
    raw = raw_release(MBID, title="Got", artist="Band", media=[["A", "B"]])
    raw["country"] = "GB"
    counter = transport(lambda: {"release": raw})
    values, country = fetch_release(MBID)
    assert (values.mbid, values.title, values.track_count, country) == (
        MBID,
        "Got",
        2,
        "GB",
    )
    assert counter.calls == 1


def test_retry_after_reads_an_http_date() -> None:
    exc = _http(503, "Wed, 21 Oct 2015 07:28:00 GMT")
    assert review_worker._retry_after(exc) == 0.0
    assert review_worker._retry_after(_http(503, "soon")) is None
