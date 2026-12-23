"""Drive the real kamp daemon and mpv from a script, isolated from production.

See ``scripts/harness/README.md``. Import as ``from scripts.harness import ...``
with the repo root on ``sys.path`` (``python -m`` from the repo root does that).
"""

from __future__ import annotations

from .isolation import (
    DEFAULT_PORT,
    PRODUCTION_STATE_DIR,
    REPO_ROOT,
    HarnessIsolationError,
    HarnessPortInUse,
    ScratchLayout,
    assert_isolated,
    check_port,
    free_port,
    harness_env,
    port_in_use,
    seed_from_production,
)

__all__ = [
    "DEFAULT_PORT",
    "PRODUCTION_STATE_DIR",
    "REPO_ROOT",
    "HarnessIsolationError",
    "HarnessPortInUse",
    "ScratchLayout",
    "assert_isolated",
    "check_port",
    "free_port",
    "harness_env",
    "port_in_use",
    "seed_from_production",
]
