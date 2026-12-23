"""KAMP-815: ProcessTree takes the whole process tree down, on every OS.

The daemon's mpv is a grandchild of the harness. A teardown that kills only
the direct child leaves mpv running, holding an audio device and a socket,
and the next run inherits it.
"""

from __future__ import annotations

import sys
import textwrap
import time
from pathlib import Path

import pytest

from scripts.harness.process import ProcessTree, pid_alive

# A child that starts a sleeping grandchild and reports its pid, then sleeps.
_PARENT = textwrap.dedent("""
    import subprocess, sys, time
    g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    print(g.pid, flush=True)
    time.sleep(120)
    """)


def _start(tmp_path: Path) -> tuple[ProcessTree, int]:
    log = tmp_path / "tree.log"
    tree = ProcessTree(
        [sys.executable, "-c", _PARENT], cwd=tmp_path, log_path=log
    ).start()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        text = log.read_text() if log.exists() else ""
        if text.strip():
            return tree, int(text.split()[0])
        time.sleep(0.05)
    tree.stop(hard=True)
    raise AssertionError("child never reported its grandchild")


def test_stop_leaves_neither_child_nor_grandchild(tmp_path: Path) -> None:
    tree, grandchild = _start(tmp_path)
    # Positive control: both are really running before teardown.
    assert pid_alive(tree.pid)
    assert pid_alive(grandchild)

    tree.stop()

    assert tree.poll() is not None
    deadline = time.monotonic() + 10
    while pid_alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not pid_alive(grandchild)
    assert not tree.group_alive()


def test_hard_stop_also_takes_the_grandchild(tmp_path: Path) -> None:
    tree, grandchild = _start(tmp_path)
    tree.stop(hard=True)
    deadline = time.monotonic() + 10
    while pid_alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not pid_alive(grandchild)


def test_stop_is_idempotent(tmp_path: Path) -> None:
    tree, _ = _start(tmp_path)
    tree.stop()
    tree.stop()  # second call must not raise on an already-dead group


def test_context_manager_stops_on_exception(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError):
        with ProcessTree(
            [sys.executable, "-c", "import time; time.sleep(60)"], cwd=tmp_path
        ) as tree:
            pid = tree.pid
            raise RuntimeError("scenario blew up")
    assert not pid_alive(pid)
