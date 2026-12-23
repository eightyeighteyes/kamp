"""KAMP-817: the Python side of the Electron/CDP harness.

``ElectronRun`` must refuse before building or spawning anything when 47483
already has a listener (the user's own Kamp), hand the Node driver a
handoff it accepts, read its results without ever turning a refusal or a
crash into a FAIL, and kill an Electron the driver left behind. Nothing here
launches Electron or connects to 47483 beyond a patched check.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any, cast

import pytest

from scripts.harness import electron as el
from scripts.harness.controls import ControlMismatch, Outcome, Result, check_controls
from scripts.harness.electron import (
    DriverResult,
    ElectronRun,
    HarnessRefused,
    kill_electron_survivors,
    linked_node_modules,
    read_results,
    real_user_data_dir,
)
from scripts.harness.isolation import REPO_ROOT, ScratchLayout
from scripts.harness.process import ProcessTree, pid_alive

# ---------------------------------------------------------------- real userData


@pytest.mark.parametrize(
    "platform, env, expected",
    [
        ("darwin", {"HOME": "/Users/u"}, "/Users/u/Library/Application Support/Kamp"),
        ("win32", {"APPDATA": r"C:\Users\u\AppData\Roaming"}, None),
        ("linux", {"HOME": "/home/u"}, "/home/u/.config/Kamp"),
        ("linux", {"HOME": "/home/u", "XDG_CONFIG_HOME": "/x"}, "/x/Kamp"),
    ],
)
def test_real_user_data_dir_follows_electron(
    platform: str, env: dict[str, str], expected: str | None
) -> None:
    got = real_user_data_dir(env, platform)
    if platform == "win32":
        assert got == Path(r"C:\Users\u\AppData\Roaming") / "Kamp"
    else:
        assert got == Path(str(expected))


def test_real_user_data_dir_is_fixed_from_the_real_environment() -> None:
    assert el.REAL_USER_DATA_DIR == real_user_data_dir(dict(os.environ))


# ---------------------------------------------------------------- stand-ins


class StubDaemon:
    """Stands in for IsolatedDaemon: writes a token and a guard marker for
    this (alive) pid, so the handoff is real, and starts nothing."""

    instances: list["StubDaemon"] = []

    def __init__(self, layout: ScratchLayout, **kwargs: Any) -> None:
        self.layout = layout
        self.kwargs = kwargs
        self.stopped = False
        StubDaemon.instances.append(self)

    def start(self) -> "StubDaemon":
        self.layout.create()
        (self.layout.state / ".token").write_text("scratch-token\n", encoding="utf-8")
        marker = self.layout.markers / f"harness-loaded.{os.getpid()}"
        marker.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "ppid": os.getppid(),
                    "guards": [
                        "state_dir",
                        "keychain",
                        "keyring",
                        "network",
                        "playback",
                    ],
                }
            ),
            encoding="utf-8",
        )
        return self

    @property
    def guard_pid(self) -> int:
        return os.getpid()

    def stop(self) -> None:
        self.stopped = True


@pytest.fixture
def no_build(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    built: list[Path] = []
    monkeypatch.setattr(el, "build_renderer", lambda ui, **_: built.append(ui))
    return built


def _run(tmp_path: Path, port_busy: bool = False) -> ElectronRun:
    StubDaemon.instances.clear()
    return ElectronRun(
        tmp_path / "scratch",
        ui_dir=tmp_path / "kamp_ui",
        node="node",
        # A stand-in profile: unit tests never stat the user's real one.
        real_profile=tmp_path / "real" / "Kamp",
        daemon_factory=StubDaemon,
        port_check=lambda port: port_busy,
    )


# ---------------------------------------------------------------- refusal


def test_occupied_47483_is_refused_before_any_build_or_spawn(
    tmp_path: Path, no_build: list[Path]
) -> None:
    run = _run(tmp_path, port_busy=True)
    with pytest.raises(HarnessRefused, match="47483"):
        run.start()
    assert no_build == []
    assert StubDaemon.instances == []
    assert not run.handoff_path.exists()


def test_cli_refuses_next_to_a_live_kamp_with_exit_3(
    tmp_path: Path,
    no_build: list[Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from scripts.harness.__main__ import main

    monkeypatch.setattr(el, "port_in_use", lambda port: port == 47483)
    code = main(["electron", "--scratch", str(tmp_path), "--", "node", "driver.mjs"])
    assert code == 3
    out = capsys.readouterr().out
    assert "REFUSED" in out and "47483" in out
    assert not (tmp_path / "handoff.json").exists()
    assert no_build == []


def test_free_47483_proceeds_to_build_and_daemon(
    tmp_path: Path, no_build: list[Path]
) -> None:
    # Control for the refusal: the same run with the port free gets going.
    run = _run(tmp_path).start()
    try:
        assert no_build == [tmp_path / "kamp_ui"]
        (daemon,) = StubDaemon.instances
        assert daemon.kwargs["port"] == 47483
        assert daemon.kwargs["allow_default_port"] is True
        assert run.handoff_path.exists()
    finally:
        run.stop()
    assert daemon.stopped


# ---------------------------------------------------------------- handoff


def test_handoff_paths_are_all_under_scratch(
    tmp_path: Path, no_build: list[Path]
) -> None:
    run = _run(tmp_path).start()
    try:
        h = json.loads(run.handoff_path.read_text(encoding="utf-8"))
        assert h["version"] == 1 and h["port"] == 47483
        assert h["daemon_pid"] == os.getpid()
        assert h["marker"].endswith(f"harness-loaded.{os.getpid()}")
        root = Path(h["scratch"])
        for key in (
            "state_dir",
            "token_file",
            "marker",
            "user_data_dir",
            "results_file",
            "electron_pid_file",
            "logs",
        ):
            assert Path(h[key]).is_absolute()
            assert Path(h[key]).is_relative_to(root), key
        assert Path(h["real_user_data_dir"]) == tmp_path / "real" / "Kamp"
    finally:
        run.stop()


def test_a_scratch_profile_overlapping_the_real_one_is_refused(
    tmp_path: Path, no_build: list[Path]
) -> None:
    run = ElectronRun(
        tmp_path / "scratch",
        real_profile=tmp_path / "scratch" / "electron-user-data",
        daemon_factory=StubDaemon,
        port_check=lambda port: False,
    )
    with pytest.raises(HarnessRefused, match="Electron profile"):
        run.start()
    assert no_build == []


def test_teardown_sees_a_write_to_the_real_profile(
    tmp_path: Path, no_build: list[Path]
) -> None:
    real = tmp_path / "real" / "Kamp"
    (real / "Local Storage" / "leveldb").mkdir(parents=True)
    log = real / "Local Storage" / "leveldb" / "000003.log"
    log.write_bytes(b"x")
    run = _run(tmp_path).start()
    # A LevelDB append: the directory's mtime does not move, the file's does.
    with log.open("ab") as f:
        f.write(b"more")
    run.stop()
    verdict = dict((name, ok) for name, ok, _ in run.teardown)
    assert verdict["real Electron profile unchanged"] is False


def test_teardown_passes_an_untouched_real_profile(
    tmp_path: Path, no_build: list[Path]
) -> None:
    (tmp_path / "real" / "Kamp" / "Local Storage").mkdir(parents=True)
    run = _run(tmp_path).start()
    run.stop()
    verdict = dict((name, ok) for name, ok, _ in run.teardown)
    assert verdict["real Electron profile unchanged"] is True


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_node_accepts_the_handoff_python_writes(
    tmp_path: Path, no_build: list[Path]
) -> None:
    """The contract between the two halves, checked end to end."""
    run = _run(tmp_path).start()
    try:
        url = (Path(el.__file__).parent / "electron.mjs").as_uri()
        probe = (
            f"import({json.dumps(url)}).then((m) => {{"
            " const h = m.readHandoff(); console.log(h.daemon_pid) })"
        )
        result = subprocess.run(
            ["node", "-e", probe],
            env=run.driver_env(),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(os.getpid())
    finally:
        run.stop()


def test_driver_env_carries_the_handoff_and_no_electron_vars(
    tmp_path: Path, no_build: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ELECTRON_RUN_AS_NODE", "1")
    monkeypatch.setenv("VSCODE_PID", "1")
    run = _run(tmp_path).start()
    try:
        env = run.driver_env()
        assert env["KAMP_HARNESS_HANDOFF"] == str(run.handoff_path)
        assert not [k for k in env if k.startswith(("ELECTRON_", "VSCODE_"))]
        assert env["HOME"] == str(run.layout.home)
    finally:
        run.stop()


# ---------------------------------------------------------------- driving

#: A stand-in driver: writes the given checks to the results file named in
#: the handoff, then exits with the given code.
_FAKE_DRIVER = textwrap.dedent("""
    import json, os, sys
    h = json.load(open(os.environ["KAMP_HARNESS_HANDOFF"], encoding="utf-8"))
    code, checks = int(sys.argv[1]), json.loads(sys.argv[2])
    with open(h["results_file"], "a", encoding="utf-8") as f:
        for name, result in checks:
            f.write(json.dumps({"name": name, "result": result, "detail": ""}) + "\\n")
    sys.exit(code)
    """)


def _drive(run: ElectronRun, code: int, checks: list[list[str]]) -> DriverResult:
    return run.drive(
        [sys.executable, "-c", _FAKE_DRIVER, str(code), json.dumps(checks)],
        timeout=60,
    )


def test_driver_results_become_outcomes(tmp_path: Path, no_build: list[Path]) -> None:
    run = _run(tmp_path).start()
    try:
        result = _drive(run, 1, [["a", "PASS"], ["b", "FAIL"]])
    finally:
        run.stop()
    assert result.exit_code == 1
    assert result.outcomes == [Outcome("a", "PASS", ""), Outcome("b", "FAIL", "")]
    assert result.log_path.exists()


def test_refusal_exit_raises_and_is_never_a_fail(
    tmp_path: Path, no_build: list[Path]
) -> None:
    run = _run(tmp_path).start()
    try:
        with pytest.raises(HarnessRefused):
            _drive(run, 3, [["a", "FAIL"]])
    finally:
        run.stop()


def test_missing_results_give_no_outcomes(tmp_path: Path) -> None:
    assert read_results(tmp_path / "results.jsonl") == []


# ---------------------------------------------------------------- completeness

NAMES = ["a", "b", "c"]


def _result(code: int | None, **results: str) -> DriverResult:
    outcomes = [Outcome(n, cast(Result, r), "") for n, r in results.items()]
    return DriverResult(code, outcomes, Path("driver.out"))


def test_a_full_run_is_complete() -> None:
    assert len(_result(0, a="PASS", b="PASS", c="PASS").complete(NAMES)) == 3
    assert len(_result(1, a="FAIL", b="PASS", c="PASS").complete(NAMES)) == 3


def test_a_run_that_stopped_early_is_a_mismatch() -> None:
    # The crash after 1 of 3 checks must not pass as "failed only a".
    with pytest.raises(ControlMismatch, match="exited 2"):
        _result(2, a="FAIL").complete(NAMES)
    with pytest.raises(ControlMismatch, match="b"):
        _result(1, a="FAIL").complete(NAMES)
    with pytest.raises(ControlMismatch, match="killed"):
        _result(None, a="PASS", b="PASS", c="PASS").complete(NAMES)


def test_an_exit_code_that_disagrees_with_the_checks_is_a_mismatch() -> None:
    with pytest.raises(ControlMismatch):
        _result(0, a="FAIL", b="PASS", c="PASS").complete(NAMES)
    with pytest.raises(ControlMismatch):
        _result(1, a="PASS", b="PASS", c="PASS").complete(NAMES)


def test_check_controls_rejects_a_truncated_tree_given_the_names() -> None:
    full = [Outcome(n, "PASS", "") for n in NAMES]
    truncated_mutant = [Outcome("a", "FAIL", "")]
    expected = {"branch": set(), "mutant": {"a"}}
    with pytest.raises(ControlMismatch, match="mutant"):
        check_controls(
            {"branch": full, "mutant": truncated_mutant},
            expected,
            expected_names=NAMES,
        )
    # Control: the complete mutant is accepted.
    complete = [Outcome("a", "FAIL", "")] + full[1:]
    check_controls({"branch": full, "mutant": complete}, expected, expected_names=NAMES)


# ---------------------------------------------------------------- survivors

#: Plays electron-vite: a child in its own session (as Node's
#: `detached: true` gives it) with a sleeping grandchild in its group. It
#: records the pid and pgid in electron.pid like launchKamp, and the
#: grandchild's pid in a side file for the test.
_DETACHED = textwrap.dedent("""
    import json, os, subprocess, sys, time
    pid_file, side = sys.argv[1], sys.argv[2]
    g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    pgid = getattr(os, "getpgrp")()
    json.dump({"launcher_pid": os.getpid(), "pgid": pgid, "cdp_port": 9,
               "electron_pids": []}, open(pid_file, "w"))
    open(side, "w").write(str(g.pid))
    time.sleep(120)
    """)

#: Plays the Node driver: starts the detached child, then sleeps.
_DRIVER = textwrap.dedent("""
    import subprocess, sys, time
    subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2], sys.argv[3]],
                     start_new_session=True)
    time.sleep(120)
    """)


def _wait_file(path: Path, timeout: float = 30) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            time.sleep(0.1)  # let the writer finish
            return path.read_text()
        time.sleep(0.05)
    raise AssertionError(f"{path} never written")


def _gone(pid: int, timeout: float = 10) -> bool:
    deadline = time.monotonic() + timeout
    while pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not pid_alive(pid)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_survivor_electron_in_its_own_group_is_killed(tmp_path: Path) -> None:
    pid_file, side = tmp_path / "electron.pid", tmp_path / "grandchild"
    driver = ProcessTree(
        [sys.executable, "-c", _DRIVER, _DETACHED, str(pid_file), str(side)],
        cwd=tmp_path,
    ).start()
    record = json.loads(_wait_file(pid_file))
    grandchild = int(_wait_file(side))

    # The Node driver dies hard (its signal handlers never run).
    driver.stop(hard=True)
    # Positive control: killing the driver's group does NOT reap the
    # detached "Electron" or its child, so the cleanup below is needed.
    time.sleep(0.5)
    assert pid_alive(record["launcher_pid"])
    assert pid_alive(grandchild)

    killed = kill_electron_survivors(pid_file)

    assert record["launcher_pid"] in killed
    assert _gone(record["launcher_pid"])
    assert _gone(grandchild)


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="Windows taskkill path; on POSIX the launcher would be this test's"
    " own child and stay a zombie (alive to kill(0)) until waited",
)
def test_survivor_tree_from_the_launcher_pid_is_killed(tmp_path: Path) -> None:
    """Windows: the recorded launcher's tree is taken down by taskkill /T."""
    pid_file, side = tmp_path / "electron.pid", tmp_path / "grandchild"
    script = textwrap.dedent("""
        import json, os, subprocess, sys, time
        g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        # os.getpid(), not the Popen pid: a Windows venv python.exe is a
        # launcher stub, and this is the interpreter doing the work.
        pgid = getattr(os, "getpgrp", lambda: None)()
        json.dump({"launcher_pid": os.getpid(), "pgid": pgid, "cdp_port": 9,
                   "electron_pids": []}, open(sys.argv[1], "w"))
        open(sys.argv[2], "w").write(str(g.pid))
        time.sleep(120)
        """)
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(pid_file), str(side)],
        start_new_session=sys.platform != "win32",
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    try:
        record = json.loads(_wait_file(pid_file))
        grandchild = int(_wait_file(side))
        assert pid_alive(record["launcher_pid"]) and pid_alive(grandchild)
        kill_electron_survivors(pid_file)
        assert _gone(record["launcher_pid"])
        assert _gone(grandchild)
    finally:
        proc.kill()
        proc.wait(timeout=30)


