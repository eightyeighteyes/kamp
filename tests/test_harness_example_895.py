"""KAMP-895: the busy-MusicBrainz harness stays able to fail.

A ``--controls`` run is eight trees in real time, so it is a manual step
(scripts/harness/README.md). This pins what keeps it meaningful: each
mutant's edit still matches exactly once, every check is some tree's target
or is named as never failing, and the pure checks tell good from bad.
"""

from __future__ import annotations

import urllib.error
import urllib.request
from pathlib import Path

import pytest

from kamp_core import review_api
from kamp_daemon.mb_broker import BrokerConfig
from scripts.harness.examples import kamp895_busy_retries as k895
from scripts.harness.isolation import REPO_ROOT
from scripts.harness.tagcompare.mbcache import (
    CacheRequest,
    CacheServer,
    MusicBrainzCache,
)


def _requests(*ats: float, status: int = 503, path: str = "/x") -> list[CacheRequest]:
    return [CacheRequest(path, "ua", status=status, at=at) for at in ats]


def _run(requests: list[CacheRequest], start: float, end: float) -> k895.Run:
    return k895.Run(requests, [{"start": start, "end": end, "error": "busy"}])


def test_each_mutant_edit_matches_exactly_once() -> None:
    for label, edits in k895.MUTANTS.items():
        for path, old, new in edits:
            text = (REPO_ROOT / path).read_text(encoding="utf-8")
            assert text.count(old) == 1 and old != new, (label, old[:60])


def test_every_check_but_the_two_survival_ones_has_a_control() -> None:
    assert k895.EXPECTED_FAILURES["branch"] == set()
    assert set(k895.EXPECTED_FAILURES) == {
        "branch",
        k895.BEFORE_TREE,
        *k895.MUTANTS,
    }
    targeted = {n for names in k895.EXPECTED_FAILURES.values() for n in names}
    # L4 and D1 guard against holding more albums, which no tree here does.
    assert set(k895.CHECKS) - targeted == {k895.L4, k895.D1}


def test_the_deadline_is_the_api_s() -> None:
    assert k895.CLICK_DEADLINE_S == review_api.FETCH_DEADLINE_S


def test_waits_must_follow_what_was_asked() -> None:
    good = _run(_requests(0, 5.5) + _requests(11.5, status=200), 0, 12)
    assert k895.check_waits("L1", good, 2, 5.0, 7.25).passed
    early = _run(_requests(0, 2) + _requests(6, status=200), 0, 6)
    assert not k895.check_waits("L1", early, 2, 5.0, 7.25).passed
    unrefused = _run(_requests(0, 5.5, 11, status=200), 0, 12)
    assert not k895.check_waits("L1", unrefused, 2, 5.0, 7.25).passed


def test_one_close_pair_fails_the_spacing() -> None:
    assert k895.check_spacing("L3", _requests(0, 1, 2), at_least=3).passed
    assert not k895.check_spacing("L3", _requests(0, 1, 1.02), at_least=3).passed
    assert not k895.check_spacing("L3", _requests(0, 1), at_least=3).passed
    quiet = _requests(0, 1, 2, status=200)
    assert not k895.check_spacing("L3", quiet, at_least=3).passed


def test_a_click_is_bounded_in_time_and_count_and_ends_for_good() -> None:
    assert k895.click_problems(_requests(0, 1, 2), 0, 3) == []
    assert k895.click_problems(_requests(0, 1, 2), 0, 21)
    assert k895.click_problems(_requests(*range(9)), 0, 10)
    assert k895.click_problems(_requests(0, 1, 9), 0, 3)
    assert k895.click_problems([], 0, 3)


def test_a_queued_click_must_have_waited_and_never_be_sent_late() -> None:
    busy = _requests(0, 40, path=f"/ws/2/release/{k895.OTHER}")
    late = _requests(50, path=f"/ws/2/release/{k895.FOUND}")
    assert k895.check_queued(_run(busy, 1, 45)).passed
    assert not k895.check_queued(_run(busy + late, 1, 45)).passed
    assert not k895.check_queued(_run(busy[:1], 1, 45)).passed
    # Past the broker's allowance the pick is dropped with no click limit.
    longer = _requests(0, 80, path=f"/ws/2/release/{k895.OTHER}")
    assert not k895.check_queued(_run(longer, 1, 85)).passed
    assert k895.QUEUE_ALLOWANCE_S == BrokerConfig().queue_allowance_s


def test_the_import_ahead_of_a_queued_click_gets_through() -> None:
    answer = k895.busy_ahead()
    ahead = [answer(f"/ws/2/release/{k895.OTHER}") for _ in range(6)]
    assert ahead == [k895.busy(8)] * 5 + [None]
    assert answer(f"/ws/2/release/{k895.FOUND}") == k895.busy(1)


def test_the_refusals_are_the_same_on_every_tree() -> None:
    first, second = k895.shedding(), k895.shedding()
    drawn = [first("/a") for _ in range(200)]
    assert drawn == [second("/b") for _ in range(200)]
    assert 0.65 < sum(a is not None for a in drawn) / 200 < 0.85


def test_the_cache_server_answers_what_it_is_told_to(tmp_path: Path) -> None:
    (tmp_path / "cache").mkdir()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with MusicBrainzCache(tmp_path / "cache", offline=True) as cache:
        with CacheServer(cache, answer=k895.first(1, k895.busy(7))) as server:
            url = f"http://127.0.0.1:{server.port}/ws/2/release/x"
            with pytest.raises(urllib.error.HTTPError) as refused:
                opener.open(url, timeout=10)
            assert refused.value.code == 503
            assert refused.value.headers["Retry-After"] == "7"
            with pytest.raises(urllib.error.HTTPError) as missed:
                opener.open(url, timeout=10)
            assert missed.value.code == 400  # let through to the cache
            assert [r.status for r in server.requests] == [503, 400]
