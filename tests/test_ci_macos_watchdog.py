"""The macOS runner watchdog and its one automatic re-run (KAMP-870).

`sandbox-macos` is a required check and is sometimes never granted a macOS
runner: the job sits `queued` until something cancels it at about 15 minutes,
and the PR stays red until a person re-runs it. GitHub has no per-job queue
timeout and no way to re-run one job from inside its own run, so the fix is
two hops: a Linux `macos-watchdog` job cancels the run when the macOS job is
still queued at the deadline, and a `workflow_run` workflow re-runs the failed
jobs of that run once.

These tests drive the real script: the pure decisions with a fake clock, and
the CLI as a subprocess against a fake ``gh`` that records its argv. PyYAML is
not a dependency, so the workflow shape is read as text, as
``test_ci_concurrency.py`` does.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

import pytest

from scripts.ci import macos_watchdog as wd

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "ci" / "macos_watchdog.py"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
CI = WORKFLOWS / "ci.yml"
RERUN = WORKFLOWS / "ci-rerun-macos.yml"
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "ci" / "jobs_runner_not_acquired.json"

REPO = "eightyeighteyes/kamp"
SHA = "de7987f7cc268385c7db52f071583642e0006c4d"
T0 = 1_800_000_000.0  # an arbitrary epoch second for the fake clock


def _iso(epoch: float) -> str:
    import datetime as _dt

    return _dt.datetime.fromtimestamp(epoch, tz=_dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def macos_job(
    status: str = "queued",
    conclusion: Optional[str] = None,
    created: float = T0,
    runner_id: Optional[int] = None,
    steps: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    # The API reports started_at == created_at for a job that never ran (run
    # 52674300854), so every queued job here carries that quirk.
    return {
        "name": "sandbox-macos",
        "status": status,
        "conclusion": conclusion,
        "created_at": _iso(created),
        "started_at": _iso(created),
        "runner_id": runner_id,
        "steps": steps or [],
    }


def watchdog_job(
    watch: str = "success", cancel: Optional[str] = "cancelled"
) -> dict[str, Any]:
    steps = [{"name": "Set up job", "status": "completed", "conclusion": "success"}]
    steps.append(
        {"name": wd.WATCH_STEP, "status": "completed", "conclusion": watch},
    )
    if cancel is not None:
        steps.append(
            {"name": wd.CANCEL_STEP, "status": "completed", "conclusion": cancel}
        )
    return {
        "name": "macos-watchdog",
        "status": "completed",
        "conclusion": "cancelled",
        "runner_id": 7,
        "steps": steps,
    }


def payload(*jobs: dict[str, Any]) -> dict[str, Any]:
    changes = {"name": "changes", "status": "completed", "conclusion": "success"}
    return {"total_count": len(jobs) + 1, "jobs": [changes, *jobs]}


class FakeClock:
    """A clock that only moves when the code under test sleeps."""

    def __init__(self, now: float = T0) -> None:
        self.now = now
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def sequence(*items: Any) -> Callable[[], Any]:
    """A fetch that returns (or raises) each item in turn, then the last."""
    it: Iterator[Any] = iter(items)
    last: list[Any] = [None]

    def fetch() -> Any:
        try:
            last[0] = next(it)
        except StopIteration:
            pass
        if isinstance(last[0], BaseException):
            raise last[0]
        return last[0]

    return fetch


def wait(
    fetch: Callable[[], Any], clock: FakeClock, minutes: float = 8
) -> wd.WatchResult:
    return wd.wait_for_runner(
        fetch,
        clock=clock,
        sleep=clock.sleep,
        wait_seconds=minutes * 60,
        poll_seconds=30,
    )


# --- watch: the poll loop -----------------------------------------------------


def test_a_runner_granted_on_the_third_poll_is_acquired() -> None:
    clock = FakeClock()
    fetch = sequence(
        payload(macos_job()),
        payload(macos_job()),
        payload(macos_job("in_progress", runner_id=12)),
    )
    result = wait(fetch, clock)
    assert result.outcome == "acquired"
    assert clock.sleeps == [30, 30]


def test_a_job_still_queued_at_the_deadline_is_stuck() -> None:
    clock = FakeClock()
    result = wait(sequence(payload(macos_job())), clock)
    assert result.outcome == "stuck"
    assert result.waited_seconds >= 8 * 60
    # It polled up to the deadline instead of sleeping the whole wait at once.
    assert set(clock.sleeps) == {30}


def test_the_deadline_counts_from_when_the_job_was_queued() -> None:
    """A watchdog that waited for its own runner must not add that wait on."""
    clock = FakeClock(T0 + 7 * 60)
    result = wait(sequence(payload(macos_job(created=T0))), clock)
    assert result.outcome == "stuck"
    assert len(clock.sleeps) == 2  # 7:00, 7:30, then 8:00 is the deadline


def test_the_default_wait_outlasts_the_slowest_normal_queue() -> None:
    """KAMP-871 measured waits up to 5m20s for a runner that did come."""
    clock = FakeClock()
    queued = payload(macos_job())
    started = payload(macos_job("in_progress", runner_id=1))
    polls = int(5.5 * 60 / wd.POLL_SECONDS)  # still queued at 5m30s
    fetch = sequence(*([queued] * (polls + 1)), started)
    result = wd.wait_for_runner(fetch, clock=clock, sleep=clock.sleep)
    assert result.outcome == "acquired"


def test_a_job_created_in_the_future_counts_from_the_watchdog_start() -> None:
    """Clock skew must not stretch the wait: the earlier of the two wins."""
    clock = FakeClock(T0)
    result = wait(sequence(payload(macos_job(created=T0 + 3600))), clock)
    assert result.outcome == "stuck"
    assert clock.now - T0 >= 8 * 60


@pytest.mark.parametrize("conclusion", ["skipped", "success", "cancelled"])
def test_a_completed_job_needs_no_watching(conclusion: str) -> None:
    clock = FakeClock()
    job = macos_job("completed", conclusion=conclusion)
    assert wait(sequence(payload(job)), clock).outcome == "acquired"
    assert clock.sleeps == []


def test_a_missing_job_needs_no_watching() -> None:
    clock = FakeClock()
    assert wait(sequence(payload()), clock).outcome == "absent"
    assert clock.sleeps == []


def test_started_at_equal_to_created_at_is_still_queued() -> None:
    """The API's quirk: a never-run job's started_at is its created_at."""
    job = macos_job("queued")
    assert job["started_at"] == job["created_at"]
    assert wd.classify_job(job) == "queued"


@pytest.mark.parametrize("status", ["queued", "waiting", "pending", "requested"])
def test_waiting_statuses_are_queued(status: str) -> None:
    assert wd.classify_job(macos_job(status)) == "queued"


def test_an_unknown_status_is_never_treated_as_queued() -> None:
    """Fail open: only a status known to mean 'no runner yet' may be cancelled."""
    assert wd.classify_job(macos_job("something-new")) == "started"


def test_errors_on_every_poll_give_up_without_declaring_stuck() -> None:
    clock = FakeClock()
    result = wait(sequence(RuntimeError("HTTP 502")), clock)
    assert result.outcome == "error"


def test_a_malformed_payload_is_an_error_not_stuck() -> None:
    clock = FakeClock()
    result = wait(sequence({"jobs": "not a list"}), clock)
    assert result.outcome == "error"


def test_a_transient_error_does_not_end_the_watch() -> None:
    clock = FakeClock()
    fetch = sequence(
        RuntimeError("HTTP 502"),
        payload(macos_job("in_progress", runner_id=3)),
    )
    assert wait(fetch, clock).outcome == "acquired"


def test_stuck_needs_a_fresh_queued_reading_at_the_deadline() -> None:
    """Queued once, then only errors: no reading says it is still queued."""
    clock = FakeClock()
    fetch = sequence(payload(macos_job()), RuntimeError("HTTP 502"))
    assert wait(fetch, clock).outcome == "error"


def test_a_zero_minute_wait_is_stuck_on_the_first_queued_poll() -> None:
    """The throwaway-PR proof sets the wait to 0; it must still read once."""
    clock = FakeClock()
    assert wait(sequence(payload(macos_job())), clock, minutes=0).outcome == "stuck"
    assert clock.sleeps == []


def test_the_real_never_acquired_payload_is_finished_not_queued() -> None:
    """Once the platform cancelled it, the job is completed: nothing to do."""
    data = json.loads(FIXTURE.read_text())
    assert wd.classify_job(wd.find_job(data, "sandbox-macos")) == "started"


# --- rerun: the decision ------------------------------------------------------


def workflow_run(**overrides: Any) -> dict[str, Any]:
    run: dict[str, Any] = {
        "id": 52674300854,
        "name": "CI",
        "path": ".github/workflows/ci.yml",
        "event": "pull_request",
        "status": "completed",
        "conclusion": "cancelled",
        "run_attempt": 1,
        "head_sha": SHA,
        "repository": {"full_name": REPO},
        "head_repository": {"full_name": REPO},
        "pull_requests": [{"number": 964, "head": {"sha": SHA}}],
    }
    run.update(overrides)
    return run


def stuck_jobs(**watchdog: Any) -> dict[str, Any]:
    return payload(
        macos_job("completed", conclusion="cancelled", runner_id=0),
        watchdog_job(**watchdog),
    )


def pull(sha: str = SHA, state: str = "open") -> dict[str, Any]:
    return {"number": 964, "state": state, "head": {"sha": sha}}


def test_the_full_watchdog_pattern_is_re_run() -> None:
    assert wd.should_rerun(workflow_run(), stuck_jobs(), pull(), REPO)


@pytest.mark.parametrize(
    "overrides",
    [
        {"run_attempt": 2},
        {"event": "push"},
        {"conclusion": "success"},
        {"path": ".github/workflows/release-please.yml"},
        {"name": "Release Please"},
        {"repository": {"full_name": "someone/else"}},
        {"head_repository": {"full_name": "fork/kamp"}},
        {"pull_requests": []},
        {"pull_requests": [{"number": 1}, {"number": 2}]},
    ],
    ids=lambda o: next(iter(o)) + "=" + str(next(iter(o.values())))[:20],
)
def test_runs_outside_the_one_case_are_not_re_run(overrides: dict[str, Any]) -> None:
    assert not wd.should_rerun(workflow_run(**overrides), stuck_jobs(), pull(), REPO)


def test_a_macos_job_that_got_a_runner_is_not_re_run() -> None:
    jobs = payload(
        macos_job("completed", conclusion="cancelled", runner_id=55),
        watchdog_job(),
    )
    assert not wd.should_rerun(workflow_run(), jobs, pull(), REPO)


def test_a_macos_job_that_ran_steps_is_not_re_run() -> None:
    step = {"name": "Set up job", "status": "completed", "conclusion": "success"}
    jobs = payload(
        macos_job("completed", conclusion="cancelled", runner_id=0, steps=[step]),
        watchdog_job(),
    )
    assert not wd.should_rerun(workflow_run(), jobs, pull(), REPO)


def test_a_macos_job_that_failed_is_not_re_run() -> None:
    jobs = payload(
        macos_job("completed", conclusion="failure", runner_id=0), watchdog_job()
    )
    assert not wd.should_rerun(workflow_run(), jobs, pull(), REPO)


def test_a_run_without_the_watchdog_job_is_not_re_run() -> None:
    """The platform's own 15-min cancel, or a person's, carries no marker."""
    jobs = payload(macos_job("completed", conclusion="cancelled", runner_id=0))
    assert not wd.should_rerun(workflow_run(), jobs, pull(), REPO)


def test_a_watchdog_that_never_reached_its_cancel_step_is_not_re_run() -> None:
    assert not wd.should_rerun(workflow_run(), stuck_jobs(cancel=None), pull(), REPO)
    assert not wd.should_rerun(
        workflow_run(), stuck_jobs(cancel="skipped"), pull(), REPO
    )


def test_a_person_cancelling_during_the_watch_is_not_re_run() -> None:
    """The watch step itself was cancelled, so the watchdog decided nothing.

    Whatever the API then reports for the cancel step after it, the watch
    step's own conclusion says the run was not ended by the watchdog.
    """
    jobs = stuck_jobs(watch="cancelled", cancel="cancelled")
    assert not wd.should_rerun(workflow_run(), jobs, pull(), REPO)


def test_a_cancel_step_still_reported_in_progress_counts_as_started() -> None:
    jobs = stuck_jobs()
    jobs["jobs"][-1]["steps"][-1].update(status="in_progress", conclusion=None)
    assert wd.should_rerun(workflow_run(), jobs, pull(), REPO)


def test_a_stale_run_is_not_re_run() -> None:
    """Re-running it inside the PR's concurrency group would cancel the newer run."""
    assert not wd.should_rerun(workflow_run(), stuck_jobs(), pull(sha="f" * 40), REPO)


