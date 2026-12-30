"""KAMP-815: IsolatedDaemon refuses every way of ending up on the wrong daemon.

The refusals run against a stand-in daemon (a few lines of http.server), so
each check is exercised without starting the real thing. Starting a real
daemon with the guard deliberately removed would put it on the developer's
keychain, which is exactly what the guard is for. The ``harness``-marked test
at the bottom starts the real daemon and mpv.
"""

from __future__ import annotations

import json
import socket
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from scripts.harness import daemon as daemon_mod
from scripts.harness.controls import WrongTreeError
from scripts.harness.daemon import (
    DaemonStartError,
    GuardNotLoaded,
    HarnessNotOwner,
    IsolatedDaemon,
    guarded_pid,
)
from scripts.harness.isolation import (
    DEFAULT_PORT,
    REPO_ROOT,
    SITE_DIR,
    HarnessIsolationError,
    HarnessPortInUse,
    free_port,
    port_in_use,
)
from scripts.harness.media import build_library

_FAKE = textwrap.dedent("""
    import json, os, sys
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from pathlib import Path

    port, mode, code_dir = int(sys.argv[1]), sys.argv[2], sys.argv[3]
    if sys.platform == "win32":
        state = Path(os.environ["LOCALAPPDATA"]) / "kamp"
    else:
        state = Path(os.environ["HOME"]) / ".local" / "share" / "kamp"
    (state / "logs").mkdir(parents=True, exist_ok=True)
    (state / ".token").write_text("tok")
    with open(state / "logs" / "daemon.log", "a") as fh:
        fh.write(f"kamp 0.0 (Python 3, {Path(code_dir) / 'kamp_daemon'})\\n")

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass
        def _answer(self):
            ok = mode == "owner" and self.headers.get("X-Kamp-Token") == "tok"
            body = json.dumps({"playing": False, "position": 0}).encode()
            self.send_response(200 if ok else 401)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        do_GET = do_POST = _answer

    HTTPServer(("127.0.0.1", port), H).serve_forever()
    """)


class FakeDaemon(IsolatedDaemon):
    """IsolatedDaemon with the real daemon swapped for the stand-in above."""

    def __init__(self, *args: Any, mode: str = "owner", guard: bool = True, **kw: Any):
        # The stand-in never runs mpv, and CI runners have none for find_mpv().
        kw.setdefault("mpv_bin", Path(sys.executable))
        super().__init__(*args, **kw)
        self.mode = mode
        self.guard = guard
        self.spawned = 0

    def _daemon_argv(self) -> list[str]:
        self.spawned += 1
        script = self.layout.root / "fake_daemon.py"
        script.write_text(_FAKE)
        return [self.python, str(script), str(self.port), self.mode, str(self.code_dir)]

    def _configure(self) -> None:
        pass  # the stand-in has no config

    def _child_env(self, env: dict[str, str]) -> dict[str, str]:
        if self.guard:
            return env
        # The refusal control: same process, guard not loaded.
        stripped = dict(env)
        stripped["PYTHONPATH"] = str(self.code_dir)
        assert str(SITE_DIR) not in stripped["PYTHONPATH"]
        return stripped


def test_stand_in_with_the_guard_is_accepted(tmp_path: Path) -> None:
    # Positive control for every refusal below: the same stand-in, guarded
    # and answering our token, passes all the start-up checks.
    with FakeDaemon(tmp_path / "run") as d:
        assert d.api.state()["playing"] is False
        assert (d.layout.markers / f"harness-loaded.{d.guard_pid}").exists()
        port = d.port
    assert not port_in_use(port)


def _marker(markers: Path, pid: int, ppid: int) -> None:
    markers.mkdir(parents=True, exist_ok=True)
    (markers / f"harness-loaded.{pid}").write_text(
        json.dumps({"pid": pid, "ppid": ppid, "guards": []}), encoding="utf-8"
    )


def test_marker_of_a_launcher_child_is_accepted(tmp_path: Path) -> None:
    # Windows: the spawned pid is a venv launcher stub; the real interpreter,
    # its child, ran sitecustomize.
    _marker(tmp_path, 200, 100)
    assert guarded_pid(tmp_path, 100) == 200


def test_nearest_descendant_marker_wins(tmp_path: Path) -> None:
    _marker(tmp_path, 300, 200)
    _marker(tmp_path, 200, 100)
    assert guarded_pid(tmp_path, 100) == 200
    _marker(tmp_path, 100, 1)
    assert guarded_pid(tmp_path, 100) == 100


