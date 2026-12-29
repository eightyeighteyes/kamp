"""KAMP-815: the guard every harness child loads through sitecustomize.

Each test runs a real child interpreter under ``harness_env``, because an
in-process check proves nothing about what the daemon or its spawn children
see. Every guard has a positive control that shows the same probe behaving
differently without the harness, so a probe that can't fail fails a test.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from scripts.harness.isolation import REPO_ROOT, ScratchLayout, harness_env


def _run(
    code: str, env: dict[str, str], cwd: Path = REPO_ROOT, timeout: float = 60
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _plain_env() -> dict[str, str]:
    """The control environment: same tree, no harness guard."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("KAMP_HARNESS") and k != "PYTHON_KEYRING_BACKEND"
    }
    env["PYTHONPATH"] = str(REPO_ROOT)
    return env


@pytest.fixture
def layout(tmp_path: Path) -> ScratchLayout:
    return ScratchLayout(tmp_path / "run").create()


@pytest.fixture
def env(layout: ScratchLayout) -> dict[str, str]:
    return harness_env(layout, code_dir=REPO_ROOT)


_KEYCHAIN_PROBE = """
    import keyring
    import kamp_core.library as lib
    print(lib._mac_kc is None, lib._win_cred is None,
          type(keyring.get_keyring()).__name__)
"""

# ---------------------------------------------------------------- keychain