def test_a_closed_pid_file_kills_nothing(tmp_path: Path) -> None:
    # Node closed cleanly: those pids may have been reused since.
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        pid_file = tmp_path / "electron.pid"
        pid_file.write_text(
            json.dumps(
                {
                    "launcher_pid": sleeper.pid,
                    "pgid": None,
                    "cdp_port": 9,
                    "electron_pids": [],
                    "closed": True,
                }
            )
        )
        assert kill_electron_survivors(pid_file) == []
        assert sleeper.poll() is None
    finally:
        sleeper.kill()
        sleeper.wait(timeout=30)


def test_no_pid_file_kills_nothing(tmp_path: Path) -> None:
    assert kill_electron_survivors(tmp_path / "electron.pid") == []


# ---------------------------------------------------------------- node_modules link


def test_linked_node_modules_is_unlinked_without_touching_the_target(
    tmp_path: Path,
) -> None:
    source = tmp_path / "main" / "kamp_ui" / "node_modules"
    (source / "electron-vite").mkdir(parents=True)
    sentinel = source / "electron-vite" / "package.json"
    sentinel.write_text("{}")
    wt_ui = tmp_path / "wt" / "kamp_ui"
    wt_ui.mkdir(parents=True)

    with linked_node_modules(wt_ui, source) as link:
        assert (link / "electron-vite" / "package.json").read_text() == "{}"

    assert not os.path.lexists(link)
    # What `git worktree remove --force` does next must not reach the target.
    shutil.rmtree(tmp_path / "wt")
    assert sentinel.exists()


def test_linked_node_modules_refuses_an_existing_node_modules(tmp_path: Path) -> None:
    wt_ui = tmp_path / "kamp_ui"
    (wt_ui / "node_modules").mkdir(parents=True)
    with pytest.raises(RuntimeError, match="already"):
        with linked_node_modules(wt_ui, tmp_path / "src"):
            pass
    assert (wt_ui / "node_modules").is_dir()  # left alone


# ---------------------------------------------------------------- npm wiring


def test_npm_test_names_the_harness_test_file() -> None:
    """A glob that matched nothing would pass with 0 tests; a literal path
    fails the run if the file moves (`node --test` cannot find it)."""
    pkg = json.loads((REPO_ROOT / "kamp_ui" / "package.json").read_text())
    assert "../scripts/harness/electron.test.mjs" in pkg["scripts"]["test"]
    assert (REPO_ROOT / "scripts" / "harness" / "electron.test.mjs").is_file()
