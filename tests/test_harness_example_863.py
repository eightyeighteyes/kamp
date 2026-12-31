"""KAMP-863: the Re-check evidence daemon harness stays able to fail.

A ``--controls`` run is eight daemon runs, so it is a manual step
(scripts/harness/README.md). This pins what keeps it meaningful: each
mutant's edit still matches exactly once in the file it names, every
control is expected to fail named checks, and the fixtures carry the
damage each row relies on.
"""

from __future__ import annotations

from pathlib import Path

from kamp_core.album_tags import TrackTags
from kamp_core.tag_reader import read_track_tags
from scripts.harness.examples import kamp863_recheck_evidence as k863
from scripts.harness.isolation import REPO_ROOT
from scripts.harness.tagcompare.evidence import _mbid


def test_each_mutant_edit_matches_exactly_once() -> None:
    for label, edits in k863.MUTANTS.items():
        for path, old, new in edits:
            text = (REPO_ROOT / path).read_text(encoding="utf-8")
            assert text.count(old) == 1 and old != new, (label, old[:60])


def test_every_control_fails_named_checks_and_the_branch_none() -> None:
    assert k863.EXPECTED_FAILURES["branch"] == set()
    assert set(k863.EXPECTED_FAILURES) == {"branch", k863.MAIN_TREE, *k863.MUTANTS}
    for tree, names in k863.EXPECTED_FAILURES.items():
        assert names <= set(k863.CHECKS), tree
        if tree != "branch":
            assert names, tree


def test_the_fixtures_carry_their_damage(tmp_path: Path) -> None:
    def tags(spec: k863.EvidenceControl) -> list[TrackTags]:
        dest = tmp_path / spec.album
        k863.write_album(spec, dest)
        return [read_track_tags(p, p.name) for p in sorted(dest.iterdir())]

    for spec in k863.ALBUMS:
        files = tags(spec)
        assert len(files) == spec.tracks
        assert {t.recording_mbid for t in files} == {""}
        claimed = {_mbid(spec.release)} if spec in k863.CLAIMED else {""}
        assert {t.release_mbid for t in files} == claimed
        dated = [t.date for t in files].count("1987")
        assert dated == (1 if spec in k863.DATED_1987 else 0)
    assert all(t.title == t.title.lower() for t in tags(k863.C4))


def test_the_unit_order_puts_c1_first() -> None:
    # E6 relies on the CLI previewing C1 before every other album.
    assert sorted(s.album for s in k863.ALBUMS)[0] == k863.C1.album


def test_only_c7_is_forced_and_only_when_armed() -> None:
    forcing = k863.Forcing()
    key = f"/ws/2/release/{_mbid(k863.C7.release)}?inc=x"
    assert forcing(key) == 0
    forcing.armed = True
    assert forcing(key) == 503
    assert forcing(f"/ws/2/release/{_mbid(k863.C4.release)}") == 0
    releases = set(k863.catalogue().releases)
    assert _mbid(k863.C3.release) not in releases
    assert all(_mbid(s.release) in releases for s in k863.CATALOGUED)
