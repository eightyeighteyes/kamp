"""The beets side of a tag-compare run: one guarded child (KAMP-854).

Started by ``beets_side.run_beets`` as ``<beets venv python> -I -u
beets_child.py <child-config.json>``. That venv has no Kamp, no keyring and
no ``sitecustomize``, and ``-I`` ignores PYTHONPATH, so nothing guards this
process until it guards itself. In order, before any beets code:

1. Load ``scripts/harness/netguard.py`` by path and install layer 1 (no
   non-loopback connect, no DNS of a non-loopback name), then, unless the
   negative control turned it off, layer 2 (loopback cache port only) and
   the requests guard. Any failure exits 70.
2. Self-test against a TEST-NET literal and the parent's loopback probe
   port; anything not refused by the harness exits 70.
3. Write ``markers/beets-loaded.<pid>``: the parent refuses a run whose
   child pid has no marker.
4. Refuse any beets but the pinned version (``any_version`` overrides).

Then ``beets.ui.main(["import", <in>])`` in process (it reads BEETSDIR's
config.yaml; it calls ``sys.exit``, so ``SystemExit`` is caught), and a
small dump of the beets library.

Run by path, standard library only at module level: it must import in a
venv that has only beets and its dependencies.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import traceback
from pathlib import Path
from types import ModuleType
from typing import Any, NoReturn

FATAL_EXIT = 70


def _fatal(message: str) -> NoReturn:
    sys.stderr.write(f"KAMP_HARNESS_FATAL: {message}\n")
    sys.stderr.flush()
    os._exit(FATAL_EXIT)


def _load(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("kamp_harness_netguard", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["kamp_harness_netguard"] = module
    spec.loader.exec_module(module)
    return module


def _guard(cfg: dict[str, Any]) -> list[str]:
    """Install the guards; return their names. Exits 70 on any failure."""
    try:
        ng: Any = _load(Path(cfg["netguard"]))
        ng.install_network_guard()
        guards = ["network"]
        if cfg.get("port_guard", True):
            port = int(cfg["cache_port"])
            ng.install_port_guard({port})
            ng.install_requests_guard(port)
            guards += ["port", "requests"]
    except BaseException as exc:  # noqa: BLE001 - fail closed on anything
        _fatal(f"guard failed to install: {type(exc).__name__}: {exc}")
    leaks = ng.self_test(int(cfg["probe_port"]))
    if leaks:
        _fatal(f"network self-test failed, not refused: {leaks}")
    return list(guards)


def _write_marker(cfg: dict[str, Any], guards: list[str]) -> None:
    markers = Path(cfg["markers"])
    markers.mkdir(parents=True, exist_ok=True)
    (markers / f"beets-loaded.{os.getpid()}").write_text(
        json.dumps({"pid": os.getpid(), "python": sys.executable, "guards": guards}),
        encoding="utf-8",
    )


def _dump(cfg: dict[str, Any]) -> None:
    out = Path(cfg["out"])
    out.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {}
    try:
        from beets.library import Library

        lib = Library(cfg["db"])
        data = {
            "albums": len(list(lib.albums())),
            "items": len(list(lib.items())),
        }
    except Exception as exc:  # noqa: BLE001 - recorded, not fatal
        data = {"error": f"{type(exc).__name__}: {exc}"}
    (out / "beets-db.json").write_text(json.dumps(data), encoding="utf-8")


def main(config_path: str) -> int:
    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    guards = _guard(cfg)
    _write_marker(cfg, guards)

    import beets

    version = getattr(beets, "__version__", "")
    if version != cfg["version"] and not cfg.get("any_version"):
        _fatal(f"beets {version} is not the pinned {cfg['version']}")

    from beets import ui

    code = 0
    try:
        ui.main(["import", cfg["in_dir"]])
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    except Exception:  # noqa: BLE001 - a crash is a result
        traceback.print_exc()
        code = 1
    _dump(cfg)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
