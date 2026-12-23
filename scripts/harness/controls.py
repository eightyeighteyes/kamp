"""Positive controls: run the same scenarios against trees that must fail.

A harness that only runs against the branch proves the scenarios pass, not
that they test anything. These helpers run them against an older ref (a git
worktree) or a one-line mutant, and :func:`check_controls` turns "the control
passed" into an error instead of a green run (KAMP-815).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Collection, Iterator, Literal, Mapping, Sequence

from .isolation import PRODUCTION_STATE_DIR, REPO_ROOT

Result = Literal["PASS", "FAIL", "SKIPPED"]

#: Production files a harness must never change. ``daemon.pid`` and the tokens
#: are included because a daemon pointed at the wrong state dir rewrites them
#: on start-up, before it does anything else.
PRODUCTION_FILES = tuple(
    PRODUCTION_STATE_DIR / name
    for name in (
        "library.db",
        "library.db-wal",
        "library.db-shm",
        ".token",
        ".main-token",
        "daemon.pid",
    )
)


class HarnessCannotFail(AssertionError):
    """A control run could not have failed, so the subject run proves nothing."""


class ControlMismatch(AssertionError):
    """A run failed where it should pass: harness noise or a real regression."""


class MutantError(ValueError):
    """A mutant's edit did not match exactly once."""


class WrongTreeError(RuntimeError):
    """The process imported kamp from somewhere other than the tree under test."""


class ScenarioSkipped(Exception):
    """A scenario could not run (an unfetchable stream, a missing binary).

    Recorded as SKIPPED, which is never a pass: a skipped scenario on the
    subject fails the run, and on a control it is not evidence of a failure.
    """


# ---------------------------------------------------------------- trees


def imported_from(
    code_dir: Path, env: Mapping[str, str] | None = None, python: str = sys.executable
) -> dict[str, Path]:
    """Where a child started like the daemon (cwd *code_dir*) imports kamp from."""
    probe = (
        "import json, kamp_core, kamp_daemon;"
        "print(json.dumps({m.__name__: m.__file__ for m in (kamp_core, kamp_daemon)}))"
    )
    result = subprocess.run(
        [python, "-c", probe],
        cwd=code_dir,
        env=None if env is None else dict(env),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise WrongTreeError(f"could not import kamp from {code_dir}: {result.stderr}")
    return {k: Path(v) for k, v in json.loads(result.stdout).items()}


def assert_imported_from(
    code_dir: Path, env: Mapping[str, str] | None = None, python: str = sys.executable
) -> None:
    """Refuse to go on unless both kamp packages come from *code_dir*.

    The editable install points at the main checkout, so a worktree that
    isn't first on the path silently runs main's code: the positive control
    then "fails" or "passes" for the wrong tree.
    """
    root = code_dir.resolve()
    for name, path in imported_from(code_dir, env, python).items():
        if not path.resolve().is_relative_to(root):
            raise WrongTreeError(f"{name} imported from {path}, not from {code_dir}")


def _slug(ref: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", ref)[:60] or "ref"


@contextmanager
def worktree(ref: str, scratch: Path, repo: Path = REPO_ROOT) -> Iterator[Path]:
    """A detached checkout of *ref* under *scratch*, removed on exit.

    A worktree has no ``.venv``: run it with the main checkout's interpreter
    and the tree first on PYTHONPATH (``harness_env`` does that; see
    scripts/CLAUDE.md, KAMP-806).
    """
    scratch.mkdir(parents=True, exist_ok=True)
    path = scratch / f"wt-{_slug(ref)}"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "--detach", str(path), ref],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        yield path
    finally:
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "remove", "--force", str(path)],
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "prune"], capture_output=True
        )


@contextmanager
def mutant(
    path: str,
    old: str,
    new: str,
    scratch: Path,
    ref: str = "HEAD",
    repo: Path = REPO_ROOT,
) -> Iterator[Path]:
    """A worktree of *ref* with *old* replaced by *new* in *path*, once.

    Exactly one match or :class:`MutantError`: a mutation that silently
    matched nothing would run the unmodified tree and "pass" as a control.
    """
    with worktree(ref, scratch / "mutant", repo=repo) as wt:
        target = wt / path
        text = target.read_text(encoding="utf-8")
        count = text.count(old)
        if count != 1:
            raise MutantError(f"{old!r} occurs {count} times in {path} at {ref}")
        target.write_text(text.replace(old, new), encoding="utf-8")
        yield wt


# ---------------------------------------------------------------- scenarios


@dataclass(frozen=True)
class Scenario:
    name: str
    run: Callable[..., str]  # returns a one-line detail on success


