"""KAMP-856: MusicBrainz requests per album in the tag-compare harness.

Unit tests for the counting, the vote replay and the tier-aware baseline
rule, then whole runs on a synthetic fixture against the loopback stand-in
(nothing reaches the network or the user's state).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Iterator

import pytest

from kamp_core.album_tags import TrackTags
from kamp_daemon import tagger
from scripts.harness.tagcompare import requests_report as rr
from scripts.harness.tagcompare.guard import ProductionPaths
from scripts.harness.tagcompare.mbcache import CacheRequest, MusicBrainzCache
from scripts.harness.tagcompare.reader import write_fake_mp3, write_mp3_tags
from scripts.harness.tagcompare.requests_report import AlbumRequests, Request
from scripts.harness.tagcompare.run import RunOptions, run
from scripts.harness.tagcompare.standin import Catalogue, StandInMusicBrainz

UA = "kamp-tagcompare-test/0 ( harness-test )"

# ------------------------------------------------------------------ units

SEARCH = "/ws/2/recording/?query=recording%3A%28x%29&limit=3"
RELEASE_SEARCH = "/ws/2/release/?query=release%3A%28y%29&limit=5"
ALBUM_FIRST = "/ws/2/release/?limit=100&query=release%3A%28y%29"


def _lookup(n: int) -> str:
    return f"/ws/2/release/00000000-0000-4000-8000-{n:012d}?inc=recordings"


def test_every_request_kind_is_classified() -> None:
    assert rr.classify(SEARCH) == "recording_search"
    assert rr.classify(RELEASE_SEARCH) == "release_search"
    assert rr.classify(ALBUM_FIRST) == "album_first_search"
    assert rr.ALBUM_FIRST_LIMIT == tagger._ALBUM_FIRST_LIMIT
    assert rr.classify(_lookup(1)) == "release_lookup"
    assert rr.classify("/ws/2/recording/abc?inc=releases") == "recording_lookup"
    assert rr.classify("/ws/2/artist/abc") == "other"
    # beets' JSON requests (KAMP-854) are not Kamp's.
    assert rr.classify("/ws/2/release/abc?fmt=json") == "other"


def test_the_child_identity_names_its_item() -> None:
    from scripts.harness.tagcompare.child import ITEM_APP, item_user_agent

    assert ITEM_APP == rr.ITEM_APP
    app, version, contact = item_user_agent(7)
    # musicbrainzngs' own format for a User-Agent with a contact.
    ua = f"{app}/{version} python-musicbrainzngs/0.7.1 ( {contact} )"
    assert rr.item_index(ua) == 7
    assert rr.item_index("kamp-tagcompare-reference/0 python-musicbrainzngs") is None
    assert rr.item_index("") is None


def test_requests_are_put_on_the_album_whose_identity_they_carry() -> None:
    def req(path: str, index: int | None, status: int = 200) -> CacheRequest:
        ua = (
            "kamp-tagcompare-reference/0"
            if index is None
            else f"{rr.ITEM_APP}/{index:03d}"
        )
        return CacheRequest(path, ua, status=status)

    albums = rr.per_album(
        [
            req(RELEASE_SEARCH, None),  # the reference stage: left out
            req(SEARCH, 0),
            req(_lookup(1), 0),
            req(SEARCH, 1),
            req(_lookup(2), 1),
            req(_lookup(3), 9),  # no such item: left out
        ],
        ["a", "b"],
    )
    assert [r.kind for r in albums["a"].requests] == [
        "recording_search",
        "release_lookup",
    ]
    assert [r.key for r in albums["b"].requests][1].startswith(
        "/ws/2/release/00000000-0000-4000-8000-000000000002"
    )


def _album(*requests: tuple[str, int]) -> AlbumRequests:
    return AlbumRequests("x", [Request(rr.classify(p), p, s) for p, s in requests])


def test_retries_of_a_failing_key_are_attempts_not_calls() -> None:
    a = _album(
        (SEARCH, 200),
        (_lookup(1), 200),
        (_lookup(2), 400),
        (_lookup(2), 400),
        (_lookup(2), 400),
        (_lookup(2), 400),
    )
    assert a.attempts == 6
    assert len(a.calls) == 3
    assert a.miss_attempts == 4 and a.truncated
    assert a.tier == 1
    assert a.lookups(1) == [_lookup(1), _lookup(2)]
    assert a.duplicates == 0


def test_a_repeat_of_an_answered_key_is_a_duplicate_not_a_retry() -> None:
    a = _album((SEARCH, 200), (SEARCH, 200), (_lookup(1), 200))
    assert len(a.calls) == 3 and a.duplicates == 1 and not a.truncated


def test_tier_two_lookups_follow_the_album_search() -> None:
    a = _album(
        (SEARCH, 200), (RELEASE_SEARCH, 200), (_lookup(1), 200), (_lookup(2), 200)
    )
    assert a.tier == 2
    assert a.lookups(1) == [] and a.lookups(2) == [_lookup(1), _lookup(2)]
    assert AlbumRequests("y").tier == 0


def test_an_mbid_only_album_is_its_own_tier_and_its_own_rule() -> None:
    # KAMP-862: an all-tagged album the baseline skipped (no request) is
    # looked up by its claimed MBID: release lookups only.
    once = _album((_lookup(1), 200))
    assert once.tier == rr.TIER_MBID
    base = {"x": AlbumRequests("x")}
    assert rr.compare_with_baseline(base, {"x": once}) == []
    twice = _album((_lookup(1), 200), (_lookup(1), 200))
    assert rr.compare_with_baseline(base, {"x": twice})
    six = _album(*[(_lookup(n), 200) for n in range(1, 7)])
    assert rr.compare_with_baseline(base, {"x": six})
    # A search after the skip is not the MBID path: the exact rules apply.
    searched = _album((SEARCH, 200), (_lookup(1), 200))
    assert rr.compare_with_baseline(base, {"x": searched})


def test_the_album_list_survives_a_json_round_trip() -> None:
    a = _album((SEARCH, 200), (_lookup(1), 404))
    b = AlbumRequests.from_json(json.loads(json.dumps(a.to_json())))
    assert b == a


# ---------------------------------------------------------- baseline rule

TIER1 = [(SEARCH, 200), (_lookup(1), 200), (_lookup(2), 200), (_lookup(3), 200)]
TIER2 = [
    (SEARCH, 200),
    (RELEASE_SEARCH, 200),
    (_lookup(4), 200),
    (_lookup(5), 200),
    (_lookup(6), 200),
]


def _compare(base: list[tuple[str, int]], new: list[tuple[str, int]]) -> list[str]:
    return rr.compare_with_baseline({"x": _album(*base)}, {"x": _album(*new)})


def test_the_same_requests_pass() -> None:
    assert _compare(TIER1, TIER1) == [] and _compare(TIER2, TIER2) == []


def test_one_more_request_fails_and_names_the_album() -> None:
    problems = _compare(TIER1, [TIER1[0], *TIER1])
    assert any(p.startswith("x: +1 request(s)") for p in problems)


def test_fewer_miss_attempts_with_the_same_lookups_pass() -> None:
    # Cut B on an offline miss: one attempt instead of four, same calls.
    base = [
        *TIER1,
        (_lookup(9), 400),
        (_lookup(9), 400),
        (_lookup(9), 400),
        (_lookup(9), 400),
    ]
    assert _compare(base, [*TIER1, (_lookup(9), 400)]) == []


def test_a_changed_tier_one_lookup_list_fails_even_as_a_subset() -> None:
    # The "wrong cut" (ranked[:1]): fewer requests, a subset of the lookups.
    problems = _compare(TIER1, TIER1[:2])
    assert any("tier-1 release lookups changed" in p for p in problems)


def test_tier_two_may_stop_after_its_first_lookup() -> None:
    # Cut A: the album search hydrates to the first parseable release.
    assert _compare(TIER2, TIER2[:3]) == []


def test_tier_two_may_add_one_lookup_per_404_it_skips() -> None:
    # KAMP-861: main stopped (and quarantined) at the first 404; the branch
    # skips it and looks up the next result.
    stopped = [(SEARCH, 200), (RELEASE_SEARCH, 200), (_lookup(4), 404)]
    skipped = [*stopped, (_lookup(5), 200)]
    assert _compare(stopped, skipped) == []
    assert _album(*skipped).tier_two_404s == 1
    # Without a 404 to justify it, the same extra lookup still fails.
    answered = [(SEARCH, 200), (RELEASE_SEARCH, 200), (_lookup(4), 200)]
    problems = _compare(answered, [*answered, (_lookup(5), 200)])
    assert any("tier-2 lookups" in p for p in problems)


def test_tier_two_must_keep_its_first_lookup() -> None:
    problems = _compare(TIER2, [*TIER2[:2], (_lookup(5), 200)])
    assert any("tier-2 lookups" in p for p in problems)


def test_a_changed_recording_search_fails() -> None:
    other = "/ws/2/recording/?query=recording%3A%28z%29&limit=3"
    problems = _compare(TIER1, [(other, 200), *TIER1[1:]])
    assert any("recording searches changed" in p for p in problems)


# ------------------------------------------ KAMP-894: the album asked first


def _short(*ns: int, status: int = 200) -> list[tuple[str, int]]:
    return [(ALBUM_FIRST, 200), *((_lookup(n), status) for n in ns)]


def test_an_album_settled_by_its_first_search_is_its_own_tier() -> None:
    settled = _album(*_short(1, 2, 7))
    assert settled.tier == rr.TIER_ALBUM
    assert settled.lookups(0) == [_lookup(1), _lookup(2), _lookup(7)]
    # Another release than the baseline's is allowed: what was chosen is for
    # the tag comparison to judge, not the request count.
    assert _compare(TIER1, _short(1, 2, 7)) == []
    assert _compare(TIER2, _short(4)) == []


@pytest.mark.parametrize(
    "new",
    [
        _short(1, 1),
        _short(1, 2, 3, 4, 5, 6),
        [(ALBUM_FIRST, 200)] * 2 + _short(1),
        [(ALBUM_FIRST, 400)],
    ],
    ids=["twice", "six", "searches", "miss"],
)
def test_a_settled_album_that_asks_too_much_or_missed_fails(
    new: list[tuple[str, int]],
) -> None:
    assert any("settled by" in p for p in _compare(TIER1, new))


def test_an_all_tagged_album_must_not_be_searched_for() -> None:
    assert _compare([(_lookup(1), 200)], _short(1))
    assert rr.compare_with_baseline({}, {"x": _album(*_short(1))})


def test_a_fallback_is_the_baseline_plus_the_search_and_its_shortlist() -> None:
    # 2 came with the shortlist, so tier 1 looks up only 1 and 3.
    new = [*_short(2, 8), TIER1[0], (_lookup(1), 200), (_lookup(3), 200)]
    assert _album(*new).tier == 1
    assert _compare(TIER1, new) == []
    # The search alone, when no hit fits.
    assert _compare(TIER1, [*_short(), *TIER1]) == []
    # Both trees ask for the album first.
    assert _compare(new, new) == []


def test_a_fallback_that_repeats_or_drops_a_lookup_fails() -> None:
    again = [*_short(2, 8), *TIER1]
    assert any("tier-1 release lookups changed" in p for p in _compare(TIER1, again))
    dropped = [*_short(2, 8), TIER1[0], (_lookup(1), 200)]
    assert any("tier-1 release lookups changed" in p for p in _compare(TIER1, dropped))


def test_a_fallback_must_ask_about_the_same_tracks() -> None:
    other = "/ws/2/recording/?query=recording%3A%28z%29&limit=3"
    problems = _compare(TIER1, [*_short(), (other, 200), *TIER1[1:]])
    assert any("recording searches changed" in p for p in problems)


def test_a_fallback_may_not_search_or_look_up_without_limit() -> None:
    assert _compare(TIER1, [*_short(10, 11, 12, 13, 14, 15), *TIER1])
    assert _compare(TIER1, [(ALBUM_FIRST, 200)] * 2 + [*_short(), *TIER1])


def test_a_last_resort_lookup_the_shortlist_already_made_is_not_repeated() -> None:
    base = [(SEARCH, 200), (RELEASE_SEARCH, 200), (_lookup(4), 200)]
    reused = [*_short(4), (SEARCH, 200), (RELEASE_SEARCH, 200)]
    assert _compare(base, reused) == []
    assert _compare(base, [*reused, (_lookup(4), 200)])


# ------------------------------------------ KAMP-866: an inc-only difference

_OLD_INC = "artists+recordings+release-groups+labels"
_NEW_INC = _OLD_INC + "+artist-credits"


def _inc_lookup(n: int, inc: str = _NEW_INC) -> str:
    return f"/ws/2/release/00000000-0000-4000-8000-{n:012d}?inc={inc}"


def _inc_compare(base: list[tuple[str, int]], new: list[tuple[str, int]]) -> list[str]:
    return rr.compare_with_baseline(
        {"x": _album(*base)}, {"x": _album(*new)}, ignore_query=("inc",)
    )


INC_TIER1 = [(SEARCH, 200), *((_inc_lookup(n, _OLD_INC), 200) for n in (1, 2, 3))]
INC_TIER2 = [
    (SEARCH, 200),
    (RELEASE_SEARCH, 200),
    *((_inc_lookup(n, _OLD_INC), 200) for n in (4, 5)),
]


def _new_inc(requests: list[tuple[str, int]]) -> list[tuple[str, int]]:
    return [(p.replace(_OLD_INC, _NEW_INC), s) for p, s in requests]


def test_lookups_that_differ_only_in_inc_pass_when_inc_is_ignored() -> None:
    assert _inc_compare(INC_TIER1, _new_inc(INC_TIER1)) == []
    assert _inc_compare(INC_TIER2, _new_inc(INC_TIER2)) == []


def test_the_exact_key_rule_is_still_the_default() -> None:
    # Every other caller keeps comparing whole keys: the same inc-only
    # difference is a changed tier-1 sequence there.
    problems = _compare(INC_TIER1, _new_inc(INC_TIER1))
    assert any("tier-1 release lookups changed" in p for p in problems)


def test_ignoring_inc_still_catches_a_duplicate_tier_one_lookup() -> None:
    new = _new_inc(INC_TIER1)
    problems = _inc_compare(INC_TIER1, [*new, new[1]])
    assert any("tier-1 release lookups changed" in p for p in problems)
    assert any("+1 request(s)" in p for p in problems)


def test_ignoring_inc_still_catches_a_missing_tier_one_lookup() -> None:
    problems = _inc_compare(INC_TIER1, _new_inc(INC_TIER1)[:-1])
    assert any("tier-1 release lookups changed" in p for p in problems)


def test_ignoring_inc_still_catches_a_lookup_of_a_different_mbid() -> None:
    new = _new_inc(INC_TIER1)
    new[2] = (_inc_lookup(9), 200)
    problems = _inc_compare(INC_TIER1, new)
    assert any("tier-1 release lookups changed" in p for p in problems)


def test_ignoring_inc_still_catches_an_extra_tier_two_lookup() -> None:
    new = [*_new_inc(INC_TIER2), (_inc_lookup(6), 200)]
    problems = _inc_compare(INC_TIER2, new)
    assert any("tier-2 lookups" in p for p in problems)


def test_a_product_lookup_without_artist_credits_is_reported() -> None:
    # Ignoring inc in the sequence check must not hide a dropped include.
    good = {"x": _album(*_new_inc(INC_TIER1))}
    assert rr.includes_problems(good) == []
    bad = {"x": _album(*INC_TIER1)}
    problems = rr.includes_problems(bad)
    assert len(problems) == 3 and all("artist-credits" in p for p in problems)
    assert problems[0].startswith("x: ")
    # Searches and recording lookups are not release lookups.
    other = {"x": _album((SEARCH, 200), ("/ws/2/recording/abc?inc=releases", 200))}
    assert rr.includes_problems(other) == []


# ------------------------------------------------------------ vote replay


def test_early_stop_needs_strict_margins_on_both_sides() -> None:
    # v5 > v6 + k and v5 > k, with k tracks left.
    assert rr.early_stop_safe([5, 5, 5, 5, 5, 1], left=3)
    assert not rr.early_stop_safe([5, 5, 5, 5, 4, 1], left=3)  # v5 == v6 + k
    assert not rr.early_stop_safe([3, 3, 3, 3, 3], left=3)  # v5 == k
    assert rr.early_stop_safe([4, 4, 4, 4, 4], left=3)  # no 6th: v6 = 0
    assert not rr.early_stop_safe([9, 9, 9, 9], left=0)  # fewer than five
    assert rr.early_stop_safe([1, 1, 1, 1, 1], left=0)  # the last track


def _result(*ids: str) -> dict[str, Any]:
    return {"recording-list": [{"release-list": [{"id": i} for i in ids]}]}


def test_the_replay_counts_lookups_and_early_stop_savings() -> None:
    five = ("r1", "r2", "r3", "r4", "r5")
    # Ten tracks all voting for the same five: after track 6, v5 = 6 > 4.
    prof = rr.simulate_votes([_result(*five)] * 10)
    assert prof.searches == 10 and prof.releases_voted == 5 and prof.lookups == 5
    assert prof.tier_one_calls == 15
    assert prof.early_stop_saves == 4
    assert prof.complete
    # Two candidates only: the set can always still grow.
    two = rr.simulate_votes([_result("a", "b")] * 6)
    assert two.lookups == 2 and two.early_stop_saves == 0
    # A body not in the cache makes the replay partial.
    assert not rr.simulate_votes([None, _result("a")]).complete
    # A search with no recording votes for nothing.
    assert rr.simulate_votes([{"recording-list": []}]).lookups == 0


def test_the_replay_reads_cached_xml_bodies(tmp_path: Path) -> None:
    with StandInMusicBrainz(Catalogue.load()) as upstream:
        cache = MusicBrainzCache(
            tmp_path / "cache", upstream=upstream.url, user_agent=UA, min_interval=0.0
        )
        with cache:
            path = "/ws/2/recording/?limit=3&query=recording%3A%28opening+lines%29"
            assert cache.get(path)[0] == 200
            body = cache.cached_body(path)
            assert body is not None
            assert cache.cached_body("/ws/2/release/none-such") is None
    parsed = rr.parse_body(body)
    assert parsed is not None and "recording-list" in parsed
    assert rr.parse_body(b"not xml") is None and rr.parse_body(None) is None


def test_the_report_keeps_controls_out_and_counts_stages(tmp_path: Path) -> None:
    albums = {"a": _album(*TIER1), "ctl": AlbumRequests("ctl")}
    albums["a"].album = "a"
    records = {
        "a": {
            "seconds": 3.0,
            "stages": [["Extracting", 0.0], ["Tagging", 1.0]],
            "refused": {"coverartarchive.org": 2},
            "backoff_seconds": 7.0,
        }
    }
    profiles = {"a": rr.simulate_votes([_result("r1")])}
    out = tmp_path / rr.OUT_DIR
    summary = rr.write(out, albums, profiles, records, controls={"ctl"}, problems=[])
    assert summary["albums"] == 1 and summary["calls"] == 4
    assert summary["caa_refused"] == 2
    assert summary["stage_seconds"]["Tagging"]["total"] == 2.0
    assert summary["replay"]["tier1_calls"] == 2
    csv_text = (out / "requests.csv").read_text(encoding="utf-8")
    assert "ctl" not in csv_text and csv_text.startswith("album,tier,")
    assert "the rule holds" in (out / "requests_summary.md").read_text("utf-8")
    assert rr.load(tmp_path) == albums


# ------------------------------------------------------------ whole runs

needs_child = pytest.mark.skipif(
    sys.platform == "win32",
    reason="drives the real Kamp child; see test_harness_tagcompare_kamp_side",
)


def _write_album(folder: Path, album: str, artist: str, titles: list[str]) -> None:
    for i, title in enumerate(titles, start=1):
        path = folder / f"{i:02d} {title}.mp3"
        write_fake_mp3(path)
        write_mp3_tags(
            path,
            TrackTags(
                rel_path="",
                album=album,
                album_artist=artist,
                artist=artist,
                title=title,
                track_number=i,
            ),
        )


@pytest.fixture
def source(tmp_path: Path) -> Path:
    src = tmp_path / "source"
    _write_album(
        src / "uploader-a" / "Clean Single Disc",
        "Clean Single Disc",
        "Synthetic Band",
        ["Opening Lines", "Second Thoughts", "Don't Look Back", "Closing Time"],
    )
    _write_album(
        src / "uploader-b" / "Two Disc Set",
        "Two Disc Set",
        "Duo Example",
        ["Disc One Start", "Middle Piece", "Disc One End"],
    )
    return src


@pytest.fixture
def production(tmp_path: Path) -> ProductionPaths:
    paths = [tmp_path / "prod" / p for p in ("state", "Music", "Incoming")]
    for d in paths:
        d.mkdir(parents=True)
    return ProductionPaths(*paths)


@pytest.fixture
def upstream() -> Iterator[StandInMusicBrainz]:
    with StandInMusicBrainz(Catalogue.load()) as up:
        yield up


def _opts(tmp_path: Path, name: str, **kw: Any) -> RunOptions:
    base: dict[str, Any] = {
        "source": tmp_path / "source",
        "scratch": tmp_path / name,
        "cache": tmp_path / "cache",
        "min_interval": 0.0,
        "requests": True,
    }
    base.update(kw)
    return RunOptions(**base)


def _requests_summary(tmp_path: Path, name: str) -> dict[str, Any]:
    path = tmp_path / name / "report" / "requests" / "requests_summary.json"
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _checks_failed(tmp_path: Path, name: str) -> list[str]:
    info = json.loads((tmp_path / name / "report" / "run.json").read_text("utf-8"))
    failed: list[str] = info["checks_failed"]
    return failed


@needs_child
def test_a_run_counts_each_albums_requests_and_an_offline_rerun_matches(
    tmp_path: Path,
    source: Path,
    production: ProductionPaths,
    upstream: StandInMusicBrainz,
) -> None:
    assert (
        run(
            _opts(
                tmp_path,
                "one",
                production=production,
                upstream=upstream.url,
                user_agent=UA,
            )
        )
        == 0
    ), _checks_failed(tmp_path, "one")
    albums = rr.load(tmp_path / "one" / "report")
    clean, two = albums["001 - Clean Single Disc"], albums["002 - Two Disc Set"]
    # The child's per-item identity put each album's own searches on it.
    assert clean.by_kind()["recording_search"] == 4
    assert two.by_kind()["recording_search"] == 3
    assert all("opening" not in k.lower() for k in two.recording_searches())
    assert (
        clean.tier == 1
        and not clean.truncated
        and clean.by_kind()["release_lookup"] >= 1
    )
    # The reference stage's release searches are not on any album, and the
    # controls (MBIDs on every file) make release lookups only: KAMP-862
    # ranks them by their claimed MBID, never by a search.
    assert all(a.by_kind()["release_search"] == 0 for a in albums.values())
    controls = [a for k, a in albums.items() if k[:3] not in ("001", "002")]
    assert controls and all(a.tier in (0, rr.TIER_MBID) for a in controls)
    assert all(a.by_kind()["recording_search"] == 0 for a in controls)
    summary = _requests_summary(tmp_path, "one")
    assert summary["albums"] == 2 and summary["truncated_by_miss"] == 0
    assert summary["replay"]["tier1_albums_replayed"] == 2
    # The replayed tier-1 cost is exactly what the run made (complete albums).
    rows = (tmp_path / "one" / "report" / "requests" / "requests.csv").read_text(
        "utf-8"
    )
    for line in rows.splitlines()[1:]:
        cells = line.split(",")
        assert cells[4] == cells[-3], line  # calls == replayed_tier1_calls
    # The stage callback reached the pipeline.
    assert summary["stage_seconds"]

    # Offline, against the first run as the baseline: the rule holds.
    assert (
        run(
            _opts(
                tmp_path,
                "two",
                production=production,
                offline=True,
                requests_baseline=tmp_path / "one",
                compare_with=tmp_path / "one",
            )
        )
        == 0
    ), _checks_failed(tmp_path, "two")
    assert _requests_summary(tmp_path, "two")["baseline_problems"] == []


@needs_child
def test_an_offline_miss_truncates_the_album_instead_of_stopping_the_run(
    tmp_path: Path, source: Path, production: ProductionPaths
) -> None:
    run(_opts(tmp_path, "miss", production=production, offline=True))
    albums = rr.load(tmp_path / "miss" / "report")
    real = [albums["001 - Clean Single Disc"], albums["002 - Two Disc Set"]]
    # The child ran every album, and each one's first search missed.
    assert all(a.truncated and a.calls for a in real)
    summary = _requests_summary(tmp_path, "miss")
    assert summary["truncated_by_miss"] == 2 and summary["complete_albums"] == 0
    assert not any(
        "offline cache complete" in c for c in _checks_failed(tmp_path, "miss")
    )


@needs_child
def test_a_run_above_its_baseline_fails(
    tmp_path: Path,
    source: Path,
    production: ProductionPaths,
    upstream: StandInMusicBrainz,
) -> None:
    run(
        _opts(
            tmp_path, "one", production=production, upstream=upstream.url, user_agent=UA
        )
    )
    # Doctor the baseline: one fewer request on the first album.
    path = tmp_path / "one" / "report" / "requests" / "requests.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["001 - Clean Single Disc"]["requests"].pop(0)
    path.write_text(json.dumps(data), encoding="utf-8")
    code = run(
        _opts(
            tmp_path,
            "two",
            production=production,
            offline=True,
            requests_baseline=tmp_path / "one",
        )
    )
    assert code == 1
    problems = _requests_summary(tmp_path, "two")["baseline_problems"]
    assert any(p.startswith("001 - Clean Single Disc: +1 request(s)") for p in problems)


def test_requests_options_are_checked_on_the_command_line() -> None:
    from scripts.harness.tagcompare.__main__ import main

    assert main(["run", "--requests-baseline", "/nowhere"]) == 2
    assert main(["run", "--requests", "--states", "original,evidence"]) == 2
    # KAMP-866: ignoring a lookup query parameter needs a baseline to apply to.
    assert main(["run", "--requests", "--ignore-lookup-query", "inc"]) == 2
