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
import importlib.util
import inspect
import json
import os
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


def _load_netguard() -> ModuleType:
    """``scripts/harness/netguard.py``, by path (KAMP-854).

    One copy of the network guard for this file and every harness child;
    the beets child loads it the same way under ``-I``. Stdlib only.
    """
    name = "kamp_harness_netguard"
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().parent.parent / "netguard.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_netguard: Any = _load_netguard()
HarnessNetworkBlocked = _netguard.HarnessNetworkBlocked
is_loopback_host: Callable[[str | bytes | None], bool] = _netguard.is_loopback_host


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
    _netguard.install_network_guard()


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


def _mb_host() -> str:
    return os.environ.get("KAMP_HARNESS_MB_HOST", "")


def _patch_musicbrainz(module: ModuleType) -> None:
    """Point musicbrainzngs at the harness's loopback cache (KAMP-861).

    ``KAMP_HARNESS_MB_HOST`` (``127.0.0.1:<port>``) reaches the daemon, its
    pipeline workers and the MusicBrainz broker alike; the product has no
    test hook for this. Its rate limiter is left on.
    """
    host = _mb_host()
    set_hostname = getattr(module, "set_hostname", None)
    if host and set_hostname is not None:
        set_hostname(host, use_https=False)


class _PatchingLoader(importlib.abc.Loader):
    """Runs the real loader, then patches the module it produced."""

    def __init__(
        self,
        inner: importlib.abc.Loader,
        patch: Callable[[ModuleType], None] = _patch_playback,
    ) -> None:
        self._inner = inner
        self._patch = patch

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> Any:
        return self._inner.create_module(spec)

    def exec_module(self, module: ModuleType) -> None:
        self._inner.exec_module(module)
        self._patch(module)

    def __getattr__(self, name: str) -> Any:
        # get_source, get_resource_reader, ...: whatever the real loader has.
        return getattr(self._inner, name)


class _ImportHook(importlib.abc.MetaPathFinder):
    """Intercepts the import of one module, wherever it comes from, and
    patches it once loaded.

    A post-import hook rather than an eager import: importing kamp here would
    run before PYTHONPATH's tree-under-test is settled, and every child that
    never needs the module would pay for it.
    """

    def __init__(self, target: str, patch: Callable[[ModuleType], None]) -> None:
        self.target = target
        self.patch = patch

    def find_spec(
        self, fullname: str, path: Sequence[str] | None, target: Any = None
    ) -> importlib.machinery.ModuleSpec | None:
        if fullname != self.target:
            return None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(fullname, path, target)
            if spec is not None:
                if spec.loader is not None:
                    spec.loader = _PatchingLoader(spec.loader, self.patch)
                return spec
        return None


def _install_musicbrainz_hooks() -> None:
    host = _mb_host()
    if not host:
        return
    sys.meta_path.insert(0, _ImportHook("musicbrainzngs", _patch_musicbrainz))
    directory = os.environ.get("KAMP_HARNESS_MARKER_DIR")
    if directory:
        _netguard.record_connects(int(host.rsplit(":", 1)[1]), Path(directory))


#: KAMP-862: musicbrainzngs's own tries per broker call (``BrokerConfig.
#: inner_retries``, production's 8). One try means a 503 is not asked again
#: either, so a forced one costs 1 request and no wait instead of about 16
#: over 90 s (KAMP-895).
MB_INNER_RETRIES_ENV = "KAMP_HARNESS_MB_INNER_RETRIES"


