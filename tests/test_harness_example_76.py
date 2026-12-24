"""KAMP-76: the release-choice harness's controls stay meaningful.

The harness itself runs four real tag-compare runs (minutes), so it is a
manual step; this pins what makes its controls able to fail: each mutant's
edit still matches exactly once, the expected failures name real scenarios,
and the source albums really carry the lengths the duration check needs.
"""

from __future__ import annotations

from pathlib import Path

import mutagen.mp3

from scripts.harness.examples import kamp76_release_choice as k76
from scripts.harness.isolation import REPO_ROOT
from scripts.harness.tagcompare.reader import audio_files


def test_each_mutant_edit_matches_exactly_once() -> None:
    text = (REPO_ROOT / k76.MUTANT_FILE).read_text(encoding="utf-8")
    for old, new in k76.MUTANTS.values():
        assert text.count(old) == 1 and old != new


def test_every_control_is_expected_to_fail_something_real() -> None:
    assert k76.EXPECTED_FAILURES["branch"] == set()
    for tree, names in k76.EXPECTED_FAILURES.items():
        assert names <= set(k76.SCENARIOS), tree
        if tree != "branch":
            assert names, tree
    assert set(k76.EXPECTED_FAILURES) == {"branch", "main", *k76.MUTANTS}


def test_the_source_albums_have_real_lengths_and_no_mbids(tmp_path: Path) -> None:
    root = k76.build_source(tmp_path)
    files = audio_files(root)
    assert len(files) == 5 * len(k76.ALBUMS)
    for f in files:
        assert mutagen.mp3.MP3(str(f)).info.length > 40
        assert not any(
            k.startswith("TXXX:MusicBrainz") for k in mutagen.mp3.MP3(str(f)).tags or {}
        )
