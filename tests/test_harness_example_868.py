"""KAMP-868: the same-song re-import harness stays able to fail.

The harness starts real daemons (minutes per tree), so it is a manual step
(scripts/harness/README.md). This pins what keeps it meaningful: each
mutant's edits match exactly once at HEAD, every control is expected to
fail something, and the pure checks fail on the shapes the controls
produce. A check that cannot run is a FAIL, never a skip.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from kamp_core.tag_reader import read_track_tags
from scripts.harness.examples import kamp868_same_song_user as k868
from scripts.harness.isolation import REPO_ROOT

A = k868.SPEC_A
USER = {"artist", "genre", "label", "release_date"}


def test_each_mutant_edit_matches_exactly_once() -> None:
    for label, edits in k868.MUTANTS.items():
        assert edits, label
        for path, old, new in edits:
            text = (REPO_ROOT / path).read_text(encoding="utf-8")
            assert text.count(old) == 1 and old != new, (label, old)


def test_every_control_fails_something_and_the_branch_nothing() -> None:
    assert k868.EXPECTED_FAILURES["branch"] == set()
    # KAMP-874: main has KAMP-868, so it is a regression guard like the branch.
    assert k868.EXPECTED_FAILURES[k868.MAIN_TREE] == set()
    assert set(k868.EXPECTED_FAILURES) == {"branch", k868.MAIN_TREE, *k868.MUTANTS}
    for tree, names in k868.EXPECTED_FAILURES.items():
        assert names <= set(k868.CHECKS), tree
        if tree not in ("branch", k868.MAIN_TREE):
            assert names, tree


def test_the_lookup_album_is_the_only_one_in_the_catalogue() -> None:
    releases = k868.catalogue().releases
    assert [r["title"] for r in releases.values()] == [A.album]
    assert k868.RELEASE_Y in releases and k868.RELEASE_X not in releases
    assert not set(k868.TAGGED_RELEASES) & {A.album}


def _track(i: int, tid: int | None = None, **kw: Any) -> dict[str, Any]:
    t: dict[str, Any] = {
        "id": tid or i,
        "title": A.title(i),
        "artist": k868.EDIT_ARTIST if i == 2 else A.release_artist,
        "genre": "; ".join(sorted(k868.EDIT_GENRES)),
        "label": k868.EDIT_LABEL,
        "release_date": k868.EDIT_DATE,
        "mb_release_id": k868.RELEASE_Y,
        "sources": {
            **{f: "user" for f in USER - ({"artist"} if i != 2 else set())},
            "title": "mb",
            "mb_release_id": "mb",
        },
    }
    t.update(kw)
    return t


def _files(**over: Any) -> dict[str, dict[str, Any]]:
    out = {}
    for i in range(1, 6):
        out[A.title(i)] = {
            "artist": k868.EDIT_ARTIST if i == 2 else A.release_artist,
            "genres": list(k868.EDIT_GENRES),
            "label": k868.EDIT_LABEL,
            "release_date": k868.EDIT_DATE,
        }
    for title, fields in over.items():
        out[title].update(fields)
    return out


IDS = {A.title(i): i for i in range(1, 5)}
RECORDINGS = {A.title(i): k868.recording_id(i) for i in range(1, 5)}


def test_u1_passes_the_kept_shape() -> None:
    assert k868.check_u1(
        [_track(i) for i in range(1, 6)], _files(), IDS, RECORDINGS
    ).passed


def test_u1_fails_mains_shape_the_import_replaced_the_edits() -> None:
    tracks = [
        _track(i, label="Import", sources={"label": "mb", "title": "mb"})
        for i in range(1, 6)
    ]
    assert not k868.check_u1(tracks, _files(), IDS, RECORDINGS).passed


def test_u1_fails_a_duplicate_a_new_id_or_a_bonus_without_the_set() -> None:
    dup = [_track(i) for i in range(1, 6)] + [_track(1, tid=99)]
    assert not k868.check_u1(dup, _files(), IDS, RECORDINGS).passed
    moved = [_track(i, tid=i + 10) for i in range(1, 6)]
    assert not k868.check_u1(moved, _files(), IDS, RECORDINGS).passed
    bonus = [_track(i) for i in range(1, 5)] + [
        _track(5, label="Import", sources={"title": "mb"})
    ]
    assert not k868.check_u1(bonus, _files(), IDS, RECORDINGS).passed


def test_u1_fails_a_record_the_file_does_not_hold() -> None:
    # The read-back mutant's shape: the DB claims two genres, the file one.
    one = _files(**{A.title(1): {"genres": ["Edited Jazz"]}})
    assert not k868.check_u1(
        [_track(i) for i in range(1, 6)], one, IDS, RECORDINGS
    ).passed


def test_u1_fails_when_the_first_import_lost_its_recording_ids() -> None:
    # KAMP-862 began holding the incomplete first drop, so A stopped getting
    # recording ids and nothing said so until a control failed.
    kept = [_track(i) for i in range(1, 6)]
    for lost in ({}, {**RECORDINGS, A.title(2): ""}):
        outcome = k868.check_u1(kept, _files(), IDS, lost)
        assert not outcome.passed and "recording id" in outcome.detail


def test_only_the_first_drop_of_the_lookup_album_carries_its_recording_ids(
    tmp_path: Path,
) -> None:
    def ids(root: Path) -> list[str]:
        return [read_track_tags(p).recording_mbid for p in sorted(root.iterdir())]

    for name in ("first", "again"):
        (tmp_path / name).mkdir()
    k868.write_lookup_album(tmp_path / "first", 4, recordings=True)
    k868.write_lookup_album(tmp_path / "again", 5)
    assert ids(tmp_path / "first") == list(RECORDINGS.values())
    assert ids(tmp_path / "again") == [""] * 5  # the lookup must write them
    media = k868.catalogue().releases[k868.RELEASE_Y]["media"]
    served = [t["recording_id"] for m in media for t in m["tracks"]]
    assert served == [k868.recording_id(i) for i in range(1, 6)]


def test_u2_needs_one_track_with_the_user_artist() -> None:
    title = "Keep Check Bravo Song 1"
    kept = {
        "id": 1,
        "title": title,
        "artist": k868.EDIT_ARTIST,
        "sources": {"artist": "user"},
    }
    assert k868.check_u2([kept], title).passed
    assert not k868.check_u2([kept, dict(kept, id=2)], title).passed  # " (2)"
    lost = dict(kept, artist="Keep Check Band", sources={})
    assert not k868.check_u2([lost], title).passed


def test_a_guard_check_that_could_not_run_fails() -> None:
    assert k868.check_label(k868.U3A, ["X", "X"], "X", None).passed
    assert not k868.check_label(k868.U3A, ["X", "Y"], "X", None).passed
    assert not k868.check_label(k868.U3A, ["X"], "X", "no sale id").passed
    assert not k868.check_label(k868.U3B, [], "X", None).passed


def test_quiet_fails_on_a_scan_or_a_pipeline() -> None:
    assert k868.check_quiet(["something else"], 30).passed
    assert not k868.check_quiet(["... Pipeline started for /w/loop-1"], 30).passed
    assert not k868.check_quiet(["Library change detected — triggering"], 30).passed


def test_unchanged_needs_something_to_compare_and_names_the_change() -> None:
    before = {"tracks": {"1": {"label": "L", "genre": "G"}}}
    assert k868.check_unchanged(k868.U5, before, before).passed
    after = {"tracks": {"1": {"label": "M", "genre": "G"}}}
    outcome = k868.check_unchanged(k868.U5, before, after)
    assert not outcome.passed and ".tracks.1.label: 'L' -> 'M'" in outcome.detail
    assert not k868.check_unchanged(k868.U5, {}, {}).passed


def test_only_the_art_cache_buster_is_left_out() -> None:
    # art_version is the album's newest file mtime: os.utime moves it.
    row = {"art_version": 1.0, "album_art_version": 2.0, "label": "L"}
    assert k868._without_mtime(row) == {"label": "L"}


def test_u6_release_id_and_kept_fields() -> None:
    tracks = [_track(i) for i in range(1, 6)]
    assert k868.check_release(tracks).passed
    assert k868.check_kept_after_u6(tracks).passed
    x = [_track(i, mb_release_id=k868.RELEASE_X) for i in range(1, 6)]
    assert not k868.check_release(x).passed
    assert not k868.check_release([]).passed
    lost = [_track(i, sources={"mb_release_id": "mb"}) for i in range(1, 6)]
    assert not k868.check_kept_after_u6(lost).passed
