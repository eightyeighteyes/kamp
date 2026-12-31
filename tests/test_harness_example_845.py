"""KAMP-845: the Review API daemon harness stays able to fail.

A ``--controls`` run is seven daemon runs, so it is a manual step
(scripts/harness/README.md). This pins what keeps it meaningful: each
mutant's edit still matches exactly once in the file it names, every
control is expected to fail named checks, and the fixtures carry the
damage each row relies on.
"""

from __future__ import annotations

from pathlib import Path

from kamp_core.album_tags import TrackTags
from kamp_core.tag_reader import read_track_tags
from scripts.harness.examples import kamp845_review_api as k845
from scripts.harness.isolation import REPO_ROOT
from scripts.harness.tagcompare.evidence import _mbid


def test_each_mutant_edit_matches_exactly_once() -> None:
    for label, edits in k845.MUTANTS.items():
        for path, old, new in edits:
            text = (REPO_ROOT / path).read_text(encoding="utf-8")
            assert text.count(old) == 1 and old != new, (label, old[:60])


def test_every_control_fails_named_checks_and_the_branch_none() -> None:
    assert k845.EXPECTED_FAILURES["branch"] == set()
    assert set(k845.EXPECTED_FAILURES) == {"branch", *k845.MUTANTS, k845.KNOB_OFF}
    for tree, names in k845.EXPECTED_FAILURES.items():
        assert names <= set(k845.CHECKS), tree
        if tree != "branch":
            assert names, tree


def test_the_fixtures_carry_their_damage(tmp_path: Path) -> None:
    def tags(spec: k845.EvidenceControl) -> list[TrackTags]:
        dest = tmp_path / spec.album
        k845.write_album(spec, dest)
        return [read_track_tags(p, p.name) for p in sorted(dest.iterdir())]

    rf = tags(k845.RF)
    assert [t.date for t in rf].count("1987") == 1
    for spec in k845.ALBUMS:
        files = tags(spec)
        assert len(files) == spec.tracks
        assert {t.release_mbid for t in files} == {""}


def test_only_the_unstored_release_is_forced() -> None:
    assert k845.forced_status(f"/ws/2/release/{k845.UNSTORED}?inc=x") == 503
    assert k845.forced_status(f"/ws/2/release/{_mbid(k845.RA.release)}") == 0
    releases = set(k845.catalogue().releases)
    assert k845.UNSTORED not in releases
    assert _mbid(k845.RN.release) not in releases
    assert all(_mbid(s.release) in releases for s in k845.CATALOGUED)