def test_keychain_modules_are_unreachable_under_the_harness(
    env: dict[str, str],
) -> None:
    result = _run(_KEYCHAIN_PROBE, env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["True", "True", "MemoryKeyring"]


def test_direct_keychain_import_raises_under_the_harness(env: dict[str, str]) -> None:
    result = _run(
        """
        for name in ("kamp_core.macos_keychain", "kamp_core.win_credential"):
            try:
                __import__(name)
            except ImportError:
                print("blocked")
            else:
                print("imported")
        """,
        env,
    )
    assert result.stdout.split() == ["blocked", "blocked"], result.stderr


@pytest.mark.skipif(
    sys.platform != "darwin", reason="macos_keychain only loads on macOS"
)
def test_darwin_control_keychain_loads_without_the_harness() -> None:
    # Importing the module touches no keychain item; it only binds ctypes.
    result = _run(_KEYCHAIN_PROBE, _plain_env())
    assert result.returncode == 0, result.stderr
    assert result.stdout.split()[0] == "False"


@pytest.mark.skipif(
    sys.platform != "win32", reason="win_credential only loads on Windows"
)
def test_win32_control_credential_module_loads_without_the_harness() -> None:
    result = _run(_KEYCHAIN_PROBE, _plain_env())
    assert result.returncode == 0, result.stderr
    assert result.stdout.split()[1] == "False"


# ---------------------------------------------------------------- network

# 203.0.113.0/24 is TEST-NET-3: documentation-only, never routed.
_NETWORK_PROBE = """
    import socket
    s = socket.socket()
    s.settimeout(0.5)
    try:
        s.connect(("203.0.113.1", 80))
    except Exception as e:
        print(type(e).__name__, isinstance(e, OSError))
    else:
        print("connected", True)
    finally:
        s.close()
"""


def test_non_loopback_connect_is_blocked(env: dict[str, str]) -> None:
    result = _run(_NETWORK_PROBE, env)
    assert result.stdout.split() == ["HarnessNetworkBlocked", "True"], result.stderr


def test_network_control_without_the_harness_is_not_blocked() -> None:
    result = _run(_NETWORK_PROBE, _plain_env())
    assert result.returncode == 0, result.stderr
    assert result.stdout.split()[0] != "HarnessNetworkBlocked"


def test_dns_for_non_loopback_names_is_blocked(env: dict[str, str]) -> None:
    result = _run(
        """
        import socket
        try:
            socket.getaddrinfo("example.com", 443)
        except Exception as e:
            print(type(e).__name__)
        print(len(socket.getaddrinfo("localhost", 80)) > 0)
        """,
        env,
    )
    assert result.stdout.split() == ["HarnessNetworkBlocked", "True"], result.stderr


def test_loopback_still_works_under_the_harness(env: dict[str, str]) -> None:
    result = _run(
        """
        import socket
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        c = socket.create_connection(srv.getsockname(), timeout=2)
        conn, _ = srv.accept()
        c.sendall(b"ok")
        print(conn.recv(2).decode())
        """,
        env,
    )
    assert result.stdout.strip() == "ok", result.stderr


# ---------------------------------------------------------------- state dir


def test_state_dir_equal_to_production_exits_70(
    env: dict[str, str], layout: ScratchLayout
) -> None:
    # Tell the child its own scratch state *is* production: it must refuse
    # before any code runs, without our touching the real dir.
    bad = dict(env, KAMP_HARNESS_REAL_STATE_DIR=str(layout.state))
    result = _run("print('ran')", bad)
    assert result.returncode == 70
    assert "KAMP_HARNESS_FATAL" in result.stderr
    assert "ran" not in result.stdout


def test_state_dir_outside_scratch_exits_70(
    env: dict[str, str], tmp_path: Path
) -> None:
    other = tmp_path / "elsewhere"
    other.mkdir()
    result = _run("print('ran')", dict(env, KAMP_HARNESS_SCRATCH=str(other)))
    assert result.returncode == 70
    assert "outside the harness scratch root" in result.stderr


def test_missing_guard_settings_fail_closed(env: dict[str, str]) -> None:
    bad = {k: v for k, v in env.items() if k != "KAMP_HARNESS_REAL_STATE_DIR"}
    result = _run("print('ran')", bad)
    assert result.returncode == 70
    assert "KAMP_HARNESS_FATAL" in result.stderr


def test_state_dir_control_scratch_env_runs(env: dict[str, str]) -> None:
    result = _run("print('ran')", env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ran"


# ---------------------------------------------------------------- markers


def test_marker_records_that_the_guard_loaded(
    env: dict[str, str], layout: ScratchLayout
) -> None:
    result = _run("import os; print(os.getpid())", env)
    pid = int(result.stdout.strip())
    marker = json.loads((layout.markers / f"harness-loaded.{pid}").read_text())
    assert marker["pid"] == pid
    assert set(marker["guards"]) >= {"state_dir", "keychain", "keyring", "network"}


def test_marker_control_absent_without_the_harness(layout: ScratchLayout) -> None:
    plain = dict(_plain_env(), KAMP_HARNESS_MARKER_DIR=str(layout.markers))
    result = _run("import os; print(os.getpid())", plain)
    pid = int(result.stdout.strip())
    assert not (layout.markers / f"harness-loaded.{pid}").exists()


# ---------------------------------------------------------------- spawn children


def test_spawn_grandchild_is_guarded_too(
    env: dict[str, str], layout: ScratchLayout, tmp_path: Path
) -> None:
    # The daemon's syncer, pipeline and extension workers are spawn children.
    # They re-import kamp_core.library from scratch, so only a guard loaded
    # through PYTHONPATH can reach them.
    script = tmp_path / "spawner.py"
    script.write_text(textwrap.dedent("""
            import multiprocessing as mp
            import os

            def probe(q):
                import kamp_core.library as lib
                q.put((os.getpid(), lib._mac_kc is None, lib._win_cred is None))

            if __name__ == "__main__":
                ctx = mp.get_context("spawn")
                q = ctx.Queue()
                p = ctx.Process(target=probe, args=(q,))
                p.start()
                pid, mac_none, win_none = q.get(timeout=60)
                p.join(60)
                print(pid, mac_none, win_none)
            """))
    result = subprocess.run(
        [sys.executable, str(script)],
        env=env,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    pid, mac_none, win_none = result.stdout.split()
    assert (mac_none, win_none) == ("True", "True")
    assert (layout.markers / f"harness-loaded.{pid}").exists()


# ---------------------------------------------------------------- playback hook


def _stub_tree(root: Path, with_spawn: bool = True) -> Path:
    """A fake kamp_core whose engine records the argv it would give mpv."""
    pkg = root / "kamp_core"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    lines = [
        "class _Ipc:",
        "    server_arg = '/tmp/fake-mpv.sock'",
        "",
        "class MpvPlaybackEngine:",
        "    def __init__(self):",
        "        self._ipc = _Ipc()",
        "        self._metering = True",
    ]
    if with_spawn:
        lines += [
            "",
            "    def _spawn_mpv(self, metering_args, creationflags):",
            "        return list(metering_args)",
        ]
    (pkg / "playback.py").write_text("\n".join(lines) + "\n")
    return root


_SPAWN_PROBE = """
    from kamp_core.playback import MpvPlaybackEngine
    print(MpvPlaybackEngine()._spawn_mpv(["--x"], 0))
"""


def test_playback_hook_adds_ao_null_and_records_ipc(
    layout: ScratchLayout, tmp_path: Path
) -> None:
    tree = _stub_tree(tmp_path / "tree")
    result = _run(_SPAWN_PROBE, harness_env(layout, code_dir=tree), cwd=tree)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "['--x', '--ao=null']"
    line = json.loads(layout.mpv_ipc_file.read_text().splitlines()[0])
    assert line["server_arg"] == "/tmp/fake-mpv.sock"
    assert line["metering"] is True


def test_playback_hook_control_ao_null_off(
    layout: ScratchLayout, tmp_path: Path
) -> None:
    tree = _stub_tree(tmp_path / "tree")
    env = harness_env(layout, code_dir=tree, ao_null=False)
    result = _run(_SPAWN_PROBE, env, cwd=tree)
    assert result.stdout.strip() == "['--x']", result.stderr
    assert layout.mpv_ipc_file.exists()  # IPC is still recorded


def test_playback_hook_reports_unavailable_on_an_older_tree(
    layout: ScratchLayout, tmp_path: Path
) -> None:
    tree = _stub_tree(tmp_path / "tree", with_spawn=False)
    env = harness_env(layout, code_dir=tree)
    result = _run("import kamp_core.playback", env, cwd=tree)
    assert result.returncode == 0, result.stderr
    line = json.loads(layout.mpv_ipc_file.read_text().splitlines()[0])
    assert line["server_arg"] == "unavailable"


# ------------------------------------------------- MusicBrainz host (KAMP-861)

_MB_PROBE = """
    import multiprocessing as mp
    import os
    import socket

    def connect(port):
        s = socket.create_connection(("127.0.0.1", port), timeout=2)
        s.close()

    def probe(q, port):
        import musicbrainzngs
        connect(port)
        q.put((os.getpid(), musicbrainzngs.musicbrainz.hostname,
               musicbrainzngs.musicbrainz.https))

    if __name__ == "__main__":
        port = int(os.environ["PROBE_PORT"])  # a listener the test holds
        import musicbrainzngs
        connect(port)
        ctx = mp.get_context("spawn")
        q = ctx.Queue()
        p = ctx.Process(target=probe, args=(q, port), name="mb-broker")
        p.start()
        pid, host, https = q.get(timeout=60)
        p.join(60)
        print(os.getpid(), musicbrainzngs.musicbrainz.hostname, pid, host, https)
"""


def _mb_probe(
    env: dict[str, str], layout: ScratchLayout, tmp_path: Path, *, point: bool
) -> tuple[list[str], dict[int, list[dict[str, object]]]]:
    """Run the probe with a listener on a free loopback port; *point* sets
    KAMP_HARNESS_MB_HOST at it (the control leaves it unset)."""
    import socket

    script = tmp_path / "mb_probe.py"
    script.write_text(textwrap.dedent(_MB_PROBE))
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        port = srv.getsockname()[1]
        env = dict(env, PROBE_PORT=str(port))
        if point:
            env["KAMP_HARNESS_MB_HOST"] = f"127.0.0.1:{port}"
        result = subprocess.run(
            [sys.executable, str(script)],
            env=env,
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )
    assert result.returncode == 0, result.stderr
    connects = {
        int(p.name.rsplit(".", 1)[1]): [
            json.loads(line) for line in p.read_text().splitlines()
        ]
        for p in layout.markers.glob("mb-connects.*")
    }
    return result.stdout.split(), connects


def test_musicbrainz_points_at_the_cache_and_connects_are_recorded(
    env: dict[str, str], layout: ScratchLayout, tmp_path: Path
) -> None:
    # The daemon, its pipeline workers and the broker each import
    # musicbrainzngs themselves; only the guard reaches all of them (here a
    # spawn grandchild named like the broker).
    out, connects = _mb_probe(env, layout, tmp_path, point=True)
    parent, host, child, child_host, https = out
    assert host == child_host and host.startswith("127.0.0.1:")
    assert https == "False"
    assert set(connects) == {int(parent), int(child)}
    assert [c["name"] for c in connects[int(parent)]] == ["MainProcess"]
    assert [c["name"] for c in connects[int(child)]] == ["mb-broker"]


def test_musicbrainz_control_without_the_host_keeps_its_default(
    env: dict[str, str], layout: ScratchLayout, tmp_path: Path
) -> None:
    out, connects = _mb_probe(env, layout, tmp_path, point=False)
    assert out[1] == "musicbrainz.org"
    assert connects == {}
