"""A real kamp daemon on scratch state, proven isolated before use (KAMP-815).

``IsolatedDaemon`` refuses to hand back a daemon unless every check passes:

1. the state dir does not overlap production, and the port is free (47483
   only with ``allow_default_port``);
2. a child started like the daemon imports kamp from ``code_dir``;
3. after start-up, the daemon process (behind a Windows venv launcher stub,
   its child) has a sitecustomize marker, so the guard is loaded in *that*
   process, not just in a sibling probe;
4. the daemon answers the scratch token (a foreign daemon answers 401);
5. daemon.log's start-up line names ``code_dir`` as the install path.

Any refusal tears down whatever was started.
"""

from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path
from types import TracebackType
from typing import Literal, Union

from .api import ApiClient, ApiError, LogTail, WsRecorder
from .controls import WrongTreeError, assert_imported_from
from .isolation import (
    REPO_ROOT,
    HarnessIsolationError,
    ScratchLayout,
    check_port,
    free_port,
    harness_env,
    port_in_use,
    seed_from_production,
)
from .media import SyntheticLibrary, find_mpv
from .process import HarnessTeardownError, ProcessTree, pid_alive

Seed = Union[Literal["empty", "production"], Path, SyntheticLibrary]

#: Guards sitecustomize must report before the daemon is trusted.
#: ``requests_record`` (KAMP-874): every daemon-side request to a real host
#: leaves a ``markers/requests.<pid>`` record.
_REQUIRED_GUARDS = {
    "state_dir",
    "keychain",
    "keyring",
    "network",
    "playback",
    "requests_record",
}


class DaemonStartError(RuntimeError):
    """The daemon exited or never listened."""


class GuardNotLoaded(HarnessIsolationError):
    """The daemon process has no sitecustomize marker: it runs unguarded."""


class HarnessNotOwner(HarnessIsolationError):
    """The listener rejected the scratch token, so it is someone else's daemon."""


def running_harness_pids(layout: ScratchLayout) -> list[int]:
    """Pids that loaded this run's guard and are still alive (leftovers)."""
    pids = []
    for marker in layout.markers.glob("harness-loaded.*"):
        pid = int(marker.suffix.lstrip("."))
        if pid_alive(pid):
            pids.append(pid)
    return pids


def guarded_pid(markers: Path, root_pid: int) -> int | None:
    """The pid of the nearest guarded process at or below *root_pid*, or None.

    On Windows a venv's python.exe is a launcher stub that starts the real
    interpreter as a child, so the pid the harness spawned is not the pid that
    ran sitecustomize and wrote the marker. Each marker records its own ppid,
    so walk those links down from *root_pid*, shallowest first. Only
    descendants count: an unrelated marker in the directory never qualifies.
    """
    children: dict[int, list[int]] = {}
    for marker in markers.glob("harness-loaded.*"):
        try:
            record = json.loads(marker.read_text(encoding="utf-8"))
            children.setdefault(int(record["ppid"]), []).append(int(record["pid"]))
        except (OSError, ValueError, KeyError, TypeError):
            continue  # half-written or foreign file: not evidence of a guard
    level = [root_pid]
    seen = {root_pid}
    while level:
        for pid in level:
            if (markers / f"harness-loaded.{pid}").exists():
                return pid
        level = [c for p in level for c in children.get(p, []) if c not in seen]
        seen.update(level)
    return None


