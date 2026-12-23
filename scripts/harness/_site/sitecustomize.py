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

import importlib.abc
import importlib.machinery
import ipaddress
import json
import os
import socket
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Mapping, NoReturn, Sequence

# keyring is a kamp runtime dependency, so it is importable wherever kamp is.
# MemoryKeyring has to be a module attribute: PYTHON_KEYRING_BACKEND names it as
# "sitecustomize.MemoryKeyring", and keyring resolves that with getattr.
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError

#: Exit status of a child that refused to start. Distinct from anything the
#: daemon itself returns, so a harness can tell "guard fired" from "crashed".
FATAL_EXIT = 70
FATAL_PREFIX = "KAMP_HARNESS_FATAL"

_KEYCHAIN_MODULES = ("kamp_core.macos_keychain", "kamp_core.win_credential")


class HarnessNetworkBlocked(ConnectionRefusedError):
    """A harness child tried to reach a non-loopback address.

    An ``OSError`` subclass on purpose: requests, urllib3 and asyncio already
    handle connection failures, so product code degrades the way it does
    offline instead of crashing on an exception type it has never seen.
    """


class MemoryKeyring(KeyringBackend):
    """A keyring held in a dict, so nothing reaches an OS credential store.

    With the keychain modules blocked, ``kamp_core.library`` falls back to the
    ``keyring`` module, whose default macOS backend is the Login Keychain.
    This replaces that default in every harness child.
    """

    priority = 1

    def __init__(self) -> None:
        # KeyringBackend.__init__ only reads KEYRING_PROPERTY_* env vars into
        # attributes, which this backend has none of; skipping it also avoids
        # calling an untyped function from strict-typed code.
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        try:
            del self.store[(service, username)]
        except KeyError:
            raise PasswordDeleteError(username) from None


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


