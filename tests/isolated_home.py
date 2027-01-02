"""Which directories belong to the developer, so tests can stay out of them.

Importing this module only reads: it records the state and config directories
as the startup environment resolves them. ``activate`` then moves the
environment to a temporary home (KAMP-891).
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path


def _homes_to_dirs(home: Path) -> list[Path]:
    if sys.platform == "win32":
        return [
            home / "AppData" / "Local" / "kamp",
            home / "AppData" / "Roaming" / "kamp",
        ]
    return [home / ".local" / "share" / "kamp", home / ".config" / "kamp"]


def _real_dirs() -> tuple[Path, ...]:
    # The formulas are repeated from config._state_dir and pins._pins_path
    # rather than imported: conftest needs this before any kamp import, since
    # daemon_core resolves its pid path at import time.
    dirs = _homes_to_dirs(Path.home())
    if sys.platform == "win32":
        for variable in ("LOCALAPPDATA", "APPDATA"):
            if os.environ.get(variable):
                dirs.append(Path(os.environ[variable]) / "kamp")
    else:
        # HOME may already be redirected by whoever launched pytest; the
        # password database still names the account's own home.
        import pwd

        try:
            dirs += _homes_to_dirs(Path(pwd.getpwuid(os.getuid()).pw_dir))
        except KeyError:  # a container user with no passwd entry
            pass
    return tuple(dict.fromkeys(dirs))


REAL_DIRS = _real_dirs()


def _normal(path: Path) -> str:
    return os.path.normcase(os.path.realpath(path))


def activate() -> Path:
    """Point every home-derived directory at a new temporary home.

    Environment variables rather than a monkeypatch: spawn workers and
    subprocesses inherit them, and ``daemon_core`` resolves its pid path when
    it is imported, before any fixture runs. The caller removes the directory.
    """
    home = Path(tempfile.mkdtemp(prefix="kamp-test-home-"))
    local = home / "AppData" / "Local"
    roaming = home / "AppData" / "Roaming"
    local.mkdir(parents=True)
    roaming.mkdir()
    os.environ.update(
        HOME=str(home),
        USERPROFILE=str(home),
        LOCALAPPDATA=str(local),
        APPDATA=str(roaming),
    )
    # Left set, these would lead back out of the temporary home.
    for variable in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        os.environ.pop(variable, None)
    return home


def is_real(path: Path | str) -> bool:
    """True if *path* is one of the developer's kamp directories, or inside one."""
    candidate = _normal(Path(path))
    return any(
        candidate == real or candidate.startswith(real + os.sep)
        for real in map(_normal, REAL_DIRS)
    )