def test_a_closed_pr_is_not_re_run() -> None:
    assert not wd.should_rerun(workflow_run(), stuck_jobs(), pull(state="closed"), REPO)


def test_the_real_platform_cancel_is_not_re_run() -> None:
    """Run 52674300854 itself: never acquired, but no watchdog marker."""
    data = json.loads(FIXTURE.read_text())
    assert not wd.should_rerun(workflow_run(), data, pull(), REPO)
    data["jobs"].append(watchdog_job())
    assert wd.should_rerun(workflow_run(), data, pull(), REPO)


# --- the CLI against a fake gh -----------------------------------------------

FAKE_GH = r"""
import json, os, sys
d = os.environ["FAKE_GH_DIR"]
args = sys.argv[1:]
with open(os.path.join(d, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps(args) + "\n")
def serve(name):
    path = os.path.join(d, name)
    if os.path.exists(path + ".fail"):
        sys.stderr.write("HTTP 502 from the fake\n")
        sys.exit(1)
    if os.path.exists(path):
        with open(path) as fh:
            sys.stdout.write(fh.read())
if args[:1] == ["api"]:
    target = args[1]
    serve("pull.json" if "/pulls/" in target else "jobs.json")
elif args[:2] == ["run", "cancel"]:
    serve("cancel")
elif args[:2] == ["run", "rerun"]:
    serve("rerun")
"""

