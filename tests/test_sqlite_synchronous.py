"""KAMP-853: the suite runs SQLite without fsync; production keeps FULL.

``synchronous`` only changes power-loss durability, never page contents, WAL
visibility or clean-close persistence, so the suite (which never loses power)
turns it OFF to stop paying ~20 ms per commit on Windows. Production must keep
FULL, and that has to be a stated fact, not SQLite's build default (which
differs across the dev and CI SQLite builds).

These tests assert the pragma *value* only. They deliberately do not assert
sidecar files or open refusals (KAMP-755: those differ across SQLite builds).
"""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

import pytest

from kamp_core.library import LibraryIndex

_ENV = "KAMP_TEST_SQLITE_SYNCHRONOUS"
_FULL = 2
_OFF = 0


def _synchronous(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA synchronous").fetchone()[0])


def _worker_thread_synchronous(index: LibraryIndex) -> int:
    """Read the pragma on a connection opened by a different thread."""
    result: list[int] = []

    def run() -> None:
        result.append(_synchronous(index._conn))

    t = threading.Thread(target=run)
    t.start()
    t.join()
    return result[0]


def test_suite_default_is_synchronous_off(tmp_path: Path) -> None:
    """conftest turns fsync off for every LibraryIndex the suite builds."""
    index = LibraryIndex(tmp_path / "library.db")
    try:
        assert _synchronous(index._conn) == _OFF
        assert _worker_thread_synchronous(index) == _OFF
    finally:
        index.close()


def test_production_configuration_is_synchronous_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the override absent (as in production) every connection is FULL."""
    monkeypatch.delenv(_ENV, raising=False)
    index = LibraryIndex(tmp_path / "library.db")
    try:
        assert _synchronous(index._conn) == _FULL
        assert _worker_thread_synchronous(index) == _FULL
    finally:
        index.close()


def test_override_positive_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same query reports OFF when the override is present."""
    monkeypatch.setenv(_ENV, "OFF")
    index = LibraryIndex(tmp_path / "library.db")
    try:
        assert _synchronous(index._conn) == _OFF
    finally:
        index.close()


@pytest.mark.parametrize("value", ["off", "NORMAL", "0", "", "FULL", " OFF"])
def test_override_accepts_only_the_literal_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """Anything but the exact string OFF is ignored: a typo can't weaken prod."""
    monkeypatch.setenv(_ENV, value)
    index = LibraryIndex(tmp_path / "library.db")
    try:
        assert _synchronous(index._conn) == _FULL
    finally:
        index.close()


def test_override_is_set_for_spawned_workers() -> None:
    """The seam is an env var so spawn workers (which re-read env) inherit it."""
    assert os.environ.get(_ENV) == "OFF"


@pytest.mark.sqlite_synchronous_full
def test_marked_tests_run_at_production_synchronous_mode(tmp_path: Path) -> None:
    """The pin used by the raw-byte tests really restores FULL for LibraryIndex."""
    assert _ENV not in os.environ
    index = LibraryIndex(tmp_path / "library.db")
    try:
        assert _synchronous(index._conn) == _FULL
    finally:
        index.close()


def test_override_is_named_only_in_the_library_module() -> None:
    """Production reads the switch in exactly one place, and nothing sets it."""
    root = Path(__file__).resolve().parent.parent
    hits = [
        p.relative_to(root).as_posix()
        for package in ("kamp_core", "kamp_daemon")
        for p in (root / package).rglob("*.py")
        if _ENV in p.read_text(encoding="utf-8")
    ]
    assert hits == ["kamp_core/library.py"]


def test_raw_test_connections_are_also_synchronous_off(tmp_path: Path) -> None:
    """Old-schema fixtures use bare sqlite3.connect; conftest covers them too."""
    conn = sqlite3.connect(str(tmp_path / "raw.db"))
    try:
        assert _synchronous(conn) == _OFF
    finally:
        conn.close()
