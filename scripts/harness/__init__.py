"""Drive the real kamp daemon and mpv from a script, isolated from production.

See ``scripts/harness/README.md``. Import as ``from scripts.harness import ...``
with the repo root on ``sys.path`` (``python -m`` from the repo root does that).
"""

from __future__ import annotations

from .api import ApiClient, ApiError, LogTail, WsEvent, WsRecorder
from .controls import (
    PRODUCTION_FILES,
    ControlMismatch,
    HarnessCannotFail,
    MutantError,
    Outcome,
    Scenario,
    ScenarioSkipped,
    StateSnapshot,
    WrongTreeError,
    assert_imported_from,
    check_controls,
    mutant,
    run_scenarios,
    summarize,
    worktree,
)
from .daemon import DaemonStartError, GuardNotLoaded, HarnessNotOwner, IsolatedDaemon
from .electron import (
    REAL_USER_DATA_DIR,
    DriverResult,
    ElectronRun,
    HarnessRefused,
    kill_electron_survivors,
    linked_node_modules,
)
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
from .media import (
    SlowAudioServer,
    SyntheticLibrary,
    SyntheticTrack,
    build_library,
    encode_audio,
    find_mpv,
)
from .mpv import MpvIpcClient, MpvIpcError, headless_engine
from .process import HarnessTeardownError, ProcessTree

__all__ = [
    "DEFAULT_PORT",
    "PRODUCTION_FILES",
    "PRODUCTION_STATE_DIR",
    "REAL_USER_DATA_DIR",
    "REPO_ROOT",
    "ApiClient",
    "ApiError",
    "ControlMismatch",
    "DaemonStartError",
    "DriverResult",
    "ElectronRun",
    "GuardNotLoaded",
    "HarnessCannotFail",
    "HarnessIsolationError",
    "HarnessNotOwner",
    "HarnessPortInUse",
    "HarnessRefused",
    "HarnessTeardownError",
    "IsolatedDaemon",
    "LogTail",
    "MpvIpcClient",
    "MpvIpcError",
    "MutantError",
    "Outcome",
    "ProcessTree",
    "Scenario",
    "ScenarioSkipped",
    "ScratchLayout",
    "SlowAudioServer",
    "StateSnapshot",
    "SyntheticLibrary",
    "SyntheticTrack",
    "WrongTreeError",
    "WsEvent",
    "WsRecorder",
    "assert_imported_from",
    "assert_isolated",
    "build_library",
    "check_controls",
    "check_port",
    "encode_audio",
    "find_mpv",
    "free_port",
    "harness_env",
    "headless_engine",
    "kill_electron_survivors",
    "linked_node_modules",
    "mutant",
    "port_in_use",
    "run_scenarios",
    "seed_from_production",
    "summarize",
    "worktree",
]
