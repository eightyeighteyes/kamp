"""Scratch layout, environment and guards for a harness run (KAMP-815).

Everything here runs in the harness parent. The same state-dir check runs again
inside every child through ``_site/sitecustomize.py``, so a child started with
a stray environment still refuses to touch production.
"""

from __future__ import annotations

import os
import shutil
import socket
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from ._site import sitecustomize as _guard

#: The repo this harness lives in; the default tree under test.
REPO_ROOT = Path(__file__).resolve().parents[2]

#: Directory put on PYTHONPATH so every child imports the guard.
SITE_DIR = Path(__file__).resolve().parent / "_site"

#: The port Electron and the user's real daemon are hard-wired to.
DEFAULT_PORT = 47483

#: The class the keyring module loads in children (PYTHON_KEYRING_BACKEND).
KEYRING_BACKEND = "sitecustomize.MemoryKeyring"

#: A dead loopback port. Proxy env vars point here so a non-Python child that
#: honours them (mpv, ffmpeg) fails fast instead of reaching the internet. This
#: is best effort: the socket guard only covers Python.
_DEAD_PROXY = "http://127.0.0.1:9"

#: Env prefixes and names never passed to a child. ELECTRON_RUN_AS_NODE turns
#: Electron into plain Node (KAMP-786); the plaintext switch reopens KAMP-750.
_STRIPPED_PREFIXES = ("ELECTRON_", "VSCODE_", "KAMP_HARNESS")
_STRIPPED_NAMES = ("KAMP_ALLOW_PLAINTEXT_CREDENTIALS", "PYTHONPATH", "PYTHONHOME")

#: Tables in a production copy that would carry the user's identity or
#: playback session into the harness: the Bandcamp/Last.fm credentials, and the
#: saved queue a daemon restores (and might start streaming) on start-up.
_SCRUBBED_TABLES = ("sessions", "player_state", "queue_state")


class HarnessIsolationError(RuntimeError):
    """The harness refused to run because it could reach production state."""


class HarnessPortInUse(HarnessIsolationError):
    """The requested port already has a listener; it may be a real daemon."""


def production_state_dir(
    env: Mapping[str, str] | None = None, platform: str = sys.platform
) -> Path:
    """The state dir a daemon would use under *env* (default: this process)."""
    return _guard.state_dir_from_env(os.environ if env is None else env, platform)


#: The user's real state dir, fixed at import from the real environment, so a
#: later change to this process's HOME can't move the goalposts.
PRODUCTION_STATE_DIR = production_state_dir()


def assert_isolated(state_dir: Path, production: Path | None = None) -> None:
    """Refuse a state dir that is, sits inside, or contains *production*."""
    problem = _guard.isolation_problem(
        state_dir, PRODUCTION_STATE_DIR if production is None else production
    )
    if problem:
        raise HarnessIsolationError(problem)


@dataclass(frozen=True)
class ScratchLayout:
    """Where one harness run keeps everything. Nothing is created until create().

    ``home`` stands in for HOME (and USERPROFILE); ``LocalAppData`` stands in
    for LOCALAPPDATA. ``state`` is derived from those with the daemon's own
    formula, so the two can't disagree about where state lives.
    """

    root: Path

    @property
    def home(self) -> Path:
        return self.root / "home"

    @property
    def local_app_data(self) -> Path:
        return self.root / "LocalAppData"

    @property
    def state(self) -> Path:
        if sys.platform == "win32":
            return self.local_app_data / "kamp"
        return self.home / ".local" / "share" / "kamp"

    @property
    def library(self) -> Path:
        return self.root / "library"

    @property
    def watch(self) -> Path:
        return self.root / "watch"

    @property
    def logs(self) -> Path:
        """Harness-side logs (child stdout/stderr); daemon.log stays in state."""
        return self.root / "harness-logs"

    @property
    def markers(self) -> Path:
        """Where sitecustomize writes one ``harness-loaded.<pid>`` per process."""
        return self.root / "markers"

    @property
    def mpv_ipc_file(self) -> Path:
        return self.root / "mpv-ipc.jsonl"

    @property
    def daemon_log(self) -> Path:
        return self.state / "logs" / "daemon.log"

    def create(self) -> "ScratchLayout":
        assert_isolated(self.state)
        for d in (
            self.home,
            self.local_app_data,
            self.state,
            self.library,
            self.watch,
            self.logs,
            self.markers,
        ):
            d.mkdir(parents=True, exist_ok=True)
        return self


def port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    """True if something accepts connections on *host*:*port*."""
    with socket.socket() as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) == 0


