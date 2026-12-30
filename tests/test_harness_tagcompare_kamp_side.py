"""KAMP-834: the real Kamp pipeline in a guarded child, end to end, no network.

MusicBrainz is the loopback stand-in behind the harness cache. The refusal
self-test aims at a probe listener the test owns, never at 47483.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from kamp_core.album_tags import TrackTags
from scripts.harness.isolation import REPO_ROOT, ScratchLayout
from scripts.harness.tagcompare.kamp_side import run_child
from scripts.harness.tagcompare.mbcache import CacheServer, MusicBrainzCache
from scripts.harness.tagcompare.reader import (
    audio_files,
    read_tags,
    write_fake_mp3,
    write_mp3_tags,
)
from scripts.harness.tagcompare.stamp import write_stamp
from scripts.harness.tagcompare.standin import Catalogue, StandInMusicBrainz

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="the real-child run is exercised on macOS/Linux; on Windows the"
    " harness's process-group teardown and sitecustomize marker path are"
    " covered by test_harness_site/test_harness_process only",
)

TITLES = ["Opening Lines", "Second Thoughts", "Don't Look Back", "Closing Time"]
ITEM = "001 - Clean Single Disc"


def _album(watch: Path) -> None:
    for i, title in enumerate(TITLES, start=1):
        path = watch / ITEM / f"{i:02d} {title}.mp3"
        write_fake_mp3(path)
        write_mp3_tags(
            path,
            TrackTags(
                rel_path="",
                album="Clean Single Disc",
                album_artist="Synthetic Band",
                artist="Synthetic Band",
                title=title,
                track_number=i,
            ),
        )
        write_stamp(path, f"001-{i:02d}")


def test_the_pipeline_tags_and_moves_an_album_in_a_guarded_child(
    tmp_path: Path,
) -> None:
    layout = ScratchLayout(tmp_path / "run").create()
    _album(layout.watch)
    with (
        StandInMusicBrainz(Catalogue.load()) as upstream,
        MusicBrainzCache(
            tmp_path / "cache",
            upstream=upstream.url,
            user_agent="kamp-tagcompare-test/0 ( harness-test )",
            min_interval=0.0,
        ) as cache,
        CacheServer(cache) as server,
    ):
        result = run_child(layout, REPO_ROOT, cache_port=server.port, items=[ITEM])

    assert result.exit_code == 0, result.log[-3000:]
    assert result.marker_ok
    assert result.probe_connections == 0  # the self-test never reached it
    # KAMP-836: the missing totals become the file count (4) before the lookup.
    # KAMP-76: the child records the scored choice. Four files: the
    # four-track edition beats the six-track one on track count alone (the
    # fake MP3s have no length, so duration is unknown). KAMP-862: unknown
    # durations are never confident, so the match is written and flagged.
    assert result.outcomes == [
        {
            "item": ITEM,
            "outcome": "fixed-and-flagged",
            "error": "",
            "local_repair": "4",
            "release_score": {
                "mbid": "00000000-0000-4000-8000-000000000101",
                "score": 1.0,
                "margin": 0.06,
                "candidates": 2,
                "close_runner_up": False,
            },
        }
    ]
    # Every MusicBrainz request went through the cache to the stand-in.
    assert cache.stats.upstream_calls == len(upstream.requests) > 0
    assert all(r.startswith("/ws/2/") for r in upstream.requests)

    moved = audio_files(layout.library)
    assert len(moved) == 4 and not (layout.watch / ITEM).exists()
    tags = sorted((read_tags(p, p.name) for p in moved), key=lambda t: t.harness_id)
    assert [t.harness_id for t in tags] == [f"001-{i:02d}" for i in range(1, 5)]
    assert {t.release_mbid for t in tags} == {"00000000-0000-4000-8000-000000000101"}
    # Both scans indexed: the watch copy before, the library after.
    assert len(result.index_watch["tracks"]) == 4
    assert len(result.index_library["tracks"]) == 4
    assert all(
        str(layout.library) in row["file_path"]
        for row in result.index_library["tracks"]
    )


def test_a_child_without_the_port_guard_refuses_itself(tmp_path: Path) -> None:
    # Negative control: the same child, guard off, must fail its own
    # self-test against the probe and stop before any Kamp code runs.
    layout = ScratchLayout(tmp_path / "run").create()
    _album(layout.watch)
    with (
        MusicBrainzCache(tmp_path / "cache", offline=True) as cache,
        CacheServer(cache) as server,
    ):
        result = run_child(
            layout, REPO_ROOT, cache_port=server.port, items=[ITEM], port_guard=False
        )
    assert result.refused, result.log[-2000:]
    assert "network self-test failed" in result.log
    assert result.probe_connections > 0  # what the guard would have stopped
    assert result.outcomes == []
    assert cache.stats.misses == 0
    assert audio_files(layout.library) == []


def test_the_child_reads_the_local_repair_line() -> None:
    # Pure parsing, no child process.
    from scripts.harness.tagcompare.child import _local_repair
    from scripts.harness.tagcompare.run import _repair_counts

    assert _local_repair(["x", "Local repair: 9 change(s) to 5 file(s)"]) == "9"
    assert _local_repair(["Local repair: skipped (bandcamp_provenance)"]) == "exempt"
    assert _local_repair(["Pipeline complete"]) == ""  # a pre-KAMP-836 Kamp
    assert _repair_counts({"a": "9", "b": "0", "c": "exempt", "d": ""}) == {
        "albums_changed": 1,
        "fields_changed": 9,
        "exempt": 1,
        "not_logged": 1,
    }
