"""KAMP-834: the tag-compare guard refuses any path that touches production.

Every test passes stand-in production paths under tmp_path, so the suite
never stats the user's real state dir, library or watch folder.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import pytest

from scripts.harness.tagcompare.guard import (
    ProductionPaths,
    check_run_paths,
    read_production_paths,
)


@pytest.fixture
def prod(tmp_path: Path) -> ProductionPaths:
    state = tmp_path / "home" / ".local" / "share" / "kamp"
    library = tmp_path / "Music" / "Library"
    watch = tmp_path / "Music" / "Incoming"
    for d in (state, library, watch):
        d.mkdir(parents=True)
    return ProductionPaths(state_dir=state, library=library, watch_folder=watch)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    src = tmp_path / "Soulseek" / "fixture"
    src.mkdir(parents=True)
    return src


def _paths(scratch: Path) -> dict[str, Path]:
    return {"scratch": scratch, "cache": scratch.parent / "cache"}


def test_a_separate_scratch_dir_is_accepted(
    tmp_path: Path, prod: ProductionPaths, source: Path
) -> None:
    assert check_run_paths(_paths(tmp_path / "scratch"), prod, source) == []


@pytest.mark.parametrize("where", ["state_dir", "library", "watch_folder"])
def test_scratch_inside_any_production_path_is_refused(
    prod: ProductionPaths, source: Path, where: str
) -> None:
    root: Path = getattr(prod, where)
    problems = check_run_paths({"scratch": root / "run"}, prod, source)
    assert problems and where.replace("_", " ") in problems[0]


@pytest.mark.parametrize("where", ["state_dir", "library", "watch_folder"])
def test_a_path_equal_to_production_is_refused(
    prod: ProductionPaths, source: Path, where: str
) -> None:
    assert check_run_paths({"cache": getattr(prod, where)}, prod, source)


def test_a_scratch_that_contains_production_is_refused(
    tmp_path: Path, prod: ProductionPaths, source: Path
) -> None:
    assert check_run_paths({"scratch": tmp_path / "Music"}, prod, source)


def test_a_symlink_into_production_is_refused(
    tmp_path: Path, prod: ProductionPaths, source: Path
) -> None:
    link = tmp_path / "innocent"
    try:
        link.symlink_to(prod.state_dir, target_is_directory=True)
    except OSError:
        pytest.skip("no privilege to create symlinks on this machine")
    assert check_run_paths({"scratch": link / "run"}, prod, source)


@pytest.mark.skipif(
    sys.platform not in ("darwin", "win32"),
    reason="only case-insensitive filesystems alias by case",
)
def test_a_case_alias_of_production_is_refused(
    prod: ProductionPaths, source: Path
) -> None:
    alias = Path(str(prod.library).upper()) / "run"
    assert check_run_paths({"scratch": alias}, prod, source)


def test_source_inside_the_production_library_is_refused(
    prod: ProductionPaths,
) -> None:
    src = prod.library / "fixture"
    src.mkdir()
    problems = check_run_paths({"scratch": prod.state_dir.parent / "x"}, prod, src)
    assert any("source" in p for p in problems)


def test_scratch_inside_the_source_is_refused(
    prod: ProductionPaths, source: Path
) -> None:
    problems = check_run_paths({"scratch": source / "scratch"}, prod, source)
    assert any("source" in p for p in problems)


def test_source_inside_the_scratch_is_refused(
    tmp_path: Path, prod: ProductionPaths
) -> None:
    scratch = tmp_path / "scratch"
    src = scratch / "fixture"
    src.mkdir(parents=True)
    assert check_run_paths({"scratch": scratch}, prod, src)


def test_unknown_library_and_watch_still_guard_the_state_dir(
    tmp_path: Path, source: Path
) -> None:
    state = tmp_path / "state"
    prod = ProductionPaths(state_dir=state, library=None, watch_folder=None)
    assert check_run_paths({"scratch": state / "x"}, prod, source)
    assert check_run_paths({"scratch": tmp_path / "ok"}, prod, source) == []


# ---------------------------------------------------------------- settings


def _write_db(state: Path, settings: dict[str, str]) -> None:
    conn = sqlite3.connect(state / "library.db")
    conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    conn.executemany("INSERT INTO settings VALUES (?, ?)", settings.items())
    conn.commit()
    conn.close()


def test_production_paths_come_from_a_copy_that_is_then_deleted(
    tmp_path: Path, prod: ProductionPaths
) -> None:
    _write_db(
        prod.state_dir,
        {"paths.library": str(prod.library), "paths.watch_folder": "/w"},
    )
    before = {p.name: p.stat().st_size for p in prod.state_dir.iterdir()}
    work = tmp_path / "scratch" / "prod-settings"
    library, watch = read_production_paths(prod.state_dir, work)
    assert library == prod.library
    assert watch == Path("/w")
    # The copy may hold credentials: nothing of it is left behind.
    assert not work.exists() or not any(work.iterdir())
    # The source was never opened in place: same files, same sizes.
    assert {p.name: p.stat().st_size for p in prod.state_dir.iterdir()} == before


def test_no_production_database_means_no_extra_paths(tmp_path: Path) -> None:
    state = tmp_path / "empty-state"
    state.mkdir()
    assert read_production_paths(state, tmp_path / "work") == (None, None)


def test_reading_settings_refuses_a_work_dir_in_production(
    prod: ProductionPaths,
) -> None:
    _write_db(prod.state_dir, {})
    with pytest.raises(Exception):
        read_production_paths(prod.state_dir, prod.state_dir / "copy")
    assert os.path.exists(prod.state_dir / "library.db")