# Fake-gh tests need an executable named `gh` found on PATH, which on Windows
# means a .exe or .bat wrapper. The logic above runs everywhere; the Linux
# `python` job runs these, which is the platform the workflows use.
posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="fake gh is a POSIX shebang script"
)


class FakeGh:
    def __init__(self, root: Path) -> None:
        self.dir = root / "gh"
        self.dir.mkdir()
        exe = self.dir / "gh"
        exe.write_text(f"#!{sys.executable}\n{FAKE_GH}")
        exe.chmod(0o755)

    def serve(self, name: str, body: Any) -> None:
        (self.dir / name).write_text(json.dumps(body))

    def fail(self, name: str) -> None:
        (self.dir / f"{name}.fail").write_text("")

    @property
    def calls(self) -> list[list[str]]:
        log = self.dir / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def run(self, tmp: Path, *args: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["PATH"] = f"{self.dir}{os.pathsep}{env['PATH']}"
        env["FAKE_GH_DIR"] = str(self.dir)
        env["GITHUB_OUTPUT"] = str(tmp / "output")
        env["GITHUB_STEP_SUMMARY"] = str(tmp / "summary")
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )


@pytest.fixture
def gh(tmp_path: Path) -> FakeGh:
    return FakeGh(tmp_path)


WATCH = ["watch", "--repo", REPO, "--run-id", "42", "--attempt", "1"]
WATCH_FAST = [*WATCH, "--poll-seconds", "0"]
CANCEL = ["cancel", "--repo", REPO, "--run-id", "42", "--attempt", "1"]