def test_unrelated_marker_is_refused(tmp_path: Path) -> None:
    _marker(tmp_path, 200, 999)
    _marker(tmp_path, 300, 200)
    assert guarded_pid(tmp_path, 100) is None
    assert guarded_pid(tmp_path / "missing", 100) is None


def test_daemon_without_the_guard_is_refused(tmp_path: Path) -> None:
    d = FakeDaemon(tmp_path / "run", guard=False)
    with pytest.raises(GuardNotLoaded):
        d.start()
    assert d.port is not None and not port_in_use(d.port)  # torn down


class NoRequestsHookDaemon(FakeDaemon):
    def _child_env(self, env: dict[str, str]) -> dict[str, str]:
        return dict(env, KAMP_HARNESS_NO_REQUESTS_HOOK="1")


def test_daemon_without_the_requests_record_is_refused(tmp_path: Path) -> None:
    # KAMP-874: a daemon whose requests to real hosts would leave no record
    # (the test-only switch) is not one a harness may count against.
    d = NoRequestsHookDaemon(tmp_path / "run")
    with pytest.raises(GuardNotLoaded, match="requests_record"):
        d.start()
    assert d.port is not None and not port_in_use(d.port)


def test_foreign_daemon_answering_401_is_refused(tmp_path: Path) -> None:
    d = FakeDaemon(tmp_path / "run", mode="foreign")
    with pytest.raises(HarnessNotOwner):
        d.start()
    assert d.port is not None and not port_in_use(d.port)


def test_occupied_port_is_refused_before_any_spawn(tmp_path: Path) -> None:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    try:
        d = FakeDaemon(tmp_path / "run", port=sock.getsockname()[1])
        with pytest.raises(HarnessPortInUse):
            d.start()
        assert d.spawned == 0
    finally:
        sock.close()


def test_default_port_is_refused_without_opt_in(tmp_path: Path) -> None:
    d = FakeDaemon(tmp_path / "run", port=DEFAULT_PORT)
    with pytest.raises(HarnessIsolationError, match="allow_default_port"):
        d.start()
    assert d.spawned == 0


def test_wrong_tree_is_refused_before_any_spawn(tmp_path: Path) -> None:
    empty = tmp_path / "not-a-tree"
    empty.mkdir()
    d = FakeDaemon(tmp_path / "run", code_dir=empty)
    with pytest.raises(WrongTreeError):
        d.start()
    assert d.spawned == 0


def test_daemon_that_exits_early_reports_its_output(tmp_path: Path) -> None:
    class Crashing(FakeDaemon):
        def _daemon_argv(self) -> list[str]:
            self.spawned += 1
            return [self.python, "-c", "import sys; print('boom'); sys.exit(3)"]

    d = Crashing(tmp_path / "run")
    with pytest.raises(DaemonStartError, match="boom"):
        d.start()


def test_log_line_from_another_tree_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class OtherTree(FakeDaemon):
        def _daemon_argv(self) -> list[str]:
            argv = super()._daemon_argv()
            argv[-1] = str(tmp_path / "elsewhere")  # the log names another tree
            return argv

    d = OtherTree(tmp_path / "run")
    with pytest.raises(WrongTreeError, match="daemon.log"):
        d.start()


def test_production_seed_needs_opt_in(tmp_path: Path) -> None:
    d = FakeDaemon(tmp_path / "run", seed="production")
    with pytest.raises(HarnessIsolationError, match="allow_production_copy"):
        d.start()
    assert d.spawned == 0


def test_free_port_is_the_default(tmp_path: Path) -> None:
    d = FakeDaemon(tmp_path / "run")
    assert d.port is None
    with d:
        assert d.port not in (None, DEFAULT_PORT)


# ---------------------------------------------------------------- real daemon


@pytest.mark.harness
def test_real_daemon_scans_a_synthetic_library_and_tears_down(tmp_path: Path) -> None:
    lib = build_library(tmp_path / "media" / "library", {"AlbumA": 4, "AlbumB": 2})
    d = IsolatedDaemon(tmp_path / "run", seed=lib)
    with d:
        # The daemon also rescans on start-up, so this scan may find the
        # tracks already indexed; count what the library holds afterwards.
        d.api.post("/api/v1/library/scan")
        for album, count in lib.albums.items():
            tracks = d.api.get(f"/api/v1/tracks?album_artist=Harness&album={album}")
            assert [t["title"] for t in tracks] == [
                lib.title(album, i) for i in range(count)
            ]
        assert d.mpv_ipc()  # the guard recorded the main engine's endpoint
        pid, port = d.pid, d.port
        tree = d.tree
    assert tree is not None and not tree.group_alive()
    assert port is not None and not port_in_use(port)
    assert pid not in daemon_mod.running_harness_pids(d.layout)