def set_init_default(cls: Any, name: str, value: Any) -> None:
    """Rewrite the default of *name* in ``cls.__init__``, found by name.

    A frozen dataclass binds its field defaults into ``__init__``'s
    ``__defaults__`` (or ``__kwdefaults__``) when the class is created, so
    setting the class attribute changes nothing a caller constructs.
    """
    init = cls.__init__
    params = inspect.signature(init).parameters
    param = params.get(name)
    if param is None or param.default is inspect.Parameter.empty:
        raise LookupError(f"{cls.__name__}.__init__ has no defaulted {name!r}")
    if param.kind is inspect.Parameter.KEYWORD_ONLY:
        kw = dict(init.__kwdefaults__ or {})
        kw[name] = value
        init.__kwdefaults__ = kw
        return
    positional = [
        p.name
        for p in params.values()
        if p.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    defaults = list(init.__defaults__ or ())
    defaulted = positional[len(positional) - len(defaults) :]
    defaults[defaulted.index(name)] = value
    init.__defaults__ = tuple(defaults)


def _mb_inner_retries() -> int | None:
    raw = os.environ.get(MB_INNER_RETRIES_ENV, "")
    if not raw:
        return None
    value = int(raw)
    if value < 1:
        # 0 would send nothing; refused rather than silently meaningless.
        _fatal(f"{MB_INNER_RETRIES_ENV}={raw} is below 1")
    return value


def _patch_broker(module: ModuleType) -> None:
    """Apply ``KAMP_HARNESS_MB_INNER_RETRIES`` to ``BrokerConfig``, and write
    ``markers/broker-config.<pid>`` with the effective value, read back from
    a fresh ``BrokerConfig()`` so a knob that did nothing shows."""
    value = _mb_inner_retries()
    cls = getattr(module, "BrokerConfig", None)
    record: dict[str, Any] = {"pid": os.getpid(), "requested": value}
    if cls is None:
        record["inner_retries"] = "unavailable"
    else:
        if value is not None:
            set_init_default(cls, "inner_retries", value)
        record["inner_retries"] = cls().inner_retries
    directory = os.environ.get("KAMP_HARNESS_MARKER_DIR")
    if directory:
        Path(directory).mkdir(parents=True, exist_ok=True)
        (Path(directory) / f"broker-config.{os.getpid()}").write_text(
            json.dumps(record), encoding="utf-8"
        )


def _install_broker_hook() -> bool:
    if _mb_inner_retries() is None:
        return False
    sys.meta_path.insert(0, _ImportHook("kamp_daemon.mb_broker", _patch_broker))
    return True


#: Test-only: skip the requests hook, so the hook's negative control can
#: show a daemon-side request leaves no record without it. The marker then
#: lacks ``requests_record``, and IsolatedDaemon refuses such a daemon.
NO_REQUESTS_HOOK_ENV = "KAMP_HARNESS_NO_REQUESTS_HOOK"


def _install_requests_hook() -> bool:
    """Record every ``requests`` call to a real host (KAMP-874), once
    ``requests`` is imported. Returns whether the hook is installed."""
    if os.environ.get(NO_REQUESTS_HOOK_ENV) == "1":
        return False
    directory = os.environ.get("KAMP_HARNESS_MARKER_DIR")
    if not directory:
        return False  # _write_marker refuses the process anyway

    def patch(_module: ModuleType) -> None:
        _netguard.record_requests(Path(directory))

    sys.meta_path.insert(0, _ImportHook("requests", patch))
    return True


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
        sys.meta_path.insert(0, _ImportHook("kamp_core.playback", _patch_playback))
        _install_musicbrainz_hooks()
        guards = ["state_dir", "keychain", "keyring", "network", "playback"]
        if _mb_host():
            guards.append("musicbrainz_host")
        if _install_broker_hook():
            guards.append("mb_inner_retries")
        guards.append(
            "requests_record" if _install_requests_hook() else "no_requests_hook"
        )
        _write_marker(guards)
    except BaseException as exc:  # noqa: BLE001 - fail closed on anything
        _fatal(f"guard failed to install: {type(exc).__name__}: {exc}")


# Only when Python itself loaded this file as `sitecustomize`. The harness
# parent imports it as scripts.harness._site.sitecustomize for the helpers
# above, and must never guard (or double-guard) itself that way.
if __name__ == "sitecustomize" and os.environ.get("KAMP_HARNESS") == "1":
    activate()