def outputs(tmp: Path) -> str:
    path = tmp / "output"
    return path.read_text() if path.exists() else ""


def cancels(gh: FakeGh) -> list[list[str]]:
    return [c for c in gh.calls if c[:2] == ["run", "cancel"]]


def reruns(gh: FakeGh) -> list[list[str]]:
    return [c for c in gh.calls if c[:2] == ["run", "rerun"]]


@posix_only
def test_watch_on_a_stuck_job_reports_stuck_and_says_why(
    gh: FakeGh, tmp_path: Path
) -> None:
    gh.serve("jobs.json", payload(macos_job(created=0)))
    proc = gh.run(tmp_path, *WATCH_FAST)
    assert proc.returncode == 0
    assert "stuck=true" in outputs(tmp_path)
    assert "::error::sandbox-macos has been queued" in proc.stdout
    assert "no macOS runner" in (tmp_path / "summary").read_text()
    # Watching never cancels: that is the next, separately named step.
    assert cancels(gh) == []
    assert gh.calls[0][0] == "api"
    assert gh.calls[0][1].startswith(f"repos/{REPO}/actions/runs/42/attempts/1/jobs")


@posix_only
def test_watch_on_a_started_job_is_not_stuck(gh: FakeGh, tmp_path: Path) -> None:
    gh.serve("jobs.json", payload(macos_job("in_progress", runner_id=4)))
    proc = gh.run(tmp_path, *WATCH)
    assert proc.returncode == 0
    assert "stuck=false" in outputs(tmp_path)
    assert "::error::" not in proc.stdout