class IsolatedDaemon:
    """Start, observe and stop one real daemon. Use as a context manager.

    *seed* picks the starting library: ``"empty"``; a :class:`SyntheticLibrary`
    (paths.library points at it); a database file to copy in; or
    ``"production"``, a scrubbed copy of the real one, which needs
    ``allow_production_copy=True`` (see ``seed_from_production``).

    ``ao_null`` (default) gives mpv no audio device. That hides buffer-timing
    bugs (KAMP-508); see the README before relying on it for audio behaviour.
    """

    def __init__(
        self,
        scratch: Path | ScratchLayout,
        *,
        code_dir: Path = REPO_ROOT,
        port: int | None = None,
        allow_default_port: bool = False,
        seed: Seed = "empty",
        allow_production_copy: bool = False,
        ao_null: bool = True,
        log_level: str = "DEBUG",
        mpv_bin: Path | None = None,
        python: str = sys.executable,
        start_timeout: float = 90.0,
    ) -> None:
        self.layout = (
            scratch if isinstance(scratch, ScratchLayout) else ScratchLayout(scratch)
        )
        self.code_dir = code_dir
        self.port: int | None = port
        self.allow_default_port = allow_default_port
        self.seed = seed
        self.allow_production_copy = allow_production_copy
        self.ao_null = ao_null
        self.log_level = log_level
        self.mpv_bin = mpv_bin
        self.python = python
        self.start_timeout = start_timeout
        self.tree: ProcessTree | None = None
        self._guard_pid: int | None = None
        self.env: dict[str, str] = {}
        self._api: ApiClient | None = None
        self._recorders: list[WsRecorder] = []
        self._starts = 0

    # ------------------------------------------------------------ properties

    @property
    def api(self) -> ApiClient:
        if self._api is None:
            raise RuntimeError("daemon not started")
        return self._api

    @property
    def pid(self) -> int:
        if self.tree is None:
            raise RuntimeError("daemon not started")
        return self.tree.pid

    @property
    def guard_pid(self) -> int:
        """The pid that loaded the guard: the daemon, or on Windows its child."""
        if self._guard_pid is None:
            raise RuntimeError("daemon not verified")
        return self._guard_pid

    @property
    def log(self) -> LogTail:
        return LogTail(self.layout.daemon_log)

    @property
    def library_root(self) -> Path:
        if isinstance(self.seed, SyntheticLibrary):
            return self.seed.root
        return self.layout.library

    # ------------------------------------------------------------ lifecycle

    def start(self) -> "IsolatedDaemon":
        self.layout.create()
        if self.port is None:
            self.port = free_port()
        check_port(self.port, allow_default_port=self.allow_default_port)
        if self.seed == "production" and not self.allow_production_copy:
            # Same refusal seed_from_production makes, but before the slower
            # tree check, so a misconfigured call fails fast.
            seed_from_production(self.layout.state)
        mpv = self.mpv_bin or find_mpv()
        self.env = self._child_env(
            harness_env(self.layout, self.code_dir, ao_null=self.ao_null, mpv_bin=mpv)
        )
        assert_imported_from(self.code_dir, self.env, self.python)
        self._seed()
        self._configure()
        self._spawn()
        return self

    def _child_env(self, env: dict[str, str]) -> dict[str, str]:
        """Hook for tests: the env the daemon is started with."""
        return env

    def _daemon_argv(self) -> list[str]:
        return [
            self.python,
            "-m",
            "kamp_daemon",
            "--log-level",
            self.log_level,
            "daemon",
            "--port",
            str(self.port),
        ]

    def _seed(self) -> None:
        if self.seed == "production":
            seed_from_production(
                self.layout.state, allow_production_copy=self.allow_production_copy
            )
        elif isinstance(self.seed, Path):
            shutil.copyfile(self.seed, self.layout.state / "library.db")

    def _configure(self) -> None:
        """Point the scratch config at the scratch library and watch folder.

        Through the tree's own CLI, under the guarded env, so it writes the
        scratch library.db with that tree's schema.
        """
        for key, value in (
            ("paths.library", self.library_root),
            ("paths.watch_folder", self.layout.watch),
        ):
            result = ProcessTree(
                [self.python, "-m", "kamp_daemon", "config", "set", key, str(value)],
                cwd=self.code_dir,
                env=self.env,
                log_path=self.layout.logs / "config.out",
            ).start()
            deadline = time.monotonic() + 60
            while result.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            code = result.poll()
            result.stop()
            if code != 0:
                raise DaemonStartError(
                    f"config set {key} failed ({code}): {self._tail('config.out')}"
                )

    def _tail(self, name: str, lines: int = 20) -> str:
        path = self.layout.logs / name
        if not path.exists():
            return ""
        return "\n".join(
            path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
        )

    def _spawn(self) -> None:
        assert self.port is not None
        self._starts += 1
        self._guard_pid = None
        out = f"daemon-{self._starts}.out"
        mark = self.log.mark()
        self.tree = ProcessTree(
            self._daemon_argv(),
            cwd=self.code_dir,
            env=self.env,
            log_path=self.layout.logs / out,
        ).start()
        try:
            self._wait_listening(out)
            self._verify_guard()
            self._verify_owner()
            self._verify_log_tree(mark)
        except BaseException:
            self._kill_tree(hard=True)
            raise

    def _wait_listening(self, out: str) -> None:
        assert self.tree is not None and self.port is not None
        deadline = time.monotonic() + self.start_timeout
        while not port_in_use(self.port):
            code = self.tree.poll()
            if code is not None:
                raise DaemonStartError(
                    f"daemon exited with {code} before listening:\n{self._tail(out)}"
                )
            if time.monotonic() > deadline:
                raise DaemonStartError(
                    f"daemon not listening on {self.port} after"
                    f" {self.start_timeout}s:\n{self._tail(out)}"
                )
            time.sleep(0.1)
        if self.tree.poll() is not None:
            # Something else took the port between free_port() and bind.
            raise HarnessNotOwner(f"port {self.port} answered, but our daemon exited")

    def _verify_guard(self) -> None:
        pid = guarded_pid(self.layout.markers, self.pid)
        if pid is None:
            found = sorted(p.name for p in self.layout.markers.glob("harness-loaded.*"))
            raise GuardNotLoaded(
                f"daemon pid {self.pid} or its descendants have no harness-loaded"
                " marker: sitecustomize did not load, so the keychain and network"
                f" guards are off (markers present: {found})"
            )
        marker = self.layout.markers / f"harness-loaded.{pid}"
        guards = set(json.loads(marker.read_text(encoding="utf-8"))["guards"])
        missing = _REQUIRED_GUARDS - guards
        if missing:
            raise GuardNotLoaded(f"daemon pid {pid} lacks guards {sorted(missing)}")
        self._guard_pid = pid

    def _verify_owner(self) -> None:
        token = (self.layout.state / ".token").read_text(encoding="utf-8").strip()
        api = ApiClient(f"http://127.0.0.1:{self.port}", token)
        try:
            api.state()
        except ApiError as exc:
            raise HarnessNotOwner(
                f"port {self.port} rejected the scratch token ({exc.status}); it is"
                " not the daemon this harness started"
            ) from None
        self._api = api

    def _verify_log_tree(self, mark: int) -> None:
        line = self.log.wait_for_line("(Python ", mark, timeout=15)
        # "kamp <version> (Python <ver>, <install_path>)"
        install = Path(line.rsplit(", ", 1)[-1].rstrip(")").strip())
        if not install.resolve().is_relative_to(self.code_dir.resolve()):
            raise WrongTreeError(
                f"daemon.log says the daemon runs from {install}, not {self.code_dir}"
            )

    def stop(self) -> None:
        """Settle playback, stop the tree, and wait for the port to free up.

        The settle matters: the Lua fade applies a pause a few hundred ms after
        /player/pause. Killing mid-fade is harmless here, but the same settle
        between scenarios is what keeps one scenario's pause from landing on
        the next (KAMP-793 harness: 8 of 12 failures).
        """
        if self.tree is None:
            return
        self.settle()
        for rec in self._recorders:
            rec.close()
        self._recorders.clear()
        self._kill_tree(hard=False)

    def settle(self, timeout: float = 5.0) -> None:
        """Pause, wait until the daemon reports paused, then wait 1 s more."""
        if self._api is None or self.tree is None or self.tree.poll() is not None:
            return
        try:
            self._api.post("/api/v1/player/pause")
            self._api.wait_for(lambda s: not s.get("playing"), timeout, "paused")
        except (ApiError, OSError, TimeoutError):
            return  # nothing playing, or the daemon is already going away
        time.sleep(1.0)

    def restart(self, hard: bool = True) -> None:
        """Kill the daemon and start it again on the same state.

        Hard by default, which is what a crash looks like. The daemon saves
        the playback position every 5 s, so a restore scenario must wait more
        than that before calling this.
        """
        self._kill_tree(hard=hard)
        self._spawn()

    def _kill_tree(self, hard: bool) -> None:
        if self.tree is None:
            return
        self.tree.stop(hard=hard, grace=10.0)
        deadline = time.monotonic() + 15
        while self.port is not None and port_in_use(self.port):
            if time.monotonic() > deadline:
                raise HarnessTeardownError(f"port {self.port} still busy after stop")
            time.sleep(0.1)

    # ------------------------------------------------------------ observers

    def recorder(self) -> WsRecorder:
        """A WebSocket recorder, closed automatically on stop()."""
        assert self.port is not None
        rec = WsRecorder(self.port, self.api.token)
        self._recorders.append(rec)
        return rec

    def mpv_ipc(self, timeout: float = 10.0) -> str:
        """The IPC endpoint of this daemon's main mpv (the metering engine)."""
        deadline = time.monotonic() + timeout
        while True:
            for record in self._ipc_records():
                if record.get("server_arg") == "unavailable":
                    raise RuntimeError(
                        "the tree under test has no _spawn_mpv; mpv IPC unavailable"
                    )
                if record.get("metering") and record.get("server_arg"):
                    return str(record["server_arg"])
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"no mpv IPC record for daemon pid {self._guard_pid}"
                )
            time.sleep(0.1)

    def _ipc_records(self) -> list[dict[str, object]]:
        path = self.layout.mpv_ipc_file
        if not path.exists():
            return []
        records = [json.loads(line) for line in path.read_text().splitlines() if line]
        return [r for r in records if r.get("pid") == self._guard_pid]

    def __enter__(self) -> "IsolatedDaemon":
        return self.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()
