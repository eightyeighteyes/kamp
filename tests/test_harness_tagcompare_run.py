"""KAMP-834: a whole tag-compare run on a synthetic fixture, no network.

Upstream is the loopback stand-in; production is a set of stand-in dirs
under tmp_path, so nothing here stats or touches the user's real state.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterator

import pytest

from kamp_core.album_tags import TrackTags
from scripts.harness.tagcompare import run as run_mod
from scripts.harness.tagcompare.__main__ import main
from scripts.harness.tagcompare.fixture import (
    copy_album,
    find_albums,
    hash_tree,
    manifest_changes,
)
from scripts.harness.tagcompare.guard import EXIT_REFUSED, ProductionPaths
from scripts.harness.tagcompare.reader import write_fake_mp3, write_mp3_tags
from scripts.harness.tagcompare.run import RunOptions, run
from scripts.harness.tagcompare.standin import Catalogue, StandInMusicBrainz

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="drives the real Kamp child; see test_harness_tagcompare_kamp_side",
)

UA = "kamp-tagcompare-test/0 ( harness-test )"


def _album(folder: Path, album: str, artist: str, titles: list[str]) -> None:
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
    _album(
        src / "uploader-a" / "Clean Single Disc",
        "Clean Single Disc",
        "Synthetic Band",
        ["Opening Lines", "Second Thoughts", "Don't Look Back", "Closing Time"],
    )
    two = src / "uploader-a" / "Two Disc Set"
    _album(
        two / "Disc 1",
        "Two Disc Set",
        "Duo Example",
        ["Disc One Start", "Middle Piece", "Disc One End"],
    )
    _album(
        two / "Disc 2",
        "Two Disc Set",
        "Duo Example",
        ["Disc Two Start", "Middle Piece Reprise", "Disc Two End"],
    )
    _album(src / "uploader-b" / "Untitled Rips", "", "Nobody Known", ["a", "b"])
    (src / "uploader-b" / "Untitled Rips" / ".DS_Store").write_bytes(b"finder")
    return src


@pytest.fixture
def production(tmp_path: Path) -> ProductionPaths:
    state = tmp_path / "prod" / "state"
    lib = tmp_path / "prod" / "Music"
    watch = tmp_path / "prod" / "Incoming"
    for d in (state, lib, watch):
        d.mkdir(parents=True)
    return ProductionPaths(state, lib, watch)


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
    }
    base.update(kw)
    return RunOptions(**base)


def _summary(tmp_path: Path, name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        (tmp_path / name / "report" / "summary.json").read_text(encoding="utf-8")
    )
    return data


def _run_info(tmp_path: Path, name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        (tmp_path / name / "report" / "run.json").read_text(encoding="utf-8")
    )
    return data


def test_online_then_offline_runs_agree_and_controls_pass(
    tmp_path: Path,
    source: Path,
    production: ProductionPaths,
    upstream: StandInMusicBrainz,
) -> None:
    first = run(
        _opts(
            tmp_path,
            "run1",
            production=production,
            upstream=upstream.url,
            user_agent=UA,
        )
    )
    assert first == 0, _run_info(tmp_path, "run1")["checks_failed"]
    calls = len(upstream.requests)
    assert calls > 0 and set(upstream.user_agents) == {UA}

    summary = _summary(tmp_path, "run1")
    assert summary["albums"] == 3
    assert len(summary["controls"]) == 8
    assert summary["reference"]["matched"] == 2
    assert summary["reference"]["unmatched_albums"] == [
        {"album": "003 - Untitled Rips", "reason": "no album tag"}
    ]
    # KAMP-862: a written match is "tagged" (auto-fix) or
    # "fixed-and-flagged"; both real albums are written.
    outcomes = summary["kamp_outcomes"]
    assert (
        outcomes.get("tagged", 0) + outcomes.get("fixed-and-flagged", 0) == 2
    ), outcomes
    # KAMP-836: every real album went through the local repair (the clean
    # album's missing totals become the file count, before MusicBrainz).
    repair = _run_info(tmp_path, "run1")["kamp_local_repair"]
    assert repair["not_logged"] == 0 and repair["albums_changed"] >= 1
    # KAMP-837 flipped this (it asserted the loss before): the two-disc
    # album's disc-2 tracks used to get disc-1 metadata (F6), so they
    # overwrote disc 1 in the library. Now every file is kept, on its disc,
    # and the library index shows one album.
    assert not any(
        x.startswith("002 - Two Disc Set") for x in summary["files_lost_after_kamp"]
    )
    (index_file,) = (tmp_path / "run1").rglob("index_library.json")
    index = json.loads(index_file.read_text(encoding="utf-8"))
    two = [t for t in index["tracks"] if t["album"] == "Two Disc Set"]
    assert sorted((t["disc_number"], t["track_number"], t["title"]) for t in two) == [
        (1, 1, "Disc One Start"),
        (1, 2, "Middle Piece"),
        (1, 3, "Disc One End"),
        (2, 1, "Disc Two Start"),
        (2, 2, "Middle Piece Reprise"),
        (2, 3, "Disc Two End"),
    ]
    assert [a["album"] for a in index["albums"]].count("Two Disc Set") == 1

    second = run(
        _opts(
            tmp_path,
            "run2",
            production=production,
            offline=True,
            compare_with=tmp_path / "run1",
        )
    )
    assert second == 0, _run_info(tmp_path, "run2")["checks_failed"]
    assert len(upstream.requests) == calls  # offline: nothing new upstream
    info = _run_info(tmp_path, "run2")
    assert info["cache"]["upstream_calls"] == 0 and info["cache"]["misses"] == 0
    # The uploader folders never reach the report.
    report = (tmp_path / "run1" / "report" / "albums.csv").read_text(encoding="utf-8")
    assert "uploader-a" not in report and "uploader-b" not in report


def test_an_offline_miss_fails_the_run(
    tmp_path: Path, source: Path, production: ProductionPaths
) -> None:
    assert run(_opts(tmp_path, "miss", production=production, offline=True)) == 1
    info = _run_info(tmp_path, "miss")
    assert info["cache"]["offline_misses"]
    assert info["cache"]["upstream_calls"] == 0


def test_online_without_a_user_agent_is_a_usage_error(
    tmp_path: Path, source: Path, production: ProductionPaths
) -> None:
    assert run(_opts(tmp_path, "noua", production=production)) == 2


def test_the_cli_with_both_production_paths_never_reads_the_database(
    tmp_path: Path, source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_read(*_: object) -> None:
        raise AssertionError("read the production database")

    monkeypatch.setattr(run_mod, "read_production_paths", no_read)
    code = main(
        [
            "run",
            "--fixture",
            str(source),
            "--scratch",
            str(tmp_path / "cli"),
            "--cache",
            str(tmp_path / "cache"),
            "--production-library",
            str(tmp_path / "prod-lib"),
            "--production-watch",
            str(tmp_path / "prod-watch"),
        ]
    )
    assert code == 2  # online without --user-agent: usage, after the guard


def test_the_guard_refuses_before_creating_anything(
    tmp_path: Path, source: Path, production: ProductionPaths
) -> None:
    assert production.watch_folder is not None
    scratch = production.watch_folder / "kamp-tagcompare"
    code = run(_opts(tmp_path, "x", scratch=scratch, production=production))
    assert code == EXIT_REFUSED
    assert not scratch.exists()


def test_a_source_change_during_the_run_fails_it(
    tmp_path: Path,
    source: Path,
    production: ProductionPaths,
    upstream: StandInMusicBrainz,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_run_child = run_mod.run_child
    victim = next(source.rglob("*.mp3"))

    def touching_run_child(*args: Any, **kwargs: Any) -> Any:
        st = victim.stat()
        os.utime(victim, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        return real_run_child(*args, **kwargs)

    monkeypatch.setattr(run_mod, "run_child", touching_run_child)
    code = run(
        _opts(
            tmp_path,
            "touched",
            production=production,
            upstream=upstream.url,
            user_agent=UA,
        )
    )
    assert code == 1
    info = _run_info(tmp_path, "touched")
    assert any("source" in f for f in info["checks_failed"])
    assert info["source_changes"]


def test_a_diff_that_sees_nothing_fails_the_controls(
    tmp_path: Path,
    source: Path,
    production: ProductionPaths,
    upstream: StandInMusicBrainz,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Positive control for the controls: a broken diff (everything agrees)
    # must fail the run, not produce a clean-looking report.
    real_diff = run_mod.diff_album

    def blind_diff(*args: Any, **kwargs: Any) -> Any:
        return [
            replace(r, cls="agree", rule="", reason="")
            for r in real_diff(*args, **kwargs)
        ]

    monkeypatch.setattr(run_mod, "diff_album", blind_diff)
    code = run(
        _opts(
            tmp_path,
            "blind",
            production=production,
            upstream=upstream.url,
            user_agent=UA,
        )
    )
    assert code == 1
    failed = _run_info(tmp_path, "blind")["checks_failed"]
    # Every damaged variant: its damage can no longer be seen in the original.
    assert sum("control" in f for f in failed) == 7


def test_a_lost_harness_id_mapping_fails_the_controls(
    tmp_path: Path,
    source: Path,
    production: ProductionPaths,
    upstream: StandInMusicBrainz,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A reader that can't see the stamp on moved files maps nothing back:
    # every control must report its files lost.
    real_read = run_mod.read_tags

    def stampless(path: Path, rel: str, hid: str = "") -> TrackTags:
        return replace(real_read(path, rel, hid), harness_id=hid)

    monkeypatch.setattr(run_mod, "read_tags", stampless)
    code = run(
        _opts(
            tmp_path,
            "nomap",
            production=production,
            upstream=upstream.url,
            user_agent=UA,
        )
    )
    assert code == 1
    failed = _run_info(tmp_path, "nomap")["checks_failed"]
    assert sum("control" in f and "lost=4" in f for f in failed) == 8


def test_manifests_see_content_and_mtime_changes(tmp_path: Path, source: Path) -> None:
    items = find_albums(source)
    before = {}
    for item in items:
        before.update(copy_album(item, tmp_path / "o", tmp_path / "w"))
    assert manifest_changes(before, hash_tree(source, items)) == []
    assert not any(".DS_Store" in p for p in before)
    path = next(source.rglob("*.mp3"))
    path.write_bytes(path.read_bytes() + b"x")
    assert manifest_changes(before, hash_tree(source, items)) == [
        f"changed {path.relative_to(source).as_posix()}"
    ]