def is_loopback_host(host: str | bytes | None) -> bool:
    """True for ``localhost`` and loopback IP literals (v4, v6, v4-mapped v6)."""
    if host is None:
        return False
    name = host.decode() if isinstance(host, bytes) else host
    if name.lower() == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(name.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_loopback
    return ip.is_loopback


# ---------------------------------------------------------------- activation


def _fatal(message: str) -> NoReturn:
    # os._exit, not sys.exit: a SystemExit raised from sitecustomize is caught
    # by site.py, which prints a warning and carries on unguarded.
    sys.stderr.write(f"{FATAL_PREFIX}: {message}\n")
    sys.stderr.flush()
    os._exit(FATAL_EXIT)


def _check_state_dir() -> None:
    real = os.environ.get("KAMP_HARNESS_REAL_STATE_DIR")
    scratch = os.environ.get("KAMP_HARNESS_SCRATCH")
    if not real or not scratch:
        _fatal("KAMP_HARNESS=1 without KAMP_HARNESS_REAL_STATE_DIR/SCRATCH")
    problem = isolation_problem(
        state_dir_from_env(os.environ), Path(real), Path(scratch)
    )
    if problem:
        _fatal(problem)


def _block_keychain_modules() -> None:
    # A None entry makes `from . import macos_keychain` raise ImportError, which
    # kamp_core.library already catches, leaving _mac_kc/_win_cred None on any
    # tree. sys.modules is typed as holding modules only, hence the cast.
    modules: dict[str, Any] = sys.modules
    for name in _KEYCHAIN_MODULES:
        modules[name] = None


def _install_keyring() -> None:
    # Belt and braces with PYTHON_KEYRING_BACKEND: the env var makes keyring
    # import this module by name, which a sandboxed child may be refused.
    import keyring

    keyring.set_keyring(MemoryKeyring())


def _install_network_guard() -> None:
    """Refuse non-loopback connects and DNS lookups in this process.

    Covers everything that goes through Python's socket module: requests,
    urllib3, urllib, asyncio's default loop. It does not cover C code that
    opens its own sockets (uvloop's libuv resolver, mpv); see the README.
    """
    inet = (socket.AF_INET, socket.AF_INET6)
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_getaddrinfo = socket.getaddrinfo

    def check(sock: socket.socket, address: Any) -> None:
        if sock.family in inet:
            host = address[0] if isinstance(address, tuple) else address
            if not is_loopback_host(host):
                raise HarnessNetworkBlocked(
                    f"harness blocked a connection to {host!r} (non-loopback)"
                )

    def connect(self: socket.socket, address: Any) -> None:
        check(self, address)
        original_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> int:
        check(self, address)
        return original_connect_ex(self, address)

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        # None and "" are the passive/any-address forms used for bind().
        if host not in (None, "", b"") and not is_loopback_host(host):
            raise HarnessNetworkBlocked(
                f"harness blocked a DNS lookup of {host!r} (non-loopback)"
            )
        return original_getaddrinfo(host, *args, **kwargs)

    # setattr, because mypy rightly objects to assigning over a method; the
    # replacement keeps the same signature.
    setattr(socket.socket, "connect", connect)
    setattr(socket.socket, "connect_ex", connect_ex)
    setattr(socket, "getaddrinfo", getaddrinfo)


def _append_ipc_record(record: dict[str, Any]) -> None:
    path = os.environ.get("KAMP_HARNESS_MPV_IPC_FILE")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


def _patch_playback(module: ModuleType) -> None:
    """Wrap MpvPlaybackEngine._spawn_mpv once kamp_core.playback has loaded.

    Appends ``--ao=null`` (no audio device; see the README for what that
    hides) and records mpv's IPC endpoint so a harness can talk to the same
    mpv. An older tree without ``_spawn_mpv`` gets an "unavailable" record, so
    a harness that needs the endpoint fails loudly instead of waiting.
    """
    engine = getattr(module, "MpvPlaybackEngine", None)
    original: Callable[..., Any] | None = getattr(engine, "_spawn_mpv", None)
    if engine is None or original is None:
        _append_ipc_record({"pid": os.getpid(), "server_arg": "unavailable"})
        return
    ao_null = os.environ.get("KAMP_HARNESS_AO_NULL") == "1"
    spawn = original

    def _spawn_mpv(
        self: Any, metering_args: Sequence[str], *rest: Any, **kwargs: Any
    ) -> Any:
        args = [*metering_args, "--ao=null"] if ao_null else list(metering_args)
        _append_ipc_record(
            {
                "pid": os.getpid(),
                "server_arg": getattr(getattr(self, "_ipc", None), "server_arg", None),
                # The daemon runs two engines (KAMP-651); the main one meters.
                "metering": getattr(self, "_metering", None),
            }
        )
        return spawn(self, args, *rest, **kwargs)

    setattr(engine, "_spawn_mpv", _spawn_mpv)


class _PatchingLoader(importlib.abc.Loader):
    """Runs the real loader, then patches the module it produced."""

    def __init__(self, inner: importlib.abc.Loader) -> None:
        self._inner = inner

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> Any:
        return self._inner.create_module(spec)

    def exec_module(self, module: ModuleType) -> None:
        self._inner.exec_module(module)
        _patch_playback(module)

    def __getattr__(self, name: str) -> Any:
        # get_source, get_resource_reader, ...: whatever the real loader has.
        return getattr(self._inner, name)


class _PlaybackHook(importlib.abc.MetaPathFinder):
    """Intercepts the import of kamp_core.playback, wherever it comes from.

    A post-import hook rather than an eager import: importing kamp here would
    run before PYTHONPATH's tree-under-test is settled, and every child that
    never plays audio would pay for it.
    """

    TARGET = "kamp_core.playback"

    def find_spec(
        self, fullname: str, path: Sequence[str] | None, target: Any = None
    ) -> importlib.machinery.ModuleSpec | None:
        if fullname != self.TARGET:
            return None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(fullname, path, target)
            if spec is not None:
                if spec.loader is not None:
                    spec.loader = _PatchingLoader(spec.loader)
                return spec
        return None


def _write_marker(guards: list[str]) -> None:
    """Prove to the harness parent that this process is guarded.

    Written last, after every guard is in place: a marker means all of them
    are active. The daemon is refused if its pid has no marker.
    """
    directory = os.environ.get("KAMP_HARNESS_MARKER_DIR")
    if not directory:
        _fatal("KAMP_HARNESS=1 without KAMP_HARNESS_MARKER_DIR")
    Path(directory).mkdir(parents=True, exist_ok=True)
    record = {
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "python": sys.executable,
        "guards": guards,
    }
    (Path(directory) / f"harness-loaded.{os.getpid()}").write_text(
        json.dumps(record), encoding="utf-8"
    )


def activate() -> None:
    """Install every guard, or exit the process. Never returns half-guarded."""
    try:
        _check_state_dir()
        _block_keychain_modules()
        _install_keyring()
        _install_network_guard()
        sys.meta_path.insert(0, _PlaybackHook())
        _write_marker(["state_dir", "keychain", "keyring", "network", "playback"])
    except BaseException as exc:  # noqa: BLE001 - fail closed on anything
        _fatal(f"guard failed to install: {type(exc).__name__}: {exc}")


# Only when Python itself loaded this file as `sitecustomize`. The harness
# parent imports it as scripts.harness._site.sitecustomize for the helpers
# above, and must never guard (or double-guard) itself that way.
if __name__ == "sitecustomize" and os.environ.get("KAMP_HARNESS") == "1":
    activate()