@posix_only
def test_watch_fails_open_when_the_api_fails(gh: FakeGh, tmp_path: Path) -> None:
    gh.fail("jobs.json")
    proc = gh.run(tmp_path, *WATCH_FAST, "--wait-minutes", "0")
    assert proc.returncode == 0
    assert "stuck=false" in outputs(tmp_path)
    assert cancels(gh) == []


@posix_only
def test_cancel_cancels_a_job_that_is_still_queued(gh: FakeGh, tmp_path: Path) -> None:
    gh.serve("jobs.json", payload(macos_job(created=0)))
    proc = gh.run(tmp_path, *CANCEL)
    assert proc.returncode == 0
    assert cancels(gh) == [["run", "cancel", "42", "--repo", REPO]]


@posix_only
def test_cancel_never_cancels_a_run_whose_macos_job_has_started(
    gh: FakeGh, tmp_path: Path
) -> None:
    """The runner can arrive between the last poll and the cancel step."""
    gh.serve("jobs.json", payload(macos_job("in_progress", runner_id=9)))
    proc = gh.run(tmp_path, *CANCEL)
    assert proc.returncode == 0
    assert cancels(gh) == []
    assert "not cancelling" in proc.stdout


@posix_only
def test_cancel_does_nothing_when_it_cannot_read_the_job(
    gh: FakeGh, tmp_path: Path
) -> None:
    """Positive control for fail-open: an API error must not become a cancel."""
    gh.fail("jobs.json")
    proc = gh.run(tmp_path, *CANCEL)
    assert proc.returncode == 0
    assert cancels(gh) == []


@posix_only
def test_cancel_exits_zero_when_the_cancel_call_is_refused(
    gh: FakeGh, tmp_path: Path
) -> None:
    """A read-only token (Dependabot) refuses the cancel: warn, never fail."""
    gh.serve("jobs.json", payload(macos_job(created=0)))
    gh.fail("cancel")
    proc = gh.run(tmp_path, *CANCEL)
    assert proc.returncode == 0
    assert len(cancels(gh)) == 1
    assert "::warning::" in proc.stdout


