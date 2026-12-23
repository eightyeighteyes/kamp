"""KAMP-815: the harness's isolation guards, checked in the parent process.

Each refusal has a passing twin next to it, so a guard that refuses everything
(or nothing) fails a test instead of looking like protection.
"""

from __future__ import annotations

import os
import socket
import sqlite3
import sys
from pathlib import Path

import pytest

from scripts.harness import isolation
from scripts.harness.isolation import (
    DEFAULT_PORT,
    HarnessIsolationError,
    HarnessPortInUse,
    ScratchLayout,
    assert_isolated,
    check_port,
    copy_state_files,
    harness_env,
    port_in_use,
    scrub_copy,
    seed_from_production,
)

# ---------------------------------------------------------------- state dir


def test_production_state_dir_follows_the_daemons_formula() -> None:
    # Same formula as kamp_daemon.config._state_dir, evaluated against an env
    # we control so the assertion doesn't depend on the dev machine.
    posix = isolation.production_state_dir({"HOME": "/u/me"}, platform="darwin")
    assert posix == Path("/u/me/.local/share/kamp")
    win = isolation.production_state_dir(
        {"LOCALAPPDATA": r"C:\Users\me\AppData\Local"}, platform="win32"
    )
    assert win == Path(r"C:\Users\me\AppData\Local") / "kamp"


def test_real_production_state_dir_is_refused() -> None:
    with pytest.raises(HarnessIsolationError, match="is the production"):
        assert_isolated(isolation.PRODUCTION_STATE_DIR)


@pytest.mark.parametrize(
    "relative, why",
    [
        (".", "is the production"),
        ("logs", "inside the production"),
        ("..", "contains the production"),
    ],
)
def test_state_dir_overlapping_production_is_refused(
    tmp_path: Path, relative: str, why: str
) -> None:
    production = tmp_path / "home" / ".local" / "share" / "kamp"
    production.mkdir(parents=True)
    with pytest.raises(HarnessIsolationError, match=why):
        assert_isolated(production / relative, production=production)


def test_separate_state_dir_passes(tmp_path: Path) -> None:
    production = tmp_path / "real" / "kamp"
    production.mkdir(parents=True)
    # Positive control for the three refusals above: a sibling is fine.
    assert_isolated(tmp_path / "scratch" / "kamp", production=production)


def test_scratch_layout_puts_state_where_the_daemon_will_look(tmp_path: Path) -> None:
    layout = ScratchLayout(tmp_path / "run").create()
    env = harness_env(layout, code_dir=tmp_path)
    # The daemon derives its state dir from HOME/LOCALAPPDATA; the layout must
    # agree with that derivation or the daemon writes somewhere unguarded.
    assert isolation.production_state_dir(env) == layout.state
    for d in (layout.state, layout.library, layout.watch, layout.logs):
        assert d.is_dir()


# ---------------------------------------------------------------- ports


def test_port_in_use_tracks_a_bound_socket() -> None:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    port = sock.getsockname()[1]
    try:
        assert port_in_use(port)
    finally:
        sock.close()
    assert not port_in_use(port)


def test_occupied_port_is_refused() -> None:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    port = sock.getsockname()[1]
    try:
        with pytest.raises(HarnessPortInUse):
            check_port(port)
    finally:
        sock.close()
    check_port(port)  # control: the same port passes once it is free


def test_default_port_needs_explicit_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    # Pretend 47483 is free so the test is about the opt-in, not about whether
    # the developer's real Kamp happens to be running.
    monkeypatch.setattr(isolation, "port_in_use", lambda port, host="": False)
    with pytest.raises(HarnessIsolationError, match="allow_default_port"):
        check_port(DEFAULT_PORT)
    check_port(DEFAULT_PORT, allow_default_port=True)


# ---------------------------------------------------------------- env


def test_harness_env_strips_inherited_hazards_and_points_at_scratch(
    tmp_path: Path,
) -> None:
    layout = ScratchLayout(tmp_path / "run").create()
    code_dir = tmp_path / "tree"
    base = {
        "PATH": os.environ.get("PATH", ""),
        "ELECTRON_RUN_AS_NODE": "1",
        "VSCODE_PID": "1",
        "KAMP_ALLOW_PLAINTEXT_CREDENTIALS": "1",
        "HOME": "/real/home",
        "PYTHONPATH": "/somewhere/else",
    }
    env = harness_env(layout, code_dir=code_dir, base=base)

    assert "ELECTRON_RUN_AS_NODE" not in env
    assert "VSCODE_PID" not in env
    assert "KAMP_ALLOW_PLAINTEXT_CREDENTIALS" not in env
    assert env["HOME"] == str(layout.home)
    assert Path(env["LOCALAPPDATA"]) == layout.root / "LocalAppData"
    parts = env["PYTHONPATH"].split(os.pathsep)
    # The tree under test must win over the editable install, and the guard
    # directory must be there so every child loads sitecustomize.
    assert parts[0] == str(code_dir)
    assert parts[1] == str(isolation.SITE_DIR)
    assert "/somewhere/else" not in parts
    assert env["PYTHON_KEYRING_BACKEND"] == "sitecustomize.MemoryKeyring"
    assert env["KAMP_HARNESS"] == "1"
    assert env["KAMP_HARNESS_REAL_STATE_DIR"] == str(isolation.PRODUCTION_STATE_DIR)
    assert env["KAMP_HARNESS_SCRATCH"] == str(layout.root)
    assert env["KAMP_HARNESS_AO_NULL"] == "1"