@dataclass(frozen=True)
class Outcome:
    name: str
    result: Result
    detail: str

    @property
    def passed(self) -> bool:
        return self.result == "PASS"


def run_scenarios(
    scenarios: Sequence[Scenario],
    *,
    only: str = "",
    after_each: Callable[[], None] | None = None,
    report: Callable[[Outcome], None] | None = None,
    **context: object,
) -> list[Outcome]:
    """Run each scenario with *context* as keyword arguments.

    *after_each* runs after every scenario, pass or fail, so one scenario's
    leftovers (a pause still fading in) can't fail the next.
    """
    outcomes: list[Outcome] = []
    for scenario in scenarios:
        if only and only not in scenario.name:
            continue
        try:
            outcome = Outcome(scenario.name, "PASS", scenario.run(**context))
        except ScenarioSkipped as exc:
            outcome = Outcome(scenario.name, "SKIPPED", str(exc))
        except Exception as exc:  # noqa: BLE001 - a scenario failure is data
            outcome = Outcome(scenario.name, "FAIL", f"{type(exc).__name__}: {exc}")
        finally:
            if after_each is not None:
                after_each()
        outcomes.append(outcome)
        if report is not None:
            report(outcome)
    return outcomes


def summarize(outcomes: Sequence[Outcome]) -> str:
    passed = sum(o.passed for o in outcomes)
    return f"{passed}/{len(outcomes)} passed"


def check_controls(
    results: Mapping[str, Sequence[Outcome]],
    expected_failures: Mapping[str, Collection[str]],
    *,
    expected_names: Collection[str] | None = None,
) -> None:
    """Check every tree failed exactly what it should.

    *expected_failures* maps a tree label to the scenario names that must
    FAIL there. An empty set marks the subject (everything must PASS). Any
    tree with a non-empty set is a positive control, and at least one is
    required.

    *expected_names*, when given, is the full set of checks every tree must
    report. Without it only the outcomes present are judged, so a run that
    stopped after its first check (a crashed driver) could pass as "failed
    exactly that one" (KAMP-817).

    Raises :class:`HarnessCannotFail` when a control passes everything, passes
    an expected failure, or skips one (a skip is not evidence). Raises
    :class:`ControlMismatch` when any tree fails something it should pass, or
    is missing a name from *expected_names*.
    """
    if not any(expected_failures.values()):
        raise HarnessCannotFail(
            "no positive control: at least one tree must be expected to fail"
        )
    for tree, expected in expected_failures.items():
        if tree not in results:
            raise HarnessCannotFail(f"control {tree!r} never ran")
        outcomes = {o.name: o for o in results[tree]}
        if expected_names is not None:
            missing = set(expected_names) - set(outcomes)
            if missing:
                raise ControlMismatch(
                    f"{tree}: stopped early, no outcome for {sorted(missing)}"
                )
        unknown = set(expected) - set(outcomes)
        if unknown:
            raise ControlMismatch(f"{tree}: no outcome for {sorted(unknown)}")
        if expected and all(o.passed for o in outcomes.values()):
            raise HarnessCannotFail(f"control {tree!r} passed every scenario")
        for name, outcome in outcomes.items():
            if name in expected:
                if outcome.result == "PASS":
                    raise HarnessCannotFail(
                        f"control {tree!r} passed {name!r}, which it must fail"
                    )
                if outcome.result == "SKIPPED":
                    raise HarnessCannotFail(
                        f"control {tree!r} SKIPPED {name!r}; a skip proves nothing"
                    )
            elif not outcome.passed:
                raise ControlMismatch(
                    f"{tree}: {name!r} was {outcome.result}, expected PASS:"
                    f" {outcome.detail}"
                )


# ---------------------------------------------------------------- snapshots

Stamp = tuple[int, int] | None


@dataclass(frozen=True)
class StateSnapshot:
    """``(size, mtime_ns)`` per file, or None when absent. Reads no contents."""

    files: dict[Path, Stamp]

    @classmethod
    def take(cls, paths: Sequence[Path] = PRODUCTION_FILES) -> "StateSnapshot":
        stamps: dict[Path, Stamp] = {}
        for path in paths:
            try:
                st = path.stat()
            except FileNotFoundError:
                stamps[path] = None
            else:
                stamps[path] = (st.st_size, st.st_mtime_ns)
        return cls(stamps)

    def changed(self, before: "StateSnapshot") -> list[Path]:
        return [p for p, stamp in self.files.items() if before.files.get(p) != stamp]

    def assert_unchanged_since(self, before: "StateSnapshot") -> None:
        changed = self.changed(before)
        if changed:
            raise AssertionError(
                "state changed: "
                + ", ".join(
                    f"{p}: {before.files.get(p)} -> {self.files[p]}" for p in changed
                )
            )
