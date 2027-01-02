"""KAMP-861: the broker daemon harness's checks stay able to fail.

The harness itself starts real daemons (a few minutes per tree), so it is
a manual step (scripts/harness/README.md). This pins what keeps it
meaningful: each mutant's edit matches exactly once, each control is
expected to fail something, and the pure checks fail on the shapes the
controls produce.
"""

from __future__ import annotations

from pathlib import Path

from musicbrainzngs import mbxml

from kamp_core.release_scoring import fully_described, is_conclusive, rank_releases
from kamp_daemon.ext.builtin.musicbrainz import observed_tracks
from kamp_daemon.tagger import read_track_metadata_from_file
from scripts.harness.examples import kamp861_mb_broker as k861
from scripts.harness.isolation import REPO_ROOT
from scripts.harness.tagcompare.evidence import _mbid


def test_each_mutant_edit_matches_exactly_once() -> None:
    for label, (path, old, new) in k861.MUTANTS.items():
        text = (REPO_ROOT / path).read_text(encoding="utf-8")
        assert text.count(old) == 1 and old != new, label


def test_every_control_fails_something_and_the_branch_nothing() -> None:
    assert k861.EXPECTED_FAILURES["branch"] == set()
    assert set(k861.EXPECTED_FAILURES) == {"branch", k861.MAIN_TREE, *k861.MUTANTS}
    for tree, names in k861.EXPECTED_FAILURES.items():
        assert names <= set(k861.CHECKS), tree
        if tree != "branch":
            assert names, tree


def test_the_albums_are_distinct_and_in_the_catalogue() -> None:
    albums = [s.album for s in k861.SPECS]
    assert len(set(albums)) == len(albums) == 7
    assert {r["title"] for r in k861.catalogue().releases.values()} == set(albums)


def test_an_import_still_asks_about_every_track(tmp_path: Path) -> None:
    # KAMP-894: an album its first search settles is two requests, over
    # before a picker can jump the queue or the broker can be killed.
    for spec in (k861.SPECS[1], k861.SPECS[5]):
        k861.write_album(spec, tmp_path / spec.album)
        files = sorted((tmp_path / spec.album).glob("*.mp3"))
        observed = observed_tracks([read_track_metadata_from_file(f) for f in files])
        xml = k861.catalogue().release_xml(_mbid(spec.release))
        raw = mbxml.parse_message(xml)["release"]
        best = rank_releases(observed, [raw]).best
        assert best.evidence == 1.0  # the decision is what it was
        assert fully_described(observed) and not is_conclusive(observed, raw, best)


def _line(t: str, msg: str) -> str:
    return f"2026-12-29 10:00:{t}  DEBUG     kamp_daemon.mb_broker  {msg}"


def test_rate_needs_a_real_burst_and_one_second_gaps() -> None:
    assert k861.check_rate([0.0, 1.0, 2.0, 3.0], 4).passed
    assert not k861.check_rate([0.0, 1.0, 1.3, 2.3], 4).passed  # two clients
    assert not k861.check_rate([0.0, 1.0, 2.0, 3.0], 1).passed  # no overlap
    assert not k861.check_rate([0.0, 1.0], 4).passed  # too few to judge


def test_overlap_counts_pipelines_running_at_once() -> None:
    lines = [
        _line("00", "Pipeline started for /w/Broker Check One"),
        _line("01", "Pipeline started for /w/Broker Check Two"),
        _line("05", "Moved /w/Broker Check One/01.mp3 → /l/x"),
        _line("09", "Moved /w/Broker Check Two/01.mp3 → /l/y"),
        _line("10", "Pipeline started for /w/Broker Check Three"),
    ]
    albums = ["Broker Check One", "Broker Check Two", "Broker Check Three"]
    assert k861.pipelines_overlap(lines, albums) == 2


def _enq(seq: int, prio: int) -> str:
    return _line("00", f"mb-broker: enqueued seq={seq} priority={prio} fn=f depth=1")


def _served(seq: int, waited: float = 0.5) -> str:
    return _line("00", f"mb-broker: served seq={seq} waited={waited:.2f}s took=0.1s")


def test_priority_passes_when_the_picker_goes_next() -> None:
    lines = [_enq(1, 1), _enq(2, 1), _enq(3, 1), _enq(4, 0)]
    lines += [_served(1), _served(4, 0.9), _served(2), _served(3)]
    assert k861.check_priority(lines).passed


def test_priority_fails_when_the_picker_waits_behind_the_queue() -> None:
    # The FIFO mutant's shape: batch 2 and 3 are served before the picker.
    lines = [_enq(1, 1), _enq(2, 1), _enq(3, 1), _enq(4, 0)]
    lines += [_served(1), _served(2), _served(3), _served(4, 2.0)]
    outcome = k861.check_priority(lines)
    assert not outcome.passed and "waited behind batch [1, 2, 3]" in outcome.detail


def test_priority_fails_without_a_broker_or_on_a_slow_picker() -> None:
    assert not k861.check_priority([]).passed  # origin/main: nothing enqueued
    slow = [_enq(1, 0), _served(1, 3.0)]
    assert "waited 3.00s" in k861.check_priority(slow).detail


def test_the_broker_pid_is_read_from_the_supervisor_line() -> None:
    lines = [
        _line("00", "MusicBrainz broker started pid=41"),
        _line("05", "MusicBrainz broker exited code=-9; restarting in 1s"),
        _line("07", "MusicBrainz broker started pid=57"),
    ]
    assert k861.broker_pids(lines) == [41, 57]
