"""KAMP-839: the tag-compare harness's evidence mode.

Pure checks of the control table, the "not measured" rule and the report,
plus one real run of every control in a guarded child against the
loopback stand-in (a few seconds; no network, no user cache).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import mutagen.mp3
import pytest

from kamp_core import album_evidence as ae
from scripts.harness.controls import HarnessCannotFail
from scripts.harness.isolation import REPO_ROOT
from scripts.harness.tagcompare import evidence as ev
from scripts.harness.tagcompare.__main__ import main as cli
from scripts.harness.tagcompare.guard import ProductionPaths
from scripts.harness.tagcompare.mbcache import MusicBrainzCache
from scripts.harness.tagcompare.reader import audio_files, read_tags
from scripts.harness.tagcompare.reference import AlbumReference
from scripts.harness.tagcompare.run import RunOptions
from scripts.harness.tagcompare.standin import Catalogue
from kamp_core.tag_compare import ReferenceInfo

real_child = pytest.mark.skipif(
    sys.platform == "win32",
    reason="the real-child run is exercised on macOS/Linux (see"
    " test_harness_tagcompare_kamp_side)",
)


# ------------------------------------------------------------ the control table


def test_control_titles_are_unique_and_never_collide_with_the_fixture() -> None:
    # The stand-in's recording search is an exact title match over the
    # whole catalogue: a shared title would vote for another release.
    fixture = {
        t["title"].casefold()
        for rel in Catalogue.load().releases.values()
        for m in rel["media"]
        for t in m["tracks"]
    }
    controls = [
        t["title"].casefold()
        for rel in ev.control_catalogue().releases.values()
        # The twin and E16's ghost share their album's titles on purpose.
        if rel["id"] not in (ev._mbid(ev.TWIN_RELEASE), ev._mbid(ev.GHOST_RELEASE))
        for m in rel["media"]
        for t in m["tracks"]
    ]
    assert len(controls) == len(set(controls))
    assert not fixture & set(controls)
    assert not set(Catalogue.load().releases) & set(ev.control_catalogue().releases)


def test_every_expected_reason_is_a_real_code_in_order() -> None:
    for spec in ev.EVIDENCE_CONTROLS:
        codes = [ae.Reason(r) for r in spec.reasons]
        assert codes == sorted(codes, key=ae.REASON_ORDER.index), spec.name
        if spec.status in ("fix_and_flag", "hold"):
            assert spec.reasons, spec.name
        else:
            assert not spec.reasons, spec.name
    assert {s.status for s in ev.EVIDENCE_CONTROLS} == {
        "auto_fix",
        "fix_and_flag",
        "hold",
        "exempt",
        "not measured: cache miss",
    }
    # Every one of the seven, and every internal code, has a control
    # (KAMP-862 added E19-E21 for the lookup codes and dropped the
    # exclusion KAMP-874 left for them).
    seen = {r for s in ev.EVIDENCE_CONTROLS for r in s.reasons}
    assert seen == {r.value for r in ae.Reason}


def test_the_control_albums_carry_their_damage(tmp_path: Path) -> None:
    ev.build_evidence_controls(tmp_path)
    by_name = {s.name: s for s in ev.EVIDENCE_CONTROLS}

    def tracks(name: str) -> list[Any]:
        root = tmp_path / by_name[name].key
        return [read_tags(p, p.name) for p in sorted(root.iterdir())]

    assert len(tracks("E5-six-of-eight")) == 6
    assert [t.track_number for t in tracks("E3-numbers-from-names")] == [None] * 5
    assert [t.date for t in tracks("E4-one-year-off")].count("1987") == 1
    assert {t.album for t in tracks("E8-album-blank")} == {""}
    broken = tracks("E10-unreadable-file")
    assert [t.read_ok for t in broken] == [True] * 4 + [False]
    assert sum(1 for t in tracks("E11-bandcamp") if t.sale_item_id) == 1
    assert tracks("E12-user-title")[0].title == ev.USER_TITLE
    claimed = {s.name for s in ev.EVIDENCE_CONTROLS if s.claimed}
    assert claimed == {
        "E15-already-tagged",
        "E19-lookup-unavailable",
        "E20-tagged-ep",
        "E21-lookup-refused",
    }
    for name in claimed:
        assert {t.release_mbid for t in tracks(name)} == {
            ev._mbid(by_name[name].release)
        }
    assert not any(
        t.release_mbid for n in by_name if n not in claimed for t in tracks(n)
    )
    assert ev.forced_statuses() == {
        f"/ws/2/release/{ev._mbid(by_name['E19-lookup-unavailable'].release)}": 503,
        f"/ws/2/release/{ev._mbid(by_name['E21-lookup-refused'].release)}": 400,
    }
    for name in ("E13-album-search-only", "E16-first-lookup-gone"):
        assert all(" Unlisted " in t.title for t in tracks(name))
    clean = audio_files(tmp_path / by_name["E1-clean"].key)[0]
    late = audio_files(tmp_path / by_name["E6-lengths-off"].key)[0]
    gap = (
        mutagen.mp3.MP3(str(late)).info.length - mutagen.mp3.MP3(str(clean)).info.length
    )
    assert gap == pytest.approx(40, abs=0.5)


def test_the_tier_two_controls_are_pinned_against_the_served_release(
    tmp_path: Path,
) -> None:
    # KAMP-861, before the first run: E13's and E16's expected outcome,
    # computed with the product's own scorer, matcher and decision on the
    # release body the stand-in really serves.
    import musicbrainzngs.mbxml as mbxml

    from kamp_core.album_normalizer import assess_album
    from kamp_core.release_scoring import rank_releases
    from kamp_core.tag_reader import read_album_tags
    from kamp_daemon import tagger
    from kamp_daemon.ext.builtin.musicbrainz import (
        match_release_tracks,
        observed_tracks,
    )

    ev.build_evidence_controls(tmp_path)
    catalogue = ev.stand_in_catalogue()
    for spec in ev.EVIDENCE_CONTROLS:
        if not spec.name.startswith(("E13-", "E16-")):
            continue
        root = tmp_path / spec.key
        files = audio_files(root)
        tags = read_album_tags(root, files)
        hints = [tagger.read_track_metadata_from_file(p) for p in files]
        # The product's own includes (KAMP-866: the body credits every track).
        body = catalogue.release_xml(
            ev._mbid(spec.release), inc=tagger._RELEASE_INCLUDES
        )
        assert body is not None
        raw = mbxml.parse_message(body)["release"]
        ranking = rank_releases(observed_tracks(hints), [raw])
        matches = match_release_tracks(hints, tagger._parse_release(raw))
        pairing = {
            p.relative_to(root).as_posix(): (m.disc, m.number)
            for p, m in zip(files, matches)
            if m is not None
        }
        evidence = ae.build_album_evidence(
            tags,
            ranking,
            release=ae.release_values(raw),
            normalization=assess_album(tags),
            pairing=pairing,
            source="album_search",
        )
        decision = ae.decide(evidence).to_json()
        assert ranking.best.evidence == pytest.approx(
            ev._per_control(ev.TIER_TWO_EVIDENCE, spec), abs=0.005
        )
        assert ae.match_confidence(evidence.match) == "confident", spec.name
        # KAMP-862: confident, and flagged for its source.
        assert (decision["outcome"], decision["reasons"]) == (
            "fix_and_flag",
            ["album_search_only"],
        )
        assert decision["mb_values"]
    # E16's ghost is listed first by the album search and 404s on lookup.
    e16 = next(s for s in ev.EVIDENCE_CONTROLS if s.name.startswith("E16-"))
    hits = mbxml.parse_message(
        catalogue.search_releases_xml(
            f"release:({e16.album.lower()}) artist:(evidence control band)"
        )
    )["release-list"]
    assert [h["id"] for h in hits] == [
        ev._mbid(ev.GHOST_RELEASE),
        ev._mbid(e16.release),
    ]
    assert catalogue.release_xml(ev._mbid(ev.GHOST_RELEASE)) is None


def test_the_artist_controls_are_pinned_against_the_served_release(
    tmp_path: Path,
) -> None:
    # KAMP-866, before the first run: each artist control's outcome, gate
    # decision and written artists, computed with the product's own scorer,
    # matcher, writer, gate and decision on the body the stand-in serves for
    # the product's includes.
    import musicbrainzngs.mbxml as mbxml

    from kamp_core.album_normalizer import assess_album
    from kamp_core.release_scoring import rank_releases
    from kamp_core.tag_reader import read_album_tags
    from kamp_daemon import tagger
    from kamp_daemon.ext.builtin.musicbrainz import (
        _apply_release,
        match_release_tracks,
        observed_tracks,
    )

    ev.build_evidence_controls(tmp_path)
    catalogue = ev.stand_in_catalogue()
    artist_controls = [
        s for s in ev.EVIDENCE_CONTROLS if s.name.startswith(ev._ARTIST_CONTROLS)
    ]
    assert len(artist_controls) == 4
    for spec in artist_controls:
        root = tmp_path / spec.key
        files = audio_files(root)
        tags = read_album_tags(root, files)
        # Medium 9: the gate's album comparison can never be the reason.
        assert {t.album for t in tags} == {spec.album}, spec.name
        hints = [tagger.read_track_metadata_from_file(p) for p in files]
        body = catalogue.release_xml(
            ev._mbid(spec.release), inc=tagger._RELEASE_INCLUDES
        )
        assert body is not None
        raw = mbxml.parse_message(body)["release"]
        release = tagger._parse_release(raw)
        ranking = rank_releases(observed_tracks(hints), [raw])
        matches = match_release_tracks(hints, release)
        enriched = [_apply_release(h, release, m) for h, m in zip(hints, matches)]
        # KAMP-862 removed the gate: every artist control is written.
        assert spec.written, spec.name
        written = (
            [e.artist for e in enriched] if spec.written else [h.artist for h in hints]
        )
        assert tuple(written) == spec.disk_artists, spec.name
        pairing = {
            p.relative_to(root).as_posix(): (m.disc, m.number)
            for p, m in zip(files, matches)
            if m is not None
        }
        evidence = ae.build_album_evidence(
            tags,
            ranking,
            release=ae.release_values(raw),
            normalization=assess_album(tags),
            pairing=pairing,
        )
        decision = ae.decide(evidence).to_json()
        assert (decision["outcome"], tuple(decision["reasons"])) == (
            spec.status,
            spec.reasons,
        ), spec.name


def test_the_claimed_controls_are_pinned_against_the_served_release(
    tmp_path: Path,
) -> None:
    # KAMP-862, before the first run: E15 and E20 are ranked by their
    # claimed MBID (one candidate, source "mbid") and decided by the served
    # body; E19 and E21 never get one (forced 503 / 400), so they hold.
    import musicbrainzngs.mbxml as mbxml

    from kamp_core.release_scoring import rank_releases
    from kamp_core.tag_reader import read_album_tags
    from kamp_daemon import tagger
    from kamp_daemon.ext.builtin.musicbrainz import (
        match_release_tracks,
        observed_tracks,
    )

    ev.build_evidence_controls(tmp_path)
    catalogue = ev.stand_in_catalogue()
    for spec in ev.EVIDENCE_CONTROLS:
        if not spec.claimed:
            continue
        root = tmp_path / spec.key
        files = audio_files(root)
        tags = read_album_tags(root, files)
        if spec.force:
            lookup = {503: "failed", 400: "refused"}[spec.force]
            evidence = ae.build_album_evidence(tags, None, lookup=lookup)
        else:
            hints = [tagger.read_track_metadata_from_file(p) for p in files]
            body = catalogue.release_xml(
                ev._mbid(spec.release), inc=tagger._RELEASE_INCLUDES
            )
            assert body is not None
            raw = mbxml.parse_message(body)["release"]
            matches = match_release_tracks(hints, tagger._parse_release(raw))
            evidence = ae.build_album_evidence(
                tags,
                rank_releases(observed_tracks(hints), [raw]),
                release=ae.release_values(raw),
                source="mbid",
                pairing={
                    p.relative_to(root).as_posix(): (m.disc, m.number)
                    for p, m in zip(files, matches)
                    if m is not None
                },
            )
        decision = ae.decide(evidence).to_json()
        assert (decision["outcome"], tuple(decision["reasons"])) == (
            spec.status,
            spec.reasons,
        ), spec.name


def test_a_forced_status_is_read_as_the_decision_not_a_miss() -> None:
    rec = _record("hold", codes=(503,), reasons=("lookup_failed",))
    assert ev.classify(rec) == "not measured: upstream failure"
    assert ev.classify(rec, forced=True) == "hold"
    rec = _record("hold", codes=(400,), reasons=("lookup_refused",))
    assert ev.classify(rec) == "not measured: cache miss"
    assert ev.classify(rec, forced=True) == "hold"


def test_withheld_keys_answer_as_a_miss_even_when_cached(tmp_path: Path) -> None:
    key = "/ws/2/recording?query=recording%3A%28x%29+release%3A%28Evidence+Withheld+Lookups%29"
    assert ev.withheld(key) and not ev.withheld("/ws/2/release/abc")
    with MusicBrainzCache(tmp_path, offline=True) as plain:
        plain._store("/ws/2/release/abc", 200, "application/xml", b"<x/>")
        assert plain.get("/ws/2/release/abc")[0] == 200
    with MusicBrainzCache(tmp_path, offline=True, withhold=lambda k: True) as cache:
        status, _, _ = cache.get("/ws/2/release/abc")
        assert status == ev.CACHE_MISS_STATUS
        assert cache.stats.offline_misses == ["/ws/2/release/abc"]


# ------------------------------------------------------------ classify


def _record(
    outcome: str = "auto_fix",
    *,
    codes: tuple[int, ...] = (),
    called: bool = True,
    assessed: bool = True,
    build_error: str = "",
    reasons: tuple[str, ...] = (),
    mb_values: list[list[Any]] | None = None,
    old: str = "tagged",
    **evidence: Any,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "assessed": assessed,
        "lookup_called": called,
        "http_codes": list(codes),
        "decision": {
            "outcome": outcome,
            "reasons": list(reasons),
            "mb_values": mb_values if mb_values is not None else [],
            "kept_user_fields": [],
        },
        "tier": "ranked",
        "match": {"best_mbid": "m1", "score": 0.97, "margin": 0.2},
    }
    if build_error:
        body["build_error"] = build_error
    body.update(evidence)
    return {"item": "x", "outcome": old, "evidence": body}


@pytest.mark.parametrize(
    ("record", "status"),
    [
        (_record("hold", codes=(400,)), "not measured: cache miss"),
        (_record("hold", codes=(404, 400)), "not measured: cache miss"),
        (_record("hold", codes=(503,)), "not measured: upstream failure"),
        (_record("hold", called=False), "not measured: no candidate path"),
        (_record("hold", assessed=False), "not measured: no local assessment"),
        (_record("exempt", codes=(400,)), "exempt"),
        (_record(build_error="ValueError: x"), "error: evidence"),
        # A 404 is an answer (a missing candidate), not a miss.
        (_record("hold", codes=(404,)), "hold"),
        (_record("fix_and_flag"), "fix_and_flag"),
    ],
)
def test_not_measured_is_never_a_hold(record: dict[str, Any], status: str) -> None:
    assert ev.classify(record) == status


# ------------------------------------------------------------ the checker


def _as_expected(
    spec: ev.EvidenceControl, outcome: str | None = None
) -> dict[str, Any]:
    """A record that says exactly what *spec* expects (or *outcome*)."""
    status = outcome or spec.status
    extra: dict[str, Any] = {}
    if spec.name.startswith("E10-"):
        extra["completeness"] = {
            "known_tracks": 4,
            "unknown_tracks": 1,
            **dict.fromkeys(
                ("track_number", "album", "album_artist", "year", "title"), 1.0
            ),
        }
    if spec.name.startswith("E7-"):
        extra["tier"] = "none"
    tier_two = spec.name.startswith(("E13-", "E16-"))
    if tier_two:
        extra["tier"] = "ranked"
        lookups = ev._per_control(ev.TIER_TWO_LOOKUPS, spec)
        extra["mb_calls"] = ["search_releases"] + ["get_release_by_id"] * lookups
    if spec.claimed:
        # KAMP-862: one lookup by the claimed MBID (E19's 503 is retried),
        # decided by the product itself.
        extra["mb_calls"] = ["get_release_by_id"] * (4 if spec.force == 503 else 1)
        extra["decided_by"] = "product"
        if spec.force:
            extra["tier"] = "none"
    mb = [["01.mp3", "title", "x"]] if status in ("auto_fix", "fix_and_flag") else []
    codes: tuple[int, ...] = ()
    if status == "not measured: cache miss":
        codes = (400,)
    elif spec.name.startswith("E16-"):
        codes = (404,)  # the ghost's lookup: an answer, not a miss
    elif spec.force:
        codes = (spec.force,)
    record = _record(
        status if status in ev.OUTCOMES or status == "exempt" else "hold",
        codes=codes,
        called=status != "not measured: no candidate path",
        reasons=spec.reasons if outcome is None else (),
        mb_values=mb,
        **extra,
    )
    record["evidence"]["match"]["margin"] = 0.0 if spec.name.startswith("E2-") else 0.2
    if spec.claimed and not spec.force:
        record["evidence"]["match"]["source"] = "mbid"
    if tier_two:
        record["evidence"]["match"].update(
            margin=None,
            candidates=1,
            confidence="confident",
            evidence=ev._per_control(ev.TIER_TWO_EVIDENCE, spec),
        )
    if spec.name.startswith("E12-"):
        record["evidence"]["decision"]["kept_user_fields"] = [
            [ev._file_name(spec, 1), "title"]
        ]
    if spec.name.startswith(ev._ARTIST_CONTROLS):
        record["evidence"]["on_disk"] = _disk(spec, list(spec.disk_artists))
        if status in ev.OUTCOMES and status != "hold":
            record["evidence"]["decision"]["mb_values"] += [
                [ev._file_name(spec, i), "artist", spec.credit(i)]
                for i in range(1, spec.tracks + 1)
            ]
    return record


def _disk(
    spec: ev.EvidenceControl, artists: list[str], *, written: bool | None = None
) -> list[dict[str, Any]]:
    """What the child reads off the library for an artist control."""
    written = spec.written if written is None else written
    return [
        {
            "title": spec.title(i),
            "artist": artist,
            "album_artist": spec.release_artist,
            "track_number": i,
            "release_mbid": ev._mbid(spec.release) if written else "",
            "recording_mbid": (ev._mbid(spec.release * 100 + i) if written else ""),
        }
        for i, artist in enumerate(artists, start=1)
    ]


@pytest.mark.parametrize(
    ("rule", "failing"),
    [
        # main's rule: the release artist on every written track. KAMP-862
        # writes E17b too (the gate is gone), so it fails both rules now.
        ("release-artist", {"E17-", "E17b-", "E18-", "E18b-"}),
        # A dropped include: no credit, every file keeps its artist.
        ("file-artist", {"E17-", "E17b-", "E18-", "E18b-"}),
    ],
)
def test_an_artist_control_fails_both_wrong_rules(rule: str, failing: set[str]) -> None:
    for spec in ev.EVIDENCE_CONTROLS:
        if not spec.name.startswith(ev._ARTIST_CONTROLS):
            continue
        record = _as_expected(spec)
        if spec.written:
            artists = [
                spec.release_artist if rule == "release-artist" else spec.file_artist(i)
                for i in range(1, spec.tracks + 1)
            ]
            record["evidence"]["on_disk"] = _disk(spec, artists)
        (outcome,) = [
            o
            for o in ev.check_evidence_controls({spec.key: record})
            if o.name == spec.name
        ]
        expected_fail = any(spec.name.startswith(p) for p in failing)
        assert outcome.passed is not expected_fail, (rule, spec.name, outcome.detail)


def test_a_compilation_left_unwritten_fails_its_control() -> None:
    # KAMP-862: E17b is written now; the old gate's shape (nothing written,
    # the files' own artists) fails it.
    spec = next(s for s in ev.EVIDENCE_CONTROLS if s.name.startswith("E17b-"))
    record = _as_expected(spec)
    record["evidence"]["on_disk"] = _disk(
        spec, [spec.file_artist(i) for i in range(1, 6)], written=False
    )
    (outcome,) = [
        o for o in ev.check_evidence_controls({spec.key: record}) if o.name == spec.name
    ]
    assert not outcome.passed and "artists on disk" in outcome.detail
    assert "release ids on disk" in outcome.detail


@pytest.mark.parametrize(
    ("name", "change", "problem"),
    [
        # mutant-rank-by-search: searches before the lookup.
        (
            "E15-",
            {"mb_calls": ["search_recordings", "get_release_by_id"]},
            "release lookups only",
        ),
        ("E15-", {"mb_calls": []}, "0 release lookups"),
        ("E15-", {"decided_by": "child"}, "no decision of its own"),
        ("E21-", {"http_codes": []}, "http_codes []"),
    ],
)
def test_a_claimed_control_fails_on_its_lookup(
    name: str, change: dict[str, Any], problem: str
) -> None:
    spec = next(s for s in ev.EVIDENCE_CONTROLS if s.name.startswith(name))
    record = _as_expected(spec)
    record["evidence"].update(change)
    (outcome,) = [
        o for o in ev.check_evidence_controls({spec.key: record}) if o.name == spec.name
    ]
    assert not outcome.passed and problem in outcome.detail


def test_an_evidence_proposal_of_the_album_artist_fails_its_control() -> None:
    spec = next(s for s in ev.EVIDENCE_CONTROLS if s.name.startswith("E18-"))
    record = _as_expected(spec)
    record["evidence"]["decision"]["mb_values"] = [
        # main's evidence rule: the album artist where a credit is missing,
        # which here means everywhere (the release_values mutant's shape).
        [rel, name, spec.release_artist if name == "artist" else value]
        for rel, name, value in record["evidence"]["decision"]["mb_values"]
    ]
    (outcome,) = [
        o for o in ev.check_evidence_controls({spec.key: record}) if o.name == spec.name
    ]
    assert not outcome.passed and "evidence proposes artists" in outcome.detail


def test_records_that_match_the_table_pass() -> None:
    records = {s.key: _as_expected(s) for s in ev.EVIDENCE_CONTROLS}
    outcomes = ev.check_evidence_controls(records)
    assert [o.name for o in outcomes] == list(ev.CONTROL_NAMES)
    assert all(o.passed for o in outcomes), [o for o in outcomes if not o.passed]
    ev.require_controls(outcomes)


@pytest.mark.parametrize("always", ["auto_fix", "hold"])
def test_an_always_the_same_decision_cannot_pass(always: str) -> None:
    records = {s.key: _as_expected(s, always) for s in ev.EVIDENCE_CONTROLS}
    outcomes = ev.check_evidence_controls(records)
    assert not all(o.passed for o in outcomes)
    with pytest.raises(HarnessCannotFail):
        ev.require_controls(outcomes)


@pytest.mark.parametrize(
    ("name", "change", "problem"),
    [
        ("E13-", {"mb_calls": ["get_release_by_id"] * 2}, "2 release lookups"),
        ("E16-", {"mb_calls": ["get_release_by_id"]}, "1 release lookups"),
        ("E16-", {"http_codes": []}, "http_codes []"),
        ("E13-", {"tier": "none"}, "tier 'none'"),
    ],
)
def test_a_tier_two_control_fails_on_its_cost_or_tier(
    name: str, change: dict[str, Any], problem: str
) -> None:
    spec = next(s for s in ev.EVIDENCE_CONTROLS if s.name.startswith(name))
    record = _as_expected(spec)
    record["evidence"].update(change)
    (outcome,) = [
        o for o in ev.check_evidence_controls({spec.key: record}) if o.name == spec.name
    ]
    assert not outcome.passed and problem in outcome.detail


def _direct(**m2: Any) -> dict[str, Any]:
    m1 = {
        "source": "mbid",
        "candidates": 1,
        "best": ev._mbid(84051),
        "evidence": 1.0,
        "mb_calls": ["get_release_by_id"],
        "log": [f"Release scoring: chose {ev._mbid(84051)} ... candidates=1 via=mbid"],
    }
    gone = {
        "error_type": "NoReleaseFoundError",
        "error": "none of the files' release MBIDs resolved",
        "mb_calls": ["get_release_by_id"],
        "http_codes": [404],
        **m2,
    }
    return {"M1-rank-by-mbid": m1, "M2-rank-by-mbid-gone": gone}


def test_the_direct_calls_pass_as_specified() -> None:
    assert all(o.passed for o in ev.check_direct_calls(_direct()))


def test_a_404_escaping_as_release_not_found_fails_m2() -> None:
    # Positive control (d)'s shape: ReleaseNotFoundError is a TaggingError,
    # so only the exact type name can catch it.
    outcomes = ev.check_direct_calls(_direct(error_type="ReleaseNotFoundError"))
    assert [o.passed for o in outcomes] == [True, False]
    assert "expected NoReleaseFoundError" in outcomes[1].detail


def test_a_bare_tagging_error_fails_m2() -> None:
    # KAMP-874: the untyped error a tree before the typed errors raises.
    outcomes = ev.check_direct_calls(_direct(error_type="TaggingError"))
    assert [o.passed for o in outcomes] == [True, False]


def test_a_tree_without_rank_by_mbid_is_named_and_never_passes() -> None:
    results = {c.name: {"missing": True} for c in ev.DIRECT_CALLS}
    outcomes = ev.check_direct_calls(results)
    assert [o.detail for o in outcomes] == [ev.MISSING_RANK_BY_MBID] * 2
    assert not any(o.passed for o in outcomes)
    assert [o.passed for o in ev.check_direct_calls({})] == [False, False]


def test_a_hold_with_musicbrainz_values_fails_its_control() -> None:
    spec = next(s for s in ev.EVIDENCE_CONTROLS if s.name.startswith("E5-"))
    record = _as_expected(spec)
    record["evidence"]["decision"]["mb_values"] = [["01.mp3", "title", "x"]]
    (outcome,) = [
        o for o in ev.check_evidence_controls({spec.key: record}) if o.name == spec.name
    ]
    assert not outcome.passed and "carries MusicBrainz values" in outcome.detail


# ------------------------------------------------------------ the report


def _ref(mbid: str) -> AlbumReference:
    return AlbumReference(ReferenceInfo(True, 0.9, ""), [], release_id=mbid)


def test_the_summary_counts_outcomes_reasons_and_what_was_not_measured() -> None:
    albums = [
        ev.EvidenceAlbum("a", _record("auto_fix"), _ref("m1")),
        ev.EvidenceAlbum("b", _record("auto_fix"), _ref("other")),
        ev.EvidenceAlbum("c", _record("hold", reasons=("incomplete_tracklist",)), None),
        ev.EvidenceAlbum(
            "d", _record("hold", codes=(400,), old="quarantined: lookup failed")
        ),
        ev.EvidenceAlbum(
            "e", _record("hold", called=False, old="skipped-already-tagged")
        ),
        ev.EvidenceAlbum("f", _record("exempt")),
        ev.EvidenceAlbum(
            "g", _record("hold", reasons=("no_match_found",), tier="none")
        ),
    ]
    s = ev.evidence_summary(albums)
    assert (s["albums"], s["measured"], s["exempt"]) == (7, 4, 1)
    assert s["outcomes"] == {"auto_fix": 2, "fix_and_flag": 0, "hold": 2}
    assert s["not_measured"] == {"cache miss": 1, "no candidate path": 1}
    assert "unranked" not in s  # KAMP-874: no path produces the tier
    assert s["reasons"] == {"incomplete_tracklist": 1, "no_match_found": 1}
    assert s["reference_agreement"]["auto_fix"] == {"agree": 1, "disagree": 1}
    assert s["reference_agreement"]["hold"] == {"no_reference": 2}
    assert s["old_gate_vs_outcome"]["skipped-already-tagged"] == {
        "not measured: no candidate path": 1
    }
    assert s["best_score_histogram"]["auto_fix"] == {"0.9-1.0": 2}
    assert s["holds_with_musicbrainz_values"] == 0
    md = ev.evidence_markdown(s, [])
    assert "Measured: 4. Not measured: 2 (cache miss 1, no candidate path 1)" in md
    assert "provisional" in md
    assert ev.albums_csv(albums).splitlines()[0].startswith("album_key,status,reasons")


# ------------------------------------------------------------ the run


def _opts(tmp_path: Path, **kw: Any) -> RunOptions:
    prod = tmp_path / "prod"
    production = ProductionPaths(prod / "state", prod / "Music", prod / "Incoming")
    for d in (production.state_dir, production.library, production.watch_folder):
        assert d is not None
        d.mkdir(parents=True)
    source = tmp_path / "source"
    source.mkdir()
    return RunOptions(
        source=source,
        cache=tmp_path / "cache",
        offline=True,
        production=production,
        child_timeout=600,
        **kw,
    )


def test_a_tree_without_the_module_is_refused_not_failed(tmp_path: Path) -> None:
    tree = tmp_path / "old-tree"
    (tree / "kamp_core").mkdir(parents=True)
    opts = _opts(tmp_path, code_dir=tree)
    assert ev.run_evidence(opts, tmp_path / "scratch") == 2
    assert not (tmp_path / "scratch").exists()


def test_the_cli_selects_the_mode_and_refuses_mixing_it(tmp_path: Path) -> None:
    assert cli(["run", "--states", "original,evidence", "--recheck"]) == 2
    assert (
        cli(
            [
                "run",
                "--states",
                "original,evidence",
                "--transform",
                "kamp_core.album_normalizer:harness_transform",
            ]
        )
        == 2
    )


@real_child
def test_every_control_comes_out_as_specified_in_a_guarded_child(
    tmp_path: Path,
) -> None:
    opts = _opts(tmp_path, code_dir=REPO_ROOT)
    assert ev.run_evidence(opts, tmp_path / "scratch") == 0
    summary = json.loads(
        (tmp_path / "scratch" / "report" / "evidence.json").read_text(encoding="utf-8")
    )
    assert [c["result"] for c in summary["controls"]] == ["PASS"] * (
        len(ev.EVIDENCE_CONTROLS) + len(ev.DIRECT_CALLS)
    )
    assert summary["albums"] == 0  # no fixture given: controls only
