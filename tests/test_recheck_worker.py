"""KAMP-838 / KAMP-863: the Re-check spawn worker.

Real spawn round trips (a local-only plan and apply, and a plan from a
given lookup, neither of which may ask MusicBrainz), the inline entry
point's cleanup and transport restore, and fresh interpreters proving the
apply op never loads musicbrainzngs.
"""

from __future__ import annotations

import json
import logging
import queue
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest.mock import patch

import pytest

from kamp_core.recheck import RecheckUnit
from kamp_core.recheck_lookup_types import RecheckLookup
from kamp_core.tag_reader import read_track_tags
from kamp_core.tag_writer import write_track_fields
from kamp_daemon import recheck_worker, tagger
from kamp_daemon.mb_broker import BrokerEndpoint, BrokerTransport, Priority
from kamp_daemon.recheck_worker import _recheck_worker, run_recheck_in_subprocess
from kamp_daemon.tagger import ReleaseNotFoundError
from tests.mb_stubs import stub_resolve

MakeAudio = Callable[[Path], Path]
LOCAL = {"local_only": True}


@pytest.fixture(autouse=True)
def offline() -> Iterator[None]:
    def blocked(*_a: object, **_k: object) -> None:
        raise ReleaseNotFoundError("blocked in tests: MusicBrainz is offline")

    with patch("kamp_daemon.tagger._mb_call", blocked):
        yield


def _album(make_audio: MakeAudio, folder: Path) -> RecheckUnit:
    for i, date in ((1, "2001"), (2, "1987"), (3, "2001")):
        path = make_audio(folder / f"0{i} - s.mp3")
        write_track_fields(
            path, {"album": "X", "album_artist": "B", "date": date, "track_number": i}
        )
    files = tuple(sorted(p.name for p in folder.iterdir()))
    return RecheckUnit(root=str(folder), files=files, albums=(("B", "X"),))


