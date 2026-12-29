"""KAMP-839: the tag-compare harness's evidence mode.

Pure checks of the control table, the "not measured" rule and the report,
plus one real run of the fifteen controls in a guarded child against the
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
        if rel["id"] != ev._mbid(ev.TWIN_RELEASE)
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
        "not measured: no candidate path",
    }
    # Every one of the seven, and every internal code, has a control, except
    # unranked_match: since KAMP-861 no pipeline path produces an unranked
    # choice (tier 2 is ranked), so no album can reach it. Its unit tests in
    # test_album_evidence.py keep it covered until KAMP-862 removes it.
    seen = {r for s in ev.EVIDENCE_CONTROLS for r in s.reasons}
    assert seen == {r.value for r in ae.Reason} - {"unranked_match"}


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
    assert all(t.release_mbid for t in tracks("E15-already-tagged"))
    assert not any(
        t.release_mbid for n in by_name if not n.startswith("E15-") for t in tracks(n)
    )
    clean = audio_files(tmp_path / by_name["E1-clean"].key)[0]
    late = audio_files(tmp_path / by_name["E6-lengths-off"].key)[0]
    gap = (
        mutagen.mp3.MP3(str(late)).info.length - mutagen.mp3.MP3(str(clean)).info.length
    )
    assert gap == pytest.approx(40, abs=0.5)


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
    if spec.name.startswith("E13-"):
        extra["tier"] = "ranked"
    mb = [["01.mp3", "title", "x"]] if status in ("auto_fix", "fix_and_flag") else []
    record = _record(
        status if status in ev.OUTCOMES or status == "exempt" else "hold",
        codes=(400,) if status == "not measured: cache miss" else (),
        called=status != "not measured: no candidate path",
        reasons=spec.reasons if outcome is None else (),
        mb_values=mb,
        **extra,
    )
    record["evidence"]["match"]["margin"] = 0.0 if spec.name.startswith("E2-") else 0.2
    if spec.name.startswith("E12-"):
        record["evidence"]["decision"]["kept_user_fields"] = [
            [ev._file_name(spec, 1), "title"]
        ]
    return record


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
            "g", _record("hold", reasons=("unranked_match",), tier="unranked")
        ),
    ]
    s = ev.evidence_summary(albums)
    assert (s["albums"], s["measured"], s["exempt"]) == (7, 4, 1)
    assert s["outcomes"] == {"auto_fix": 2, "fix_and_flag": 0, "hold": 2}
    assert s["not_measured"] == {"cache miss": 1, "no candidate path": 1}
    assert s["unranked"] == 1
    assert s["reasons"] == {"incomplete_tracklist": 1, "unranked_match": 1}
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
    assert [c["result"] for c in summary["controls"]] == ["PASS"] * len(
        ev.EVIDENCE_CONTROLS
    )
    assert summary["albums"] == 0  # no fixture given: controls only
