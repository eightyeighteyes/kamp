"""Harness guard loaded into every Python process a harness starts (KAMP-815).

Python imports ``sitecustomize`` at start-up from the first directory on
``sys.path`` that has one. ``harness_env`` puts this directory on
``PYTHONPATH``, so the daemon and every ``multiprocessing`` spawn child it
starts (syncer, pipeline, extension workers) load this file before any kamp
code runs. An in-process patch in the parent cannot reach those children; this
can, and it works on any tree, including old refs that predate the harness.

The module is inert unless ``KAMP_HARNESS=1``. It is also imported by the
harness parent (``scripts.harness.isolation``) for the pure helpers below, so
those must stay side-effect free and the activation must stay behind the
environment check.

This file must never import kamp: the tree under test is first on
``PYTHONPATH`` and has to be the one that loads.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Mapping


def state_dir_from_env(env: Mapping[str, str], platform: str = sys.platform) -> Path:
    """Where ``kamp_daemon.config._state_dir`` would put state under *env*.

    Mirrors that function on purpose rather than importing it: the harness
    must compute this without importing kamp, and must work against trees
    whose ``_state_dir`` it has never seen.
    """
    if platform == "win32":
        local = env.get("LOCALAPPDATA")
        if local:
            return Path(local) / "kamp"
        home = env.get("USERPROFILE") or str(Path.home())
        return Path(home) / "AppData" / "Local" / "kamp"
    home = env.get("HOME") or str(Path.home())
    return Path(home) / ".local" / "share" / "kamp"


def _norm(path: Path) -> Path:
    # resolve() follows symlinks (/tmp -> /private/tmp on macOS) so a symlinked
    # alias of the production dir can't slip past a string comparison.
    resolved = Path(os.path.realpath(path))
    if sys.platform == "win32":
        return Path(str(resolved).lower())
    return resolved


def isolation_problem(
    state: Path, production: Path, scratch: Path | None = None
) -> str | None:
    """Why *state* is not safe to use, or None when it is.

    Unsafe means it is, sits inside, or contains *production*; or, when
    *scratch* is given, lies outside the harness's own scratch root.
    """
    s, p = _norm(state), _norm(production)
    if s == p:
        return f"state dir {state} is the production state dir"
    if s.is_relative_to(p):
        return f"state dir {state} is inside the production state dir {production}"
    if p.is_relative_to(s):
        return f"state dir {state} contains the production state dir {production}"
    if scratch is not None and not s.is_relative_to(_norm(scratch)):
        return f"state dir {state} is outside the harness scratch root {scratch}"
    return None
