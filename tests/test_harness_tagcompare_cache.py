"""KAMP-834: the MusicBrainz cache every tag-compare request goes through.

The upstream here is always the loopback stand-in. Nothing in this file may
reach musicbrainz.org: the product's User-Agent carries a personal address,
and the ~2,200-request baseline is the user's to run.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Iterator

import musicbrainzngs
import pytest

from scripts.harness.tagcompare.mbcache import (
    CacheLocked,
    CacheServer,
    MusicBrainzCache,
    cache_key,
)
from scripts.harness.tagcompare.standin import (
    Catalogue,
    StandInMusicBrainz,
    _lucene_terms,
)

CLEAN = "00000000-0000-4000-8000-000000000101"
LOOKUP = f"/ws/2/release/{CLEAN}?inc=recordings"
UA = "kamp-tagcompare-test/0 ( harness-test )"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def upstream() -> Iterator[StandInMusicBrainz]:
    with StandInMusicBrainz(Catalogue.load()) as up:
        yield up


def _online(
    cache_dir: Path, upstream: StandInMusicBrainz, clock: FakeClock | None = None
) -> MusicBrainzCache:
    clock = clock or FakeClock()
    return MusicBrainzCache(
        cache_dir,
        upstream=upstream.url,
        user_agent=UA,
        clock=clock.clock,
        sleep=clock.sleep,
    )


def test_a_miss_fetches_once_then_hits(
    tmp_path: Path, upstream: StandInMusicBrainz
) -> None:
    with _online(tmp_path, upstream) as cache:
        first = cache.get(LOOKUP)
        second = cache.get(LOOKUP)
    assert first == second
    assert first[0] == 200 and b"Clean Single Disc" in first[2]
    assert upstream.requests == [LOOKUP]
    assert (cache.stats.misses, cache.stats.hits, cache.stats.upstream_calls) == (
        1,
        1,
        1,
    )


def test_a_second_run_makes_no_upstream_calls(
    tmp_path: Path, upstream: StandInMusicBrainz
) -> None:
    with _online(tmp_path, upstream) as cache:
        cache.get(LOOKUP)
    with MusicBrainzCache(tmp_path, offline=True) as again:
        assert again.get(LOOKUP)[0] == 200
    assert len(upstream.requests) == 1
    assert again.stats.upstream_calls == 0
    assert not again.aborted.is_set()


def test_the_key_ignores_query_order() -> None:
    assert cache_key("/ws/2/x?b=2&a=1") == cache_key("/ws/2/x?a=1&b=2")
    assert cache_key("/ws/2/x?a=1") != cache_key("/ws/2/y?a=1")


def test_upstream_misses_are_spaced_by_the_minimum_interval(
    tmp_path: Path, upstream: StandInMusicBrainz
) -> None:
    clock = FakeClock()
    with _online(tmp_path, upstream, clock) as cache:
        cache.get(LOOKUP)
        cache.get(LOOKUP)  # a hit: no wait
        cache.get(LOOKUP + "&x=1")
        cache.get(LOOKUP + "&x=2")
    assert clock.sleeps == [pytest.approx(1.1), pytest.approx(1.1)]


def test_an_offline_miss_answers_400_and_aborts_the_run(tmp_path: Path) -> None:
    with MusicBrainzCache(tmp_path, offline=True) as cache:
        status, _, _ = cache.get(LOOKUP)
    assert status == 400
    assert cache.aborted.is_set()
    assert cache.stats.offline_misses == [LOOKUP]


def test_a_404_is_cached(tmp_path: Path, upstream: StandInMusicBrainz) -> None:
    missing = "/ws/2/release/00000000-0000-4000-8000-00000000dead"
    with _online(tmp_path, upstream) as cache:
        assert cache.get(missing)[0] == 404
        assert cache.get(missing)[0] == 404
    assert upstream.requests == [missing]


def test_a_503_is_retried_bounded_and_never_cached(
    tmp_path: Path, upstream: StandInMusicBrainz
) -> None:
    upstream.force_status["/ws/2/release/"] = 503
    with _online(tmp_path, upstream) as cache:
        assert cache.get(LOOKUP)[0] == 503
    assert len(upstream.requests) == cache.max_attempts
    assert cache.stats.upstream_failures == 1
    # A failure count alone can't tell rate limiting from an outage.
    assert cache.stats.failure_samples == [f"503 {LOOKUP}"]
    upstream.force_status.clear()
    with MusicBrainzCache(tmp_path, offline=True) as offline:
        assert offline.get(LOOKUP)[0] == 400  # nothing was stored


def test_a_503_backs_off_before_each_retry(
    tmp_path: Path, upstream: StandInMusicBrainz
) -> None:
    # MusicBrainz answers 503 when an IP goes over its rate. The full
    # KAMP-854 run lost 928 lookups that were retried at the normal 1.1 s
    # pace, so a retry after a 503 waits longer each time.
    upstream.force_status["/ws/2/release/"] = 503
    clock = FakeClock()
    with _online(tmp_path, upstream, clock) as cache:
        cache.get(LOOKUP)
    gaps = [s for s in clock.sleeps if s > 0]
    assert len(upstream.requests) == cache.max_attempts
    assert len(gaps) == cache.max_attempts - 1
    assert gaps == sorted(gaps) and gaps[0] >= 2.0


def test_a_key_that_failed_is_not_sent_upstream_again_in_the_same_run(
    tmp_path: Path, upstream: StandInMusicBrainz
) -> None:
    # beets retries a 5xx six times itself; each retry must not cost
    # MusicBrainz another four attempts. A 503 means slow down.
    upstream.force_status["/ws/2/release/"] = 503
    with _online(tmp_path, upstream) as cache:
        assert cache.get(LOOKUP)[0] == 503
        assert cache.get(LOOKUP)[0] == 503
    assert len(upstream.requests) == cache.max_attempts
    assert cache.stats.upstream_failures == 1


def test_the_server_logs_each_requests_status_and_time(
    tmp_path: Path, upstream: StandInMusicBrainz
) -> None:
    import urllib.error
    import urllib.request

    upstream.force_status["/ws/2/release/"] = 503
    before = time.time()
    with _online(tmp_path, upstream) as cache, CacheServer(cache) as server:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{server.port}{LOOKUP}")
        except urllib.error.HTTPError:
            pass
    [req] = server.requests
    assert req.status == 503 and before <= req.at <= time.time()


def test_online_needs_an_explicit_user_agent(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="user-agent"):
        MusicBrainzCache(tmp_path, upstream="http://127.0.0.1:9", user_agent="")


def test_the_given_user_agent_is_what_upstream_sees(
    tmp_path: Path, upstream: StandInMusicBrainz
) -> None:
    with _online(tmp_path, upstream) as cache:
        cache.get(LOOKUP)
    assert upstream.user_agents == [UA]


def test_a_fast_interval_is_refused_for_a_real_host(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="interval"):
        MusicBrainzCache(
            tmp_path,
            upstream="https://musicbrainz.org",
            user_agent=UA,
            min_interval=0.1,
        )


def test_a_second_cache_on_the_same_dir_is_refused(tmp_path: Path) -> None:
    with MusicBrainzCache(tmp_path, offline=True):
        with pytest.raises(CacheLocked):
            with MusicBrainzCache(tmp_path, offline=True):
                pass
    # Released on exit: a later run may take it.
    with MusicBrainzCache(tmp_path, offline=True):
        pass


def test_identity_changes_with_the_cached_entries(
    tmp_path: Path, upstream: StandInMusicBrainz
) -> None:
    with _online(tmp_path, upstream) as cache:
        empty = cache.identity()
        cache.get(LOOKUP)
        one = cache.identity()
    assert empty["entries"] == 0 and one["entries"] == 1
    assert empty["sha256"] != one["sha256"]


def _regex_lucene_terms(query: str) -> dict[str, str]:
    """The original regex implementation, kept as the equivalence oracle."""
    terms: dict[str, str] = {}
    i = 0
    while i < len(query):
        m = re.compile(r"([a-z]+):\(").search(query, i)
        if m is None:
            break
        j, value = m.end(), []
        while j < len(query) and query[j] != ")":
            if query[j] == "\\" and j + 1 < len(query):
                j += 1
            value.append(query[j])
            j += 1
        terms[m.group(1)] = "".join(value)
        i = j + 1
    return terms


@pytest.mark.parametrize(
    "query",
    [
        "",
        "no terms here",
        "release:(abbey road) AND artist:(the beatles)",
        r"release:(a\(b\)c) AND artist:(x\\y)",
        "Release:(upper) AND a1:(digit) AND ok:(fine)",
        ":(empty key) AND x:(y)",
        "recording:(unterminated",
        "recording:(trailing backslash\\",
        "a:(b):(c) d:(e)",
        "x::(y) AND ab:cd:(z)",
    ],
)
def test_lucene_terms_matches_the_regex_it_replaced(query: str) -> None:
    assert _lucene_terms(query) == _regex_lucene_terms(query)


def test_lucene_terms_is_linear_on_adversarial_input() -> None:
    start = time.monotonic()
    assert _lucene_terms("a" * 20000) == {}
    assert _lucene_terms("a" * 20000 + ":(" + "a" * 20000) == {"a" * 20000: "a" * 20000}
    assert _lucene_terms(":(" * 20000) == {}
    assert time.monotonic() - start < 2.0


def test_musicbrainzngs_reads_through_the_cache_server(
    tmp_path: Path, upstream: StandInMusicBrainz
) -> None:
    mb = musicbrainzngs.musicbrainz
    saved = (mb.hostname, mb.https, mb._useragent)
    try:
        with _online(tmp_path, upstream) as cache, CacheServer(cache) as server:
            musicbrainzngs.set_useragent("kamp-tagcompare-test", "0", "harness-test")
            musicbrainzngs.set_hostname(f"127.0.0.1:{server.port}", use_https=False)
            release = musicbrainzngs.get_release_by_id(CLEAN, includes=["recordings"])
        assert release["release"]["title"] == "Clean Single Disc"
        assert len(upstream.requests) == 1
        assert upstream.user_agents == [UA]  # the cache's UA, not the caller's
    finally:
        # musicbrainzngs keeps these as module globals; leave them as found.
        mb.hostname, mb.https, mb._useragent = saved