def test_a_spawned_local_plan_then_apply_writes_the_preview(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(make_audio, tmp_path / "X")
    plan, lookup = run_recheck_in_subprocess("plan", unit, local_only=True)
    assert lookup is None
    assert plan["skip"] is None and plan["change_count"] > 0
    assert read_track_tags(tmp_path / "X" / "02 - s.mp3").date == "1987"
    out = run_recheck_in_subprocess("apply", unit, token=plan["token"])
    assert out["result"]["status"] == "applied"
    assert out["rereads"]["02 - s.mp3"].release_date == "2001"
    assert out["baselines"]["02 - s.mp3"].release_date == "1987"
    assert out["review"] is None
    assert read_track_tags(tmp_path / "X" / "02 - s.mp3").date == "2001"


def test_a_spawned_plan_with_a_given_lookup_asks_nothing(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    # The server's cooldown stand-in: the child plans with it, held, and a
    # spawn child can't be stubbed, so any lookup would reach the network.
    unit = _album(make_audio, tmp_path / "X")
    held = RecheckLookup.unavailable(30.0)
    plan, lookup = run_recheck_in_subprocess("plan", unit, lookup=held)
    assert lookup == held and plan["outcome"] == "hold"
    out = run_recheck_in_subprocess("apply", unit, token=plan["token"], lookup=held)
    assert "lookup_failed" in out["review"]["decision"]["reasons"]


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
    status, (plan, _) = _run_inline("plan", unit, "", [], None, LOCAL)
    assert status == "ok"
    status, out = _run_inline("apply", unit, plan["token"], [], None, {})
    assert status == "ok" and out["result"]["status"] == "applied"
    status, message = _run_inline("bogus", unit, "", [], None, {})
    assert status == "error" and "bogus" in message


def test_a_skip_is_returned_before_any_lookup(tmp_path: Path) -> None:
    unit = RecheckUnit(root=str(tmp_path), files=("a.mp3",), albums=(), skip="bandcamp")
    with stub_resolve() as resolve:
        status, (plan, lookup) = _run_inline("plan", unit, "", [], None, {})
    assert status == "ok" and plan["skip"] == "bandcamp" and lookup is None
    resolve.assert_not_called()


def test_the_plan_child_uses_the_broker_at_the_given_priority_and_restores(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(make_audio, tmp_path / "X")
    endpoint = BrokerEndpoint("/nowhere", "AF_UNIX", b"k")
    seen: list[Any] = []

    def spy(_self: Any, _tracks: Any, _keys: Any) -> list[Any]:
        seen.append(tagger.get_mb_transport())
        return []

    before = tagger.get_mb_transport()
    with (
        stub_resolve(side_effect=spy),
        patch("kamp_daemon.mb_identity.apply_user_agent") as agent,
    ):
        status, (plan, lookup) = _run_inline(
            "plan",
            unit,
            "",
            [],
            None,
            {"mb_endpoint": endpoint, "priority": "batch"},
        )
    assert status == "ok" and plan["outcome"] == "hold"
    assert isinstance(seen[0], BrokerTransport)
    assert seen[0].priority == Priority.BATCH and seen[0].endpoint == endpoint
    assert tagger.get_mb_transport() is before
    agent.assert_called_once()


def test_an_exception_in_the_child_is_an_error_result(tmp_path: Path) -> None:
    unit = RecheckUnit(root=str(tmp_path), files=("a.mp3",), albums=())
    with patch("kamp_core.recheck.plan_unit", side_effect=ValueError("boom")):
        status, message = _run_inline("plan", unit, "", [], None, LOCAL)
    assert status == "error" and "ValueError: boom" in message


def test_a_failed_child_raises(tmp_path: Path, make_audio: MakeAudio) -> None:
    unit = _album(make_audio, tmp_path / "X")
    with pytest.raises(RuntimeError, match="unknown Re-check operation"):
        run_recheck_in_subprocess("bogus", unit)


class _Proc:
    terminated = False

    def is_alive(self) -> bool:
        return not self.terminated

    def terminate(self) -> None:
        self.terminated = True

    def join(self) -> None:
        pass


def test_a_child_past_the_timeout_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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


def test_a_lookup_plan_waits_longer_than_a_local_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # KAMP-863 review F3: a ~17-request search at BATCH can take minutes.
    timeouts: list[float] = []

    def fake(target: Any, args: Any, *, timeout: float, **_k: Any) -> Any:
        timeouts.append(timeout)
        return ({}, None)

    monkeypatch.setattr(recheck_worker, "call_in_subprocess", fake)
    unit = RecheckUnit(root=str(tmp_path), files=(), albums=())
    run_recheck_in_subprocess("plan", unit)
    run_recheck_in_subprocess("plan", unit, local_only=True)
    run_recheck_in_subprocess("apply", unit)
    assert timeouts == [
        recheck_worker.PLAN_TIMEOUT_SECONDS,
        recheck_worker.TIMEOUT_SECONDS,
        recheck_worker.TIMEOUT_SECONDS,
    ]
    assert recheck_worker.PLAN_TIMEOUT_SECONDS > 217 * 2  # > two broker budgets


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
from kamp_core.recheck_lookup_types import RecheckLookup
from kamp_daemon.recheck_worker import _recheck_worker
unit = RecheckUnit(root=sys.argv[1], files=tuple(sys.argv[2:]), albums=(("B", "X"),))
held = RecheckLookup.unavailable(1.0)
q = [queue.Queue() for _ in range(3)]
_recheck_worker("plan", unit, "", [], held, {}, *q)
plan = q[2].get_nowait()[1][0]
_recheck_worker("apply", unit, plan["token"], [], held, {}, *q)
print(json.dumps({"mb": "musicbrainzngs" in sys.modules,
                  "status": q[2].get_nowait()[1]["result"]["status"]}))
"""


def test_the_apply_op_never_imports_musicbrainzngs(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    # A fresh interpreter, as a spawn child is: importing the worker and
    # running a plan from a given lookup and an apply leaves musicbrainzngs
    # unloaded. Only a plan that asks MusicBrainz loads it (recheck_lookup).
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
