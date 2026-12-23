"""Run a Node renderer driver against real Electron and a harness daemon (KAMP-817).

The renderer, preload, CSP and Electron main are hard-wired to 47483, so
unlike every other harness this one needs the default port. ``ElectronRun``:

1. refuses at once if 47483 already has a listener (a TCP connect, no HTTP):
   that is the user's own Kamp, and the harness never runs next to it;
2. builds the tree's renderer (``electron-vite build``);
3. starts an :class:`IsolatedDaemon` on 47483, proven guarded;
4. writes ``handoff.json`` for the Node side (``electron.mjs``), which
   refuses on its own unless the handoff and the daemon check out;
5. runs the driver, reads its JSONL results back as :class:`Outcome` s, and
   kills any Electron it left behind (from ``electron.pid``);
6. stops the daemon and reports what teardown found.

A driver exit of 3 is a refusal and 2 a harness error; neither is ever an
outcome, so a positive control can't "fail as expected" by not running.
"""

from __future__ import annotations

import importlib
import json
import os
import signal
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, Callable, Collection, Iterator, Mapping, cast

from ._site import sitecustomize as _guard
from .controls import ControlMismatch, Outcome, Result, StateSnapshot
from .daemon import IsolatedDaemon, Seed, running_harness_pids
from .isolation import (
    DEFAULT_PORT,
    REPO_ROOT,
    HarnessIsolationError,
    ScratchLayout,
    harness_env,
    port_in_use,
)
from .process import HarnessTeardownError, ProcessTree, pid_alive

_IS_WINDOWS = sys.platform == "win32"

#: Driver exit codes (mirrors EXIT in electron.mjs).
EXIT_PASS, EXIT_FAIL, EXIT_ERROR, EXIT_REFUSED = 0, 1, 2, 3

#: The main checkout's node_modules, linked into a worktree for a mutant.
MAIN_NODE_MODULES = REPO_ROOT / "kamp_ui" / "node_modules"

#: Windows FILE_ATTRIBUTE_REPARSE_POINT: a junction or a symlink.
_REPARSE_POINT = 0x400


class HarnessRefused(HarnessIsolationError):
    """The Electron harness refused to start; nothing was driven."""


def real_user_data_dir(
    env: Mapping[str, str] | None = None, platform: str = sys.platform
) -> Path:
    """Where Electron keeps Kamp's real profile (``app.setName('Kamp')``)."""
    env = os.environ if env is None else env
    home = Path(env.get("HOME") or env.get("USERPROFILE") or str(Path.home()))
    if platform == "darwin":
        return home / "Library" / "Application Support" / "Kamp"
    if platform == "win32":
        appdata = env.get("APPDATA")
        return (Path(appdata) if appdata else home / "AppData" / "Roaming") / "Kamp"
    config = env.get("XDG_CONFIG_HOME")
    return (Path(config) if config else home / ".config") / "Kamp"


#: The user's real Electron profile, fixed at import from the real
#: environment: a harness child's scratch HOME can't move it.
REAL_USER_DATA_DIR = real_user_data_dir()


def real_profile_files(root: Path = REAL_USER_DATA_DIR) -> list[Path]:
    """Files whose stamps show a write to the profile at *root*.

    Every file under ``Local Storage``, not the directory: LevelDB appends to
    an existing ``.log``, which changes no directory mtime (KAMP-817 review).
    """
    files = [root / "window-state.json", root / "update-state.json"]
    local = root / "Local Storage"
    if local.is_dir():
        files += sorted(p for p in local.rglob("*") if p.is_file())
    return files


def _profile_changes(before: StateSnapshot, after: StateSnapshot) -> list[Path]:
    # Both directions: a file that appeared, and one that disappeared.
    return sorted(set(after.changed(before)) | set(before.changed(after)))


# ---------------------------------------------------------------- results


def read_results(path: Path) -> list[Outcome]:
    """The driver's checks, one JSON object per line; none if it wrote none."""
    if not path.exists():
        return []
    outcomes = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            record = json.loads(line)
            result = cast(Result, record["result"])
            outcomes.append(Outcome(record["name"], result, record.get("detail", "")))
    return outcomes


