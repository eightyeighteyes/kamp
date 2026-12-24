"""Start the guarded Kamp child and collect what it did (KAMP-834).

See ``child.py`` for what runs inside. The parent's part: prove the child
imports the tree under test, start it under ``harness_env`` with a probe
listener for its refusal self-test, stop it the moment the cache reports an
offline miss, and check its guard marker afterwards.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..controls import assert_imported_from
from ..isolation import ScratchLayout, harness_env
from ..process import ProcessTree
from .standin import ProbeListener

CHILD = Path(__file__).resolve().parent / "child.py"

#: The status a child uses for "refused to start" (child.FATAL_EXIT).
FATAL_EXIT = 70


@dataclass
class ChildResult:
    exit_code: int | None
    #: One record per item: strings, plus ``release_score`` (a dict) when
    #: the tree logged a KAMP-76 choice.
    outcomes: list[dict[str, Any]] = field(default_factory=list)
    index_watch: dict[str, Any] = field(default_factory=dict)
    index_library: dict[str, Any] = field(default_factory=dict)
    log: str = ""
    killed_for_abort: bool = False
    timed_out: bool = False
    marker_ok: bool = False
    probe_connections: int = 0
    #: The child's output dir (``requests_items.jsonl`` lives there, KAMP-856).
    out_dir: str = ""

    @property
    def refused(self) -> bool:
        return self.exit_code == FATAL_EXIT


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    return data


def run_child(
    layout: ScratchLayout,
    code_dir: Path,
    *,
    cache_port: int,
    items: Sequence[str],
    abort: threading.Event | None = None,
    timeout: float = 4 * 3600,
    port_guard: bool = True,
    script: Path = CHILD,
    extra: Mapping[str, Any] | None = None,
) -> ChildResult:
    """Run the pipeline over *items* in ``layout.watch``; never raises on
    the child's failures, which are data in the result.

    *port_guard* False is the negative control only: the child must then
    refuse itself (exit 70) because its self-test reaches the probe.
    *script* is another child beside ``child.py`` that reuses its steps
    (the evidence child, KAMP-839); *extra* adds keys to its config.
    """
    env = harness_env(layout, code_dir)
    assert_imported_from(code_dir, env)
    out = layout.root / "kamp-out"
    out.mkdir(parents=True, exist_ok=True)
    with ProbeListener() as probe:
        config = {
            "cache_port": cache_port,
            "probe_port": probe.port,
            "watch": str(layout.watch),
            "library": str(layout.library),
            "db_watch": str(layout.state / "watch-scan.db"),
            "db_library": str(layout.state / "library.db"),
            "out": str(out),
            "items": list(items),
            "port_guard": port_guard,
            **(extra or {}),
        }
        config_path = layout.root / "child-config.json"
        config_path.write_text(json.dumps(config, indent=1), encoding="utf-8")
        log_path = layout.logs / "kamp-child.log"
        tree = ProcessTree(
            [sys.executable, str(script), str(config_path)],
            cwd=code_dir,
            env=env,
            log_path=log_path,
        )
        result = ChildResult(exit_code=None, out_dir=str(out))
        with tree:
            deadline = time.monotonic() + timeout
            while tree.poll() is None:
                if abort is not None and abort.is_set():
                    result.killed_for_abort = True
                    break
                if time.monotonic() > deadline:
                    result.timed_out = True
                    break
                time.sleep(0.2)
            pid = tree.pid
            result.exit_code = tree.poll()
        result.probe_connections = probe.connections
    result.marker_ok = (layout.markers / f"harness-loaded.{pid}").exists()
    result.log = log_path.read_text(encoding="utf-8", errors="replace")
    outcomes_path = out / "outcomes.jsonl"
    if outcomes_path.exists():
        result.outcomes = [
            json.loads(line)
            for line in outcomes_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    result.index_watch = _read_json(out / "index_watch.json")
    result.index_library = _read_json(out / "index_library.json")
    return result