def write_event(tmp: Path, run: dict[str, Any]) -> str:
    path = tmp / "event.json"
    path.write_text(json.dumps({"action": "completed", "workflow_run": run}))
    return str(path)


def rerun_args(tmp: Path, run: dict[str, Any]) -> list[str]:
    return ["rerun", "--repo", REPO, "--event-path", write_event(tmp, run)]


@posix_only
def test_rerun_re_runs_the_failed_jobs_of_a_watchdog_cancelled_run(
    gh: FakeGh, tmp_path: Path
) -> None:
    gh.serve("jobs.json", stuck_jobs())
    gh.serve("pull.json", pull())
    proc = gh.run(tmp_path, *rerun_args(tmp_path, workflow_run()))
    assert proc.returncode == 0, proc.stderr
    assert reruns(gh) == [["run", "rerun", "52674300854", "--failed", "--repo", REPO]]
    jobs_call = [c for c in gh.calls if c[:1] == ["api"] and "/jobs" in c[1]]
    # Attempt 1's jobs, by number: never "the latest attempt", which could be
    # a re-run someone already started.
    assert jobs_call[0][1].startswith(
        f"repos/{REPO}/actions/runs/52674300854/attempts/1/jobs"
    )


@posix_only
@pytest.mark.parametrize(
    "case",
    ["attempt-2", "stale-sha", "no-marker", "fork", "release-please", "api-error"],
)
def test_rerun_does_nothing_outside_the_one_case(
    gh: FakeGh, tmp_path: Path, case: str
) -> None:
    run = workflow_run()
    gh.serve("jobs.json", stuck_jobs())
    gh.serve("pull.json", pull())
    if case == "attempt-2":
        run["run_attempt"] = 2
    elif case == "stale-sha":
        gh.serve("pull.json", pull(sha="0" * 40))
    elif case == "no-marker":
        gh.serve("jobs.json", stuck_jobs(cancel=None))
    elif case == "fork":
        run["head_repository"] = {"full_name": "fork/kamp"}
    elif case == "release-please":
        run.update(name="Release Please", path=".github/workflows/release-please.yml")
    elif case == "api-error":
        gh.fail("pull.json")
    proc = gh.run(tmp_path, *rerun_args(tmp_path, run))
    assert proc.returncode == 0
    assert reruns(gh) == []


@posix_only
def test_rerun_fails_open_on_an_unreadable_event(gh: FakeGh, tmp_path: Path) -> None:
    proc = gh.run(
        tmp_path, "rerun", "--repo", REPO, "--event-path", str(tmp_path / "nope")
    )
    assert proc.returncode == 0
    assert gh.calls == []


def test_main_fails_open_on_an_unexpected_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(wd, "watch", boom)
    assert wd.main(WATCH) == 0


# --- workflow shape -----------------------------------------------------------


def _job_block(text: str, job: str) -> str:
    match = re.search(
        rf"^  {re.escape(job)}:[ \t]*\n((?:    .*\n|[ \t]*\n)+)", text, re.M
    )
    assert match, f"no job {job!r}"
    return match.group(1)


def _key(block: str, key: str, indent: int = 4) -> str:
    match = re.search(
        rf"^ {{{indent}}}{re.escape(key)}:[ \t]*(.*?)[ \t]*$", block, re.M
    )
    assert match, f"no {key!r} at indent {indent}"
    return match.group(1)


def _expr(value: str) -> str:
    value = value.strip()
    assert value.startswith("${{") and value.endswith("}}"), value
    return value[3:-2].strip()


def test_sandbox_macos_keeps_its_required_check_shape() -> None:
    block = _job_block(CI.read_text(), "sandbox-macos")
    assert not re.search(r"^    name:", block, re.M), "a name: renames the check"
    assert _key(block, "needs") == "changes"