def free_port() -> int:
    """A port nothing listens on right now (the OS picks it)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def check_port(port: int, *, allow_default_port: bool = False) -> None:
    """Refuse 47483 without opt-in, and refuse any port that has a listener.

    47483 is where the user's real daemon lives. A harness only needs it for
    Electron, which is hard-wired to it (KAMP-817), so it is opt-in.
    """
    if port == DEFAULT_PORT and not allow_default_port:
        raise HarnessIsolationError(
            f"port {DEFAULT_PORT} is the real daemon's port; pass"
            " allow_default_port=True only if Electron must reach the harness"
        )
    if port_in_use(port):
        raise HarnessPortInUse(
            f"port {port} already has a listener; refusing to attach to a daemon"
            " the harness did not start"
        )


def harness_env(
    layout: ScratchLayout,
    code_dir: Path,
    *,
    base: Mapping[str, str] | None = None,
    ao_null: bool = True,
    mpv_bin: Path | None = None,
) -> dict[str, str]:
    """The environment every harness child runs under.

    Raises before building anything if *layout* overlaps production, so a
    caller can't get an env that points the daemon at real state.
    """
    assert_isolated(layout.state)
    assert_isolated(layout.root)
    source = os.environ if base is None else base
    env = {
        k: v
        for k, v in source.items()
        if not k.startswith(_STRIPPED_PREFIXES) and k not in _STRIPPED_NAMES
    }
    env.update(
        {
            "HOME": str(layout.home),
            "USERPROFILE": str(layout.home),
            "LOCALAPPDATA": str(layout.local_app_data),
            # The tree under test first, so it wins over the editable install;
            # then the guard, so every child imports sitecustomize. Nothing
            # inherited, so no foreign sitecustomize can shadow ours.
            "PYTHONPATH": os.pathsep.join([str(code_dir), str(SITE_DIR)]),
            "PYTHON_KEYRING_BACKEND": KEYRING_BACKEND,
            "PYTHONUNBUFFERED": "1",
            "KAMP_HARNESS": "1",
            "KAMP_HARNESS_REAL_STATE_DIR": str(PRODUCTION_STATE_DIR),
            "KAMP_HARNESS_SCRATCH": str(layout.root),
            "KAMP_HARNESS_MARKER_DIR": str(layout.markers),
            "KAMP_HARNESS_MPV_IPC_FILE": str(layout.mpv_ipc_file),
            "KAMP_HARNESS_AO_NULL": "1" if ao_null else "0",
            "http_proxy": _DEAD_PROXY,
            "https_proxy": _DEAD_PROXY,
            "HTTP_PROXY": _DEAD_PROXY,
            "HTTPS_PROXY": _DEAD_PROXY,
            "no_proxy": "127.0.0.1,localhost",
            "NO_PROXY": "127.0.0.1,localhost",
        }
    )
    if mpv_bin is not None:
        env["KAMP_MPV_BIN"] = str(mpv_bin)
    return env


# ---------------------------------------------------------------- seeding

_DB_FILES = ("library.db", "library.db-wal", "library.db-shm")


def copy_state_files(source_state: Path, dest_state: Path) -> list[Path]:
    """Copy ``library.db`` and its sidecars from *source_state* as raw bytes.

    The source is never opened by SQLite: opening a WAL database can
    checkpoint it or create sidecars, which is a write to the user's data.
    Sidecars travel with the main file because, in WAL mode, recent commits
    live only in ``-wal``; a copy without it is an older library.

    Copying a live database is not atomic. If the real daemon commits between
    the three copies the result can be inconsistent; quit Kamp first when the
    copy has to be exact.
    """
    assert_isolated(dest_state, production=source_state)
    dest_state.mkdir(parents=True, exist_ok=True)
    copied: list[Path] = []
    for name in _DB_FILES:
        src = source_state / name
        if not src.exists():
            continue
        dst = dest_state / name
        # copyfile, not copy2: only the bytes, never the source's metadata.
        shutil.copyfile(src, dst)
        copied.append(dst)
    return copied


def scrub_copy(db: Path) -> dict[str, int]:
    """Delete credentials and saved playback state from a copied database.

    Returns rows removed per table. Refuses anything under the production
    state dir, so it can only ever run on a copy.
    """
    assert_isolated(db.parent)
    removed: dict[str, int] = {}
    conn = sqlite3.connect(db)
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        for table in _SCRUBBED_TABLES:
            if table in tables:
                # Table names come from the fixed tuple above, not from input.
                cur = conn.execute(f"DELETE FROM {table}")
                removed[table] = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    return removed


def seed_from_production(
    dest_state: Path,
    *,
    source_state: Path | None = None,
    allow_production_copy: bool = False,
) -> list[Path]:
    """Seed *dest_state* with a scrubbed copy of the real library database.

    Opt-in because the copy keeps absolute ``file_path`` values into the
    user's real music folder. A scenario against this seed must not call
    tag-writing or move/rename endpoints: those act on the real files, which
    no snapshot of the state dir would notice.
    """
    if not allow_production_copy:
        raise HarnessIsolationError(
            "seeding from production needs allow_production_copy=True; the copy"
            " points at your real music files"
        )
    source = PRODUCTION_STATE_DIR if source_state is None else source_state
    assert_isolated(dest_state)
    copied = copy_state_files(source, dest_state)
    db = dest_state / "library.db"
    if db.exists():
        scrub_copy(db)
    return copied
