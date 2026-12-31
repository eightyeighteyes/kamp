"""Concurrent opens rebuilding the ``tracks_with_stats`` view (KAMP-873).

Every ``LibraryIndex`` open drops and recreates the view, and every spawn
worker (pipeline, Bandcamp sync, Re-check) opens the DB. When the DROP and
the CREATE autocommitted separately, two opens could interleave (A drops,
B drops, B creates, A's CREATE fails "already exists") and a reader on a
third connection could see no view at all. A pipeline whose open failed ran
with no index, so it wrote no pending provenance.

The races are made deterministic by pausing A just before its CREATE runs
(a trace callback), not by hoping two opens overlap. The pause predicate
strips leading whitespace because ``executescript`` reports the second
statement with its leading newline, and ``paused.wait`` is the first
assert so a pause that never fires can't pass as a red result.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable

import pytest

from kamp_core.library import LibraryIndex

_VIEW = "tracks_with_stats"
# A ceiling, not a barrier (the KAMP-789 lesson): with the fix the peer is
# blocked on the write lock and never finishes inside it.
_PEER_CEILING = 0.3
_SAFETY = 5.0


def _view_count(db: Path) -> int:
    conn = sqlite3.connect(str(db))
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {_VIEW}").fetchone()[0])
    finally:
        conn.close()


class _PausedRebuild:
    """Run ``_create_tracks_with_stats_view`` on its own thread and index,
    pausing once just before the CREATE VIEW statement starts."""

    def __init__(self, db: Path) -> None:
        self.db = db
        self.paused = threading.Event()
        self.release = threading.Event()
        self.errors: list[BaseException] = []
        self._fired = False
        self.thread = threading.Thread(target=self._run)

    def _trace(self, sql: str) -> None:
        if self._fired:
            return
        if sql.lstrip().upper().startswith("CREATE VIEW TRACKS_WITH_STATS"):
            self._fired = True
            self.paused.set()
            self.release.wait(_SAFETY)

    def _run(self) -> None:
        index = LibraryIndex(self.db)
        try:
            index._conn.set_trace_callback(self._trace)
            index._create_tracks_with_stats_view()
        except BaseException as exc:  # noqa: BLE001
            self.errors.append(exc)
        finally:
            index._conn.set_trace_callback(None)
            index.close()

    def __enter__(self) -> "_PausedRebuild":
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release.set()
        self.thread.join(timeout=60)


def _in_thread(fn: Callable[[], None]) -> tuple[threading.Thread, list[BaseException]]:
    errors: list[BaseException] = []

    def _run() -> None:
        try:
            fn()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=_run)
    thread.start()
    return thread, errors


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "library.db"
    LibraryIndex(path).close()  # create the schema once
    return path


def test_concurrent_view_rebuilds_both_succeed(db: Path) -> None:
    with _PausedRebuild(db) as a:
        assert a.paused.wait(_SAFETY), "A never reached its CREATE VIEW"
        b, b_errors = _in_thread(lambda: LibraryIndex(db).close())
        b.join(_PEER_CEILING)
        # With the rebuild atomic, A holds the write lock across DROP+CREATE,
        # so B's open waits for it rather than running through A's window.
        assert b.is_alive(), "B's open ran inside A's rebuild"
    b.join(60)
    assert a.errors == []
    assert b_errors == []
    assert _view_count(db) == 0


def test_a_reader_sees_the_view_while_a_peer_rebuilds(db: Path) -> None:
    with _PausedRebuild(db) as a:
        assert a.paused.wait(_SAFETY), "A never reached its CREATE VIEW"
        # A WAL reader keeps the old view until A's rebuild commits.
        assert _view_count(db) == 0
    assert a.errors == []


def test_a_failed_rebuild_keeps_the_old_view(db: Path) -> None:
    index = LibraryIndex(db)
    try:

        def deny_view(action: int, arg1: Any, *_: Any) -> int:
            if action == sqlite3.SQLITE_CREATE_VIEW and arg1 == _VIEW:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        index._conn.set_authorizer(deny_view)
        with pytest.raises(sqlite3.DatabaseError):
            index._create_tracks_with_stats_view()
        # First: a leaked transaction would hold the write lock and make every
        # later step wait out the 30 s busy timeout.
        assert index._conn.in_transaction is False
        index._conn.set_authorizer(None)
        assert index._conn.execute(f"SELECT COUNT(*) FROM {_VIEW}").fetchone()[0] == 0
        assert _view_count(db) == 0
    finally:
        index.close()


def test_an_open_commits_a_transaction_a_migration_left_open(
    db: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The old executescript() committed any transaction a migration step
    # leaked. The atomic rebuild's BEGIN IMMEDIATE would raise on one instead,
    # leaving the user's DB unopenable, so the open commits it with a warning.
    real = LibraryIndex._migrate

    def leaky(self: LibraryIndex) -> None:
        real(self)
        self._conn.execute("UPDATE schema_version SET version = version")
        assert self._conn.in_transaction

    monkeypatch.setattr(LibraryIndex, "_migrate", leaky)
    with caplog.at_level(logging.WARNING, logger="kamp_core.library"):
        index = LibraryIndex(db)
    try:
        assert index._conn.in_transaction is False
        assert index._conn.execute(f"SELECT COUNT(*) FROM {_VIEW}").fetchone()[0] == 0
    finally:
        index.close()
    assert any("left a transaction open" in r.getMessage() for r in caplog.records)