@dataclass(frozen=True)
class DriverResult:
    """One driver run: its exit code (None when killed on timeout)."""

    exit_code: int | None
    outcomes: list[Outcome]
    log_path: Path

    def complete(self, names: Collection[str]) -> list[Outcome]:
        """The outcomes, if this was a whole run; else :class:`ControlMismatch`.

        A whole run exited 0 or 1, reported every name in *names*, and its
        exit code agrees with its checks. A crash after the first check, or
        a driver that never got going, can then never pass as a control
        that "failed exactly what it must".
        """
        where = f"see {self.log_path}"
        if self.exit_code is None:
            raise ControlMismatch(f"driver killed after the timeout; {where}")
        if self.exit_code not in (EXIT_PASS, EXIT_FAIL):
            raise ControlMismatch(
                f"driver exited {self.exit_code} (harness error), not 0 or 1; {where}"
            )
        missing = set(names) - {o.name for o in self.outcomes}
        if missing:
            raise ControlMismatch(
                f"driver stopped early, no outcome for {sorted(missing)}; {where}"
            )
        all_passed = all(o.passed for o in self.outcomes)
        if (self.exit_code == EXIT_PASS) != all_passed:
            raise ControlMismatch(
                f"driver exit {self.exit_code} disagrees with its checks; {where}"
            )
        return self.outcomes


# ---------------------------------------------------------------- processes


def _group_alive(pgid: int) -> bool:
    killpg = getattr(os, "killpg")
    try:
        killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def kill_electron_survivors(pid_file: Path, timeout: float = 15.0) -> list[int]:
    """Kill whatever ``electron.pid`` names that is still running.

    The Node driver spawns electron-vite ``detached``, in its own process
    group, so ``ProcessTree``'s group kill of a hard-stopped driver does not
    reach it: without this, Electron keeps its window and CDP port. POSIX
    kills the recorded group; Windows ``taskkill /T``s each recorded pid
    (electron-vite, and Electron's own pids in case it was orphaned). A file
    marked ``closed`` means Node shut down cleanly; its pids may since have
    been reused, so nothing is killed. Returns the pids (or group) killed.
    """
    try:
        record = json.loads(pid_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return []  # half-written: Node died before the spawn finished
    if record.get("closed"):
        return []
    pids = [int(p) for p in [record.get("launcher_pid"), *record["electron_pids"]] if p]
    alive = [p for p in pids if pid_alive(p)]
    pgid = record.get("pgid")
    group = bool(pgid) and not _IS_WINDOWS and _group_alive(int(pgid))
    if not alive and not group:
        return []
    if _IS_WINDOWS:
        for pid in alive:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True
            )
    else:
        sigkill = getattr(signal, "SIGKILL")
        if group:
            try:
                getattr(os, "killpg")(int(pgid), sigkill)
            except ProcessLookupError:
                pass
        for pid in alive:
            try:
                os.kill(pid, sigkill)
            except ProcessLookupError:
                pass
    deadline = time.monotonic() + timeout
    while any(pid_alive(p) for p in alive) or (group and _group_alive(int(pgid))):
        if time.monotonic() > deadline:
            raise HarnessTeardownError(f"Electron survivors {alive} would not die")
        time.sleep(0.05)
    killed = list(alive)
    if group and int(pgid) not in killed:
        killed.append(int(pgid))
    pid_file.write_text(
        json.dumps({**record, "closed": True, "killed_by_harness": killed}),
        encoding="utf-8",
    )
    return killed


# ---------------------------------------------------------------- node_modules


def _is_link(path: Path) -> bool:
    """A symlink, or (Windows) a junction, which ``islink`` misses on 3.11."""
    if os.path.islink(path):
        return True
    if not _IS_WINDOWS or not os.path.lexists(path):
        return False
    attrs = getattr(os.lstat(path), "st_file_attributes", 0)
    return bool(attrs & _REPARSE_POINT)


@contextmanager
def linked_node_modules(
    ui_dir: Path, source: Path = MAIN_NODE_MODULES
) -> Iterator[Path]:
    """Link *source* as ``ui_dir/node_modules`` for the block, then unlink it.

    A worktree has no node_modules, and an ``npm ci`` per control costs
    minutes. Windows gets a junction (a symlink needs a privilege). The link
    is removed by itself, never by a recursive delete, and before the
    worktree is: whether ``git worktree remove --force`` or rmtree follows a
    junction depends on the tool, and following it would delete the main
    checkout's real node_modules.
    """
    link = ui_dir / "node_modules"
    if os.path.lexists(link):
        raise RuntimeError(f"{link} already exists; refusing to replace it")
    if _IS_WINDOWS:
        create = getattr(importlib.import_module("_winapi"), "CreateJunction")
        create(str(source), str(link))
    else:
        os.symlink(source, link, target_is_directory=True)
    try:
        yield link
    finally:
        if _is_link(link):
            try:
                os.unlink(link)
            except OSError:
                os.rmdir(link)  # a junction; removes the link, not the target


