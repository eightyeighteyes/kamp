"""End a CI run whose `sandbox-macos` never gets a macOS runner, then re-run it once.

`sandbox-macos` is a required check, and sometimes no macOS runner is ever
granted: the job stays `queued` until something cancels it at about 15
minutes, and the PR stays red until a person re-runs it (KAMP-870). GitHub has
no per-job queue timeout, no API that cancels one job, and re-runs only jobs of
a run that has finished. So the fix takes two hops:

``watch``/``cancel``
    In the run itself, a Linux ``macos-watchdog`` job polls the jobs API. If
    `sandbox-macos` is still queued ``WAIT_MINUTES`` after it was queued, the
    watch step says so and a separately named cancel step cancels the whole
    run. The cancel step reads the job once more first, so a runner granted in
    between is never thrown away.

``rerun``
    A ``workflow_run`` workflow (ci-rerun-macos.yml) runs when CI completes and
    re-runs the failed and cancelled jobs once, but only for the exact pattern
    the watchdog leaves behind (see ``should_rerun``).

Every error answers "do nothing" and exits 0: neither hop may block or fail
the required check, and a manual re-run still works.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence

MACOS_JOB = "sandbox-macos"
WATCHDOG_JOB = "macos-watchdog"
# Step names are the marker the re-run reads; ci.yml must use them verbatim.
WATCH_STEP = "Wait for a macOS runner"
CANCEL_STEP = "Cancel the run (runner not acquired)"
CI_PATH = ".github/workflows/ci.yml"
CI_NAME = "CI"

# The slowest normal wait measured on KAMP-871/870 was 5m20s; 8 minutes leaves
# room for that and still beats the 15-minute cancel by 7.
WAIT_MINUTES = 8.0
POLL_SECONDS = 30.0

# Statuses that mean "no runner yet". Anything else, including a status
# GitHub adds later, counts as started, so the watchdog never cancels a job it
# does not understand.
WAITING_STATUSES = frozenset({"queued", "waiting", "pending", "requested"})


@dataclass(frozen=True)
class WatchResult:
    outcome: str  # "acquired" | "absent" | "stuck" | "error"
    waited_seconds: float = 0.0
    detail: str = ""


# --- pure decisions -----------------------------------------------------------


def find_job(jobs_payload: Mapping[str, Any], name: str) -> Optional[Mapping[str, Any]]:
    """The job called ``name`` in a jobs-API payload, or None.

    Raises ValueError on a payload that is not the documented shape, so a
    malformed answer is an error, never "the job is missing".
    """
    jobs = jobs_payload.get("jobs")
    if not isinstance(jobs, list):
        raise ValueError("jobs payload has no 'jobs' list")
    for job in jobs:
        if isinstance(job, Mapping) and job.get("name") == name:
            return job
    return None


def classify_job(job: Optional[Mapping[str, Any]]) -> str:
    """ "absent", "queued", or "started" (running, finished, or unknown).

    Reads ``status`` only. ``started_at`` is useless here: the API sets it to
    ``created_at`` for a job that never ran (run 52674300854).
    """
    if job is None:
        return "absent"
    return "queued" if job.get("status") in WAITING_STATUSES else "started"


def parse_time(value: Any) -> Optional[float]:
    if not isinstance(value, str):
        return None
    try:
        return _dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def wait_for_runner(
    fetch: Callable[[], Mapping[str, Any]],
    *,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    wait_seconds: float = WAIT_MINUTES * 60,
    poll_seconds: float = POLL_SECONDS,
) -> WatchResult:
    """Poll until the macOS job starts, vanishes, or is queued past the deadline.

    The deadline counts from the earlier of the job's ``created_at`` and this
    call, so time the watchdog spent waiting for its own runner is not added
    on, and a skewed ``created_at`` in the future cannot stretch the wait.
    "stuck" is only ever said on a fresh reading that shows the job queued;
    if the readings fail, the answer is "error" once the deadline (plus two
    polls of grace) has passed.
    """
    start = clock()
    last_error = ""
    while True:
        try:
            job = find_job(fetch(), MACOS_JOB)
        except Exception as exc:  # fail open: an unreadable job is not stuck
            last_error = f"{type(exc).__name__}: {exc}"
            print(f"::warning::macos_watchdog: could not read jobs ({last_error})")
            if clock() - start >= wait_seconds + 2 * poll_seconds:
                return WatchResult("error", clock() - start, last_error)
            sleep(poll_seconds)
            continue
        state = classify_job(job)
        if state == "absent":
            return WatchResult("absent")
        if state == "started":
            return WatchResult("acquired", clock() - start)
        assert job is not None
        created = parse_time(job.get("created_at"))
        queued_since = start if created is None else min(start, created)
        waited = clock() - queued_since
        if waited >= wait_seconds:
            return WatchResult("stuck", waited)
        sleep(poll_seconds)


def _step(job: Mapping[str, Any], name: str) -> Optional[Mapping[str, Any]]:
    for step in job.get("steps") or []:
        if isinstance(step, Mapping) and step.get("name") == name:
            return step
    return None


def run_refusal(run: Mapping[str, Any], repo: str) -> Optional[str]:
    """Why this workflow_run must not be re-run, or None. Needs no API call."""
    if run.get("name") != CI_NAME or run.get("path") != CI_PATH:
        return f"not this repo's CI workflow ({run.get('path')!r})"
    if (run.get("repository") or {}).get("full_name") != repo:
        return "run belongs to another repository"
    if (run.get("head_repository") or {}).get("full_name") != repo:
        return "run is from a fork"
    if run.get("event") != "pull_request":
        return f"event {run.get('event')!r} is not a pull request"
    if run.get("conclusion") == "success":
        return "run succeeded"
    # One automatic re-run, ever: the re-run is attempt 2, which this refuses,
    # so the two hops can never loop.
    if run.get("run_attempt") != 1:
        return f"attempt {run.get('run_attempt')!r} is not the first"
    if len(run.get("pull_requests") or []) != 1:
        return "run is not tied to exactly one pull request"
    return None


def jobs_refusal(jobs_payload: Mapping[str, Any]) -> Optional[str]:
    """Why the jobs do not show a watchdog-cancelled, never-acquired macOS job."""
    macos = find_job(jobs_payload, MACOS_JOB)
    if macos is None:
        return "no sandbox-macos job"
    if macos.get("conclusion") != "cancelled":
        return f"sandbox-macos concluded {macos.get('conclusion')!r}"
    if macos.get("runner_id") not in (0, None) or macos.get("steps"):
        return "sandbox-macos got a runner"
    watchdog = find_job(jobs_payload, WATCHDOG_JOB)
    if watchdog is None:
        # The platform's own cancel, or a person's: cannot tell them apart.
        return "no macos-watchdog job"
    watch = _step(watchdog, WATCH_STEP)
    if watch is None or watch.get("conclusion") != "success":
        # Cancelled during the watch: the watchdog never decided "stuck".
        return "watchdog's watch step did not finish"
    cancel = _step(watchdog, CANCEL_STEP)
    if cancel is None or cancel.get("conclusion") == "skipped":
        return "watchdog did not cancel the run"
    if cancel.get("status") not in ("in_progress", "completed"):
        return "watchdog's cancel step never started"
    return None


def pr_refusal(run: Mapping[str, Any], pr: Mapping[str, Any]) -> Optional[str]:
    """Why the PR has moved on. A re-run of a stale run would join the PR's
    concurrency group and cancel the newer run."""
    if pr.get("state") != "open":
        return f"pull request is {pr.get('state')!r}"
    if (pr.get("head") or {}).get("sha") != run.get("head_sha"):
        return "pull request has a newer head than this run"
    return None


def should_rerun(
    run: Mapping[str, Any],
    jobs_payload: Mapping[str, Any],
    pr: Mapping[str, Any],
    repo: str,
) -> bool:
    try:
        return (
            run_refusal(run, repo) is None
            and jobs_refusal(jobs_payload) is None
            and pr_refusal(run, pr) is None
        )
    except Exception:
        return False


# --- gh and the GitHub step files ---------------------------------------------


def gh(*args: str) -> str:
    """Run the gh CLI (preinstalled on runners, GH_TOKEN from the job env)."""
    proc = subprocess.run(
        ["gh", *args], capture_output=True, text=True, timeout=60, check=False
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh {args[0]} failed: {proc.stderr.strip()[:300]}")
    return proc.stdout


def gh_json(path: str) -> Mapping[str, Any]:
    data = json.loads(gh("api", path))
    if not isinstance(data, Mapping):
        raise ValueError(f"{path} did not return an object")
    return data


def jobs_path(repo: str, run_id: str, attempt: str) -> str:
    # By attempt number, never "the latest attempt": that could be a re-run
    # someone has already started.
    return f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"


def _append(env_name: str, text: str) -> None:
    path = os.environ.get(env_name)
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)


# --- subcommands --------------------------------------------------------------


def watch(args: argparse.Namespace) -> None:
    result = wait_for_runner(
        lambda: gh_json(jobs_path(args.repo, args.run_id, args.attempt)),
        wait_seconds=args.wait_minutes * 60,
        poll_seconds=args.poll_seconds,
    )
    stuck = result.outcome == "stuck"
    if stuck:
        minutes = result.waited_seconds / 60
        message = (
            f"sandbox-macos has been queued for {minutes:.0f} min with no macOS "
            "runner; cancelling run so it can be re-run"
        )
        print(f"::error::{message}")
        _append(
            "GITHUB_STEP_SUMMARY",
            f"### macOS runner not acquired\n\n{message} (KAMP-870). "
            "`ci-rerun-macos` re-runs it once; after that, re-run by hand.\n",
        )
    else:
        print(f"macos_watchdog: {result.outcome} {result.detail}".rstrip())
    _append("GITHUB_OUTPUT", f"stuck={'true' if stuck else 'false'}\n")


def cancel(args: argparse.Namespace) -> None:
    try:
        job = find_job(
            gh_json(jobs_path(args.repo, args.run_id, args.attempt)), MACOS_JOB
        )
    except Exception as exc:
        print(
            f"::warning::macos_watchdog: could not re-read the job ({exc}); not cancelling"
        )
        return
    if classify_job(job) != "queued":
        print("macos_watchdog: sandbox-macos is no longer queued; not cancelling")
        return
    try:
        gh("run", "cancel", args.run_id, "--repo", args.repo)
    except Exception as exc:
        # A read-only token (e.g. a Dependabot PR) lands here.
        print(f"::warning::macos_watchdog: cancel refused ({exc})")
        return
    print(f"macos_watchdog: cancelled run {args.run_id}")


def rerun(args: argparse.Namespace) -> None:
    with open(args.event_path, encoding="utf-8") as fh:
        run = json.load(fh)["workflow_run"]
    reason = run_refusal(run, args.repo)
    if reason is None:
        attempt = str(run["run_attempt"])
        reason = jobs_refusal(gh_json(jobs_path(args.repo, str(run["id"]), attempt)))
    if reason is None:
        number = int(run["pull_requests"][0]["number"])
        reason = pr_refusal(run, gh_json(f"repos/{args.repo}/pulls/{number}"))
    if reason is not None:
        print(f"macos_watchdog: not re-running run {run.get('id')}: {reason}")
        return
    gh("run", "rerun", str(run["id"]), "--failed", "--repo", args.repo)
    print(f"macos_watchdog: re-ran the failed jobs of run {run['id']}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("watch", "cancel"):
        p = sub.add_parser(name)
        p.add_argument("--repo", required=True)
        p.add_argument("--run-id", required=True)
        p.add_argument("--attempt", required=True)
        p.add_argument("--wait-minutes", type=float, default=WAIT_MINUTES)
        p.add_argument("--poll-seconds", type=float, default=POLL_SECONDS)
    p = sub.add_parser("rerun")
    p.add_argument("--repo", required=True)
    p.add_argument("--event-path", required=True)
    args = parser.parse_args(argv)
    commands: dict[str, Callable[[argparse.Namespace], None]] = {
        "watch": watch,
        "cancel": cancel,
        "rerun": rerun,
    }
    try:
        commands[args.command](args)
    except Exception as exc:  # fail open: the required check is never ours
        print(f"::warning::macos_watchdog {args.command}: {type(exc).__name__}: {exc}")
        if args.command == "watch":
            _append("GITHUB_OUTPUT", "stuck=false\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
