"""KAMP-862: the pipeline-decides daemon harness stays able to fail.

A ``--controls`` run is eighteen daemon runs (most of an hour), so it is a
manual step (scripts/harness/README.md). This pins what keeps it meaningful:
each mutant's edit still matches exactly once in the file it names, every
tree is expected to fail named checks, and the fixtures carry the damage
each row relies on.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from kamp_core.album_tags import TrackTags
from kamp_core.tag_reader import read_track_tags
from scripts.harness.examples import kamp862_pipeline_decides as k862
from scripts.harness.isolation import REPO_ROOT
from scripts.harness.tagcompare.evidence import _mbid
from scripts.harness.tagcompare.mbcache import CacheRequest


def test_each_mutant_edit_matches_exactly_once() -> None:
    for label, edits in k862.MUTANTS.items():
        for path, old, new in edits:
            text = (REPO_ROOT / path).read_text(encoding="utf-8")
            assert text.count(old) == 1 and old != new, (label, old[:60])


def test_every_tree_has_its_expected_failures_and_the_branch_none() -> None:
    assert k862.EXPECTED_FAILURES["branch"] == set()
    assert set(k862.EXPECTED_FAILURES) == {
        "branch",
        *k862.MUTANTS,
        k862.KNOB_OFF,
        k862.MAIN_TREE,
        k862.SPRINT1_TREE,
    }
    for tree, names in k862.EXPECTED_FAILURES.items():
        assert names <= set(k862.CHECKS), tree
        if tree != "branch":
            assert names, tree


def test_every_row_and_cycle_check_is_some_tree_s_target() -> None:
    targeted = {n for names in k862.EXPECTED_FAILURES.values() for n in names}
    assert targeted == set(k862.CHECKS)


def test_the_fixtures_carry_their_damage(tmp_path: Path) -> None:
    def tags(spec: k862.EvidenceControl) -> list[TrackTags]:
        dest = tmp_path / spec.album
        k862.write_album(spec, dest)
        return [read_track_tags(p, p.name) for p in sorted(dest.iterdir())]

    h2 = tags(k862.H2)
    assert [t.date for t in h2].count("1987") == 1
    assert [t.album for t in h2].count("") == 1
    assert {t.track_total for t in h2} == {None}
    assert [t.read_ok for t in tags(k862.H4)] == [True] * 4 + [False]
    for spec in k862.CLAIMED:
        assert {t.release_mbid for t in tags(spec)} == {_mbid(spec.release)}
    assert {t.release_mbid for t in tags(k862.H1)} == {""}
    assert all(t.title == t.title.lower() for t in tags(k862.H5))
    assert all(" Unlisted " in t.title for t in tags(k862.H6))
    assert {t.artist for t in tags(k862.H8)} == {"Various Artists"}


def test_a_search_by_album_name_alone_counts_as_a_search() -> None:
    # KAMP-894: the rank-by-search mutant's H5 is settled by one release
    # search, which has to show as a search for H5 to fail.
    def count(path: str) -> int:
        server = SimpleNamespace(requests=[CacheRequest(path, "ua")])
        return k862._searches_for(cast(Any, server), k862.H5)

    name = k862.H5.album.lower().replace(" ", "+")
    assert count(f"/ws/2/release/?limit=100&query=release%3A%28{name}%29") == 1
    assert count(f"/ws/2/recording/?limit=3&query=release%3A%28{name}%29") == 1
    assert count(f"/ws/2/release/{_mbid(k862.H5.release)}?inc={name}") == 0


def test_only_h7_and_h7b_lookups_are_forced() -> None:
    assert k862.forced_status(f"/ws/2/release/{_mbid(k862.H7.release)}?inc=x") == 503
    assert k862.forced_status(f"/ws/2/release/{_mbid(k862.H7B.release)}") == 400
    assert k862.forced_status(f"/ws/2/release/{_mbid(k862.H5.release)}") == 0
    assert k862.forced_status("/ws/2/recording?query=x") == 0
    # H3 and H10 are not in the catalogue; every other row is.
    releases = set(k862.catalogue().releases)
    assert _mbid(k862.H3.release) not in releases
    assert _mbid(k862.H10.release) not in releases
    assert _mbid(k862.H1.release) in releases