# ---------------------------------------------------------------- build


def find_node() -> str:
    node = shutil.which("node")
    if node is None:
        raise RuntimeError("node is not on PATH; the Electron harness needs Node 22+")
    return node


def _tail(path: Path, lines: int = 30) -> str:
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(text[-lines:])


def build_renderer(
    ui_dir: Path, *, env: Mapping[str, str], log_path: Path, node: str
) -> None:
    """``electron-vite build`` in *ui_dir*, so ``preview --skipBuild`` runs it.

    Through ``node <electron-vite.js>``, not the ``.cmd`` shim, which Windows
    can only start through a shell. Not ``npm run build``: that typechecks
    too, which a mutant need not pass.
    """
    entry = ui_dir / "node_modules" / "electron-vite" / "bin" / "electron-vite.js"
    if not entry.exists():
        raise RuntimeError(f"{entry} not found: run npm ci in {ui_dir}")
    tree = ProcessTree(
        [node, str(entry), "build"], cwd=ui_dir, env=env, log_path=log_path
    ).start()
    deadline = time.monotonic() + 600
    while tree.poll() is None and time.monotonic() < deadline:
        time.sleep(0.2)
    code = tree.poll()
    tree.stop(hard=code is None)
    if code != 0:
        raise RuntimeError(f"renderer build failed ({code}):\n{_tail(log_path)}")


# ---------------------------------------------------------------- the run