def test_the_watchdog_runs_exactly_when_sandbox_macos_does_on_a_same_repo_pr() -> None:
    text = CI.read_text()
    sandbox = _expr(_key(_job_block(text, "sandbox-macos"), "if"))
    watchdog = _job_block(text, "macos-watchdog")
    cond = _expr(_key(watchdog, "if"))
    assert cond.startswith(sandbox + " &&"), "watchdog if: must extend sandbox's"
    assert "github.event_name == 'pull_request'" in cond
    assert "github.event.pull_request.head.repo.full_name == github.repository" in cond
    assert _key(watchdog, "needs") == "changes"
    assert _key(watchdog, "runs-on") == "ubuntu-latest"


def test_only_the_watchdog_job_may_write_to_actions() -> None:
    text = CI.read_text()
    top = re.search(r"^permissions:[ \t]*\n((?:[ \t]+.*\n)+)", text, re.M)
    assert top and top.group(1).strip() == "contents: read"
    watchdog = _job_block(text, "macos-watchdog")
    assert re.search(r"^    permissions:\n      actions: write\n", watchdog, re.M)
    assert text.count("actions: write") == 1


def test_no_job_waits_on_the_watchdog() -> None:
    """It must never gate, delay or skip anything, sandbox-macos above all."""
    needs = re.findall(r"^    needs:[ \t]*(.*)$", CI.read_text(), re.M)
    assert needs and not any("macos-watchdog" in n for n in needs)


def test_the_watchdog_cancels_only_in_its_own_named_step() -> None:
    """The re-run side reads this step's name as the watchdog's marker."""
    watchdog = _job_block(CI.read_text(), "macos-watchdog")
    assert f"- name: {wd.WATCH_STEP}\n" in watchdog
    assert f"- name: {wd.CANCEL_STEP}\n" in watchdog
    assert "if: steps.watch.outputs.stuck == 'true'" in watchdog
    assert watchdog.count("macos_watchdog.py cancel") == 1
    assert "timeout-minutes:" in watchdog


def test_the_rerun_workflow_listens_only_to_completed_ci_runs() -> None:
    text = RERUN.read_text()
    on = re.search(r"^on:[ \t]*\n((?:[ \t]+.*\n)+)", text, re.M)
    assert on
    assert re.search(
        r"workflow_run:\n\s+workflows: \[CI\]\n\s+types: \[completed\]", on.group(1)
    )
    assert "pull_request" not in on.group(1)


def test_the_rerun_workflow_never_runs_pr_code_or_interpolates_into_shell() -> None:
    text = RERUN.read_text()
    assert "pull_request_target" not in text
    assert "ref:" not in text, "checkout must stay on the default branch"
    for line in re.findall(r"^\s+run:.*$", text, re.M):
        assert "${{" not in line, line


def test_the_rerun_workflow_gates_on_attempt_event_and_repo() -> None:
    cond = RERUN.read_text()
    for clause in (
        "github.event.workflow_run.run_attempt == 1",
        "github.event.workflow_run.event == 'pull_request'",
        "github.event.workflow_run.conclusion != 'success'",
        "github.event.workflow_run.path == '.github/workflows/ci.yml'",
        "github.event.workflow_run.head_repository.full_name == github.repository",
    ):
        assert clause in cond, clause


def test_the_rerun_workflow_permissions_are_least_privilege() -> None:
    text = RERUN.read_text()
    top = re.search(r"^permissions:[ \t]*\n((?:[ \t]+.*\n)+)", text, re.M)
    assert top
    granted = sorted(line.strip() for line in top.group(1).splitlines() if line.strip())
    assert granted == ["actions: write", "contents: read", "pull-requests: read"]


def test_new_actions_are_pinned_by_sha() -> None:
    for path in (CI, RERUN):
        for ref in re.findall(r"uses:\s*(\S+)", path.read_text()):
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", ref), ref
