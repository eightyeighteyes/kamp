"""KAMP-838: the Re-check spawn worker.

One real spawn round trip (plan, then apply with the plan's token), the
inline entry point's cleanup, and a fresh interpreter proving the worker's
import chain never loads musicbrainzngs.
"""

from __future__ import annotations

import json
import logging
import queue
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

import pytest

from kamp_core.recheck import RecheckUnit
from kamp_core.tag_reader import read_track_tags
from kamp_core.tag_writer import write_track_fields
from kamp_daemon import recheck_worker
from kamp_daemon.recheck_worker import _recheck_worker, run_recheck_in_subprocess

MakeAudio = Callable[[Path], Path]


def _album(make_audio: MakeAudio, folder: Path) -> RecheckUnit:
    for i, date in ((1, "2001"), (2, "1987"), (3, "2001")):
        path = make_audio(folder / f"0{i} - s.mp3")
        write_track_fields(
            path, {"album": "X", "album_artist": "B", "date": date, "track_number": i}
        )
    files = tuple(sorted(p.name for p in folder.iterdir()))
    return RecheckUnit(root=str(folder), files=files, albums=(("B", "X"),))


def test_a_spawned_plan_then_apply_writes_the_preview(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(make_audio, tmp_path / "X")
    plan = run_recheck_in_subprocess("plan", unit)
    assert plan["skip"] is None and plan["change_count"] > 0
    assert read_track_tags(tmp_path / "X" / "02 - s.mp3").date == "1987"
    result = run_recheck_in_subprocess("apply", unit, token=plan["token"])
    assert result["status"] == "applied"
    assert read_track_tags(tmp_path / "X" / "02 - s.mp3").date == "2001"


def _run_inline(*args: Any) -> tuple[str, Any]:
    stage_q: queue.Queue[Any] = queue.Queue()
    log_q: queue.Queue[Any] = queue.Queue()
    result_q: queue.Queue[Any] = queue.Queue()
    before = list(logging.getLogger().handlers)
    _recheck_worker(*args, stage_q, log_q, result_q)
    assert logging.getLogger().handlers == before  # QueueHandler removed
    out: tuple[str, Any] = result_q.get_nowait()
    return out


def test_the_inline_worker_reports_and_cleans_up(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(make_audio, tmp_path / "X")
    status, plan = _run_inline("plan", unit, "", [])
    assert status == "ok"
    status, result = _run_inline("apply", unit, plan["token"], [])
    assert status == "ok" and result["status"] == "applied"
    status, message = _run_inline("bogus", unit, "", [])
    assert status == "error" and "bogus" in message


def test_an_exception_in_the_child_is_an_error_result(tmp_path: Path) -> None:
    unit = RecheckUnit(root=str(tmp_path), files=("a.mp3",), albums=())
    from unittest.mock import patch

    with patch("kamp_core.recheck.plan_unit", side_effect=ValueError("boom")):
        status, message = _run_inline("plan", unit, "", [])
    assert status == "error" and "ValueError: boom" in message


def test_a_failed_child_raises(tmp_path: Path, make_audio: MakeAudio) -> None:
    unit = _album(make_audio, tmp_path / "X")
    with pytest.raises(RuntimeError, match="unknown Re-check operation"):
        run_recheck_in_subprocess("bogus", unit)


def test_a_child_past_the_timeout_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Proc:
        terminated = False

        def is_alive(self) -> bool:
            return not self.terminated

        def terminate(self) -> None:
            self.terminated = True

        def join(self) -> None:
            pass

    proc = _Proc()
    monkeypatch.setattr(
        recheck_worker,
        "_spawn_worker",
        lambda target, args: (proc, queue.Queue(), queue.Queue(), queue.Queue()),
    )
    unit = RecheckUnit(root=str(tmp_path), files=(), albums=())
    with pytest.raises(RuntimeError, match="timed out"):
        run_recheck_in_subprocess("plan", unit, timeout=0.0)
    assert proc.terminated


def test_a_child_that_returns_nothing_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Dead:
        def is_alive(self) -> bool:
            return False

        def join(self) -> None:
            pass

    monkeypatch.setattr(
        recheck_worker,
        "_spawn_worker",
        lambda target, args: (_Dead(), queue.Queue(), queue.Queue(), queue.Queue()),
    )
    unit = RecheckUnit(root=str(tmp_path), files=(), albums=())
    with pytest.raises(RuntimeError, match="without a result"):
        run_recheck_in_subprocess("plan", unit)


_CHILD = """
import json, queue, sys
from kamp_core.recheck import RecheckUnit
from kamp_daemon.recheck_worker import _recheck_worker
unit = RecheckUnit(root=sys.argv[1], files=tuple(sys.argv[2:]), albums=(("B", "X"),))
q = [queue.Queue() for _ in range(3)]
_recheck_worker("plan", unit, "", [], *q)
plan = q[2].get_nowait()[1]
_recheck_worker("apply", unit, plan["token"], [], *q)
print(json.dumps({"mb": "musicbrainzngs" in sys.modules,
                  "status": q[2].get_nowait()[1]["status"]}))
"""


def test_the_worker_never_imports_musicbrainzngs(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    # A fresh interpreter, as a spawn child is: importing the worker and
    # running a plan and an apply leaves musicbrainzngs unloaded. (The CLI
    # entry point, kamp_daemon.__main__, imports it at module level; that is
    # the parent, not this child.)
    unit = _album(make_audio, tmp_path / "X")
    out = subprocess.run(
        [sys.executable, "-c", _CHILD, unit.root, *unit.files],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert json.loads(out.stdout.strip().splitlines()[-1]) == {
        "mb": False,
        "status": "applied",
    }