def test_harness_env_refuses_a_layout_inside_production(tmp_path: Path) -> None:
    layout = ScratchLayout(isolation.PRODUCTION_STATE_DIR / "harness")
    with pytest.raises(HarnessIsolationError):
        harness_env(layout, code_dir=tmp_path)


# ---------------------------------------------------------------- seeding


def _fake_production(root: Path) -> Path:
    src = root / "prod" / "kamp"
    src.mkdir(parents=True)
    # Opaque bytes, not real SQLite: the copy must not interpret them, and the
    # test must not depend on what SQLite does with sidecars (KAMP-755).
    (src / "library.db").write_bytes(b"db-bytes" * 100)
    (src / "library.db-wal").write_bytes(b"wal-bytes" * 50)
    (src / "library.db-shm").write_bytes(b"shm-bytes" * 10)
    return src


def test_copy_state_files_copies_db_and_sidecars_byte_for_byte(tmp_path: Path) -> None:
    src = _fake_production(tmp_path)
    before = {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in src.iterdir()}
    dest = tmp_path / "scratch" / "kamp"

    copied = copy_state_files(src, dest)

    assert sorted(p.name for p in copied) == [
        "library.db",
        "library.db-shm",
        "library.db-wal",
    ]
    for name in before:
        assert (dest / name).read_bytes() == (src / name).read_bytes()
    after = {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in src.iterdir()}
    assert after == before


def test_copy_state_files_skips_missing_sidecars(tmp_path: Path) -> None:
    src = tmp_path / "prod" / "kamp"
    src.mkdir(parents=True)
    (src / "library.db").write_bytes(b"x")
    copied = copy_state_files(src, tmp_path / "dest")
    assert [p.name for p in copied] == ["library.db"]


def test_copy_state_files_refuses_dest_equal_to_source(tmp_path: Path) -> None:
    src = _fake_production(tmp_path)
    with pytest.raises(HarnessIsolationError):
        copy_state_files(src, src)


def _db_with_private_rows(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("CREATE TABLE sessions (service TEXT, data TEXT)")
    conn.execute("CREATE TABLE player_state (key TEXT, value TEXT)")
    conn.execute("CREATE TABLE queue_state (id INTEGER)")
    conn.execute("CREATE TABLE tracks (id INTEGER)")
    conn.execute("INSERT INTO sessions VALUES ('bandcamp', 'secret-cookie')")
    conn.execute("INSERT INTO player_state VALUES ('position', '12.5')")
    conn.execute("INSERT INTO queue_state VALUES (1)")
    conn.execute("INSERT INTO tracks VALUES (1)")
    conn.commit()
    conn.close()


def _count(path: Path, table: str) -> int:
    conn = sqlite3.connect(path)
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        conn.close()


def test_scrub_copy_removes_sessions_and_saved_playback(tmp_path: Path) -> None:
    db = tmp_path / "copy" / "library.db"
    _db_with_private_rows(db)
    assert _count(db, "sessions") == 1  # control: the row is really there

    removed = scrub_copy(db)

    assert removed == {"sessions": 1, "player_state": 1, "queue_state": 1}
    assert _count(db, "sessions") == 0
    assert _count(db, "player_state") == 0
    assert _count(db, "queue_state") == 0
    assert _count(db, "tracks") == 1  # library content is kept


def test_scrub_copy_refuses_the_production_db() -> None:
    with pytest.raises(HarnessIsolationError):
        scrub_copy(isolation.PRODUCTION_STATE_DIR / "library.db")


def test_seed_from_production_needs_explicit_opt_in(tmp_path: Path) -> None:
    src = tmp_path / "prod" / "kamp"
    _db_with_private_rows(src / "library.db")
    with pytest.raises(HarnessIsolationError, match="allow_production_copy"):
        seed_from_production(tmp_path / "dest", source_state=src)


def test_seed_from_production_copies_then_scrubs_the_copy_only(tmp_path: Path) -> None:
    src = tmp_path / "prod" / "kamp"
    _db_with_private_rows(src / "library.db")
    dest = tmp_path / "scratch" / "kamp"

    seed_from_production(dest, source_state=src, allow_production_copy=True)

    assert _count(dest / "library.db", "sessions") == 0
    assert _count(dest / "library.db", "tracks") == 1
    assert _count(src / "library.db", "sessions") == 1  # source untouched


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX path layout")
def test_seed_from_production_refuses_a_dest_inside_the_source(
    tmp_path: Path,
) -> None:
    src = tmp_path / "prod" / "kamp"
    _db_with_private_rows(src / "library.db")
    with pytest.raises(HarnessIsolationError):
        seed_from_production(
            src / "nested", source_state=src, allow_production_copy=True
        )