class ElectronRun:
    """A harness daemon on 47483 plus a handoff for one tree's renderer.

    Use as a context manager, then call :meth:`drive` with a Node driver's
    argv. Each run needs its own *scratch*: daemon state, Electron profile,
    results and logs all live under it.
    """

    def __init__(
        self,
        scratch: Path,
        *,
        code_dir: Path = REPO_ROOT,
        ui_dir: Path | None = None,
        seed: Seed = "empty",
        build: bool = True,
        node: str | None = None,
        real_profile: Path = REAL_USER_DATA_DIR,
        daemon_factory: Callable[..., Any] = IsolatedDaemon,
        port_check: Callable[[int], bool] | None = None,
    ) -> None:
        self.layout = ScratchLayout(Path(os.path.realpath(scratch)))
        self.code_dir = code_dir
        self.ui_dir = ui_dir if ui_dir is not None else code_dir / "kamp_ui"
        self.seed = seed
        self.build = build
        self.node = node
        self.real_profile = real_profile
        self._daemon_factory = daemon_factory
        self._port_check_fn = port_check
        self.daemon: Any = None
        self.teardown: list[tuple[str, bool, str]] = []
        self._survivors: list[int] = []
        self._drove = False
        self._profile_before: StateSnapshot | None = None

    def _port_check(self, port: int) -> bool:
        # Looked up per call, so a test can patch the module's port_in_use.
        check = self._port_check_fn or port_in_use
        return check(port)

    # ------------------------------------------------------------ paths

    @property
    def handoff_path(self) -> Path:
        return self.layout.root / "handoff.json"

    @property
    def user_data_dir(self) -> Path:
        return self.layout.root / "electron-user-data"

    @property
    def results_file(self) -> Path:
        return self.layout.root / "results.jsonl"

    @property
    def electron_pid_file(self) -> Path:
        return self.layout.root / "electron.pid"

    # ------------------------------------------------------------ lifecycle

    def start(self) -> "ElectronRun":
        # First, before anything is built, written or spawned: a TCP connect
        # only, so the user's daemon receives no request at all.
        if self._port_check(DEFAULT_PORT):
            raise HarnessRefused(
                f"port {DEFAULT_PORT} already has a listener, probably your own"
                " Kamp. The renderer is hard-wired to that port, so the Electron"
                " harness cannot run next to it; nothing was built or started."
                f" Run it where {DEFAULT_PORT} is free (CI, or with Kamp closed)."
            )
        problem = _guard.isolation_problem(
            self.user_data_dir, self.real_profile, self.layout.root
        )
        if problem:
            raise HarnessRefused(f"Electron profile: {problem}")
        self.layout.create()
        self._profile_before = StateSnapshot.take(real_profile_files(self.real_profile))
        node = self.node or find_node()
        try:
            if self.build:
                build_renderer(
                    self.ui_dir,
                    env=harness_env(self.layout, self.code_dir),
                    log_path=self.layout.logs / "build.out",
                    node=node,
                )
            self.daemon = self._daemon_factory(
                self.layout,
                code_dir=self.code_dir,
                port=DEFAULT_PORT,
                allow_default_port=True,
                seed=self.seed,
            ).start()
            self._write_handoff()
        except BaseException:
            self.stop()
            raise
        return self

    def _write_handoff(self) -> None:
        pid = int(self.daemon.guard_pid)
        handoff = {
            "version": 1,
            "port": DEFAULT_PORT,
            "scratch": str(self.layout.root),
            "state_dir": str(self.layout.state),
            "token_file": str(self.layout.state / ".token"),
            "daemon_pid": pid,
            "marker": str(self.layout.markers / f"harness-loaded.{pid}"),
            "user_data_dir": str(self.user_data_dir),
            "real_user_data_dir": str(self.real_profile),
            "ui_dir": str(self.ui_dir),
            "results_file": str(self.results_file),
            "electron_pid_file": str(self.electron_pid_file),
            "logs": str(self.layout.logs),
        }
        self.user_data_dir.mkdir(parents=True, exist_ok=True)
        self.handoff_path.write_text(json.dumps(handoff, indent=2), encoding="utf-8")

    def driver_env(self) -> dict[str, str]:
        """The driver's env: the guarded harness env plus the handoff.

        HOME/LOCALAPPDATA point at scratch, so Electron main reads the
        scratch token, and a daemon it might spawn loads the guard too.
        """
        env = harness_env(self.layout, self.code_dir)
        env["KAMP_HARNESS_HANDOFF"] = str(self.handoff_path)
        return env

    def drive(
        self, argv: list[str], timeout: float = 900.0, echo: bool = True
    ) -> DriverResult:
        """Run one driver to completion; exit 3 raises :class:`HarnessRefused`."""
        if self.daemon is None:
            raise RuntimeError("ElectronRun not started")
        for stale in (self.results_file, self.electron_pid_file):
            stale.unlink(missing_ok=True)
        log = self.layout.logs / "driver.out"
        tree = ProcessTree(
            argv, cwd=REPO_ROOT, env=self.driver_env(), log_path=log
        ).start()
        deadline = time.monotonic() + timeout
        code = tree.poll()
        while code is None and time.monotonic() < deadline:
            time.sleep(0.2)
            code = tree.poll()
        tree.stop(hard=code is None)
        self._survivors += kill_electron_survivors(self.electron_pid_file)
        self._drove = True
        if echo and log.exists():
            # The whole log: never cut a harness's output short (KAMP-795).
            print(log.read_text(encoding="utf-8", errors="replace"), flush=True)
        if code == EXIT_REFUSED:
            raise HarnessRefused(f"the driver refused to run:\n{_tail(log, 10)}")
        return DriverResult(code, read_results(self.results_file), log)

    def stop(self) -> None:
        """Kill Electron survivors, stop the daemon, and record what is left."""
        try:
            self._survivors += kill_electron_survivors(self.electron_pid_file)
        finally:
            if self.daemon is not None:
                self.daemon.stop()
                self.daemon = None
        checks: list[tuple[str, bool, str]] = [
            (
                "no Electron left for the harness to kill",
                not self._survivors,
                str(self._survivors),
            ),
            (f"{DEFAULT_PORT} free", not self._port_check(DEFAULT_PORT), ""),
        ]
        cdp = self._cdp_port()
        if cdp is not None:
            checks.append((f"CDP port {cdp} free", not self._port_check(cdp), ""))
        leftovers = running_harness_pids(self.layout)
        checks.append(
            ("no guarded process still running", not leftovers, str(leftovers))
        )
        if self._drove:
            local = self.user_data_dir / "Local Storage"
            checks.append(
                ("Chromium used the scratch profile", local.is_dir(), str(local))
            )
        if self._profile_before is not None:
            after = StateSnapshot.take(real_profile_files(self.real_profile))
            changed = _profile_changes(self._profile_before, after)
            checks.append(
                ("real Electron profile unchanged", not changed, str(changed))
            )
        self.teardown = checks

    def _cdp_port(self) -> int | None:
        try:
            port = json.loads(self.electron_pid_file.read_text(encoding="utf-8"))
            return int(port["cdp_port"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    @property
    def teardown_ok(self) -> bool:
        return all(ok for _, ok, _ in self.teardown)

    def report_teardown(self) -> None:
        for name, ok, detail in self.teardown:
            print(f"  {'PASS' if ok else 'FAIL'}  teardown: {name}  {detail}".rstrip())

    def __enter__(self) -> "ElectronRun":
        return self.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()
