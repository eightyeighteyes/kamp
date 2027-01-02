"""The suite must not resolve the developer's own kamp directories (KAMP-891)."""

from __future__ import annotations

import multiprocessing
from pathlib import Path
from typing import Callable

import pytest

from kamp_daemon import daemon_core
from kamp_daemon.config import _state_dir, token_path
from kamp_daemon.ext.pins import _pins_path
from tests.isolated_home import REAL_DIRS, is_real


def test_the_real_library_db_is_recognised() -> None:
    # Positive control: an is_real that answers False to everything would
    # pass every test below.
    assert is_real(REAL_DIRS[0] / "library.db")


@pytest.mark.parametrize(
    "resolve",
    [_state_dir, token_path, _pins_path, lambda: daemon_core._PID_PATH],
    ids=["state_dir", "token_path", "pins_path", "pid_path"],
)
def test_kamp_paths_are_not_the_developers(resolve: Callable[[], Path]) -> None:
    assert not is_real(resolve())


def test_a_spawned_child_is_kept_out_too() -> None:
    # A monkeypatch never reaches a spawn worker; only the environment does.
    with multiprocessing.get_context("spawn").Pool(1) as pool:
        resolved = pool.apply(_state_dir)

    assert resolved == _state_dir()
    assert not is_real(resolved)
