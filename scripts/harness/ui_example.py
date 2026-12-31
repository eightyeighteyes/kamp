"""Run one renderer driver on the branch and on its controls.

What the KAMP-844, 846, 847 and 884 examples share: a synthetic library per tree, an
:class:`ElectronRun`, one driver, mutants of the renderer, and the check that
each tree failed exactly what it must.
"""

from __future__ import annotations

import argparse
import json
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .controls import ControlMismatch, Outcome, check_controls, mutant, summarize
from .daemon import IsolatedDaemon
from .electron import ElectronRun, find_node, linked_node_modules
from .isolation import REPO_ROOT, HarnessIsolationError
from .media import SyntheticLibrary

Results = dict[str, list[Outcome]]


#: Makes a tree's daemon, as ``ElectronRun(daemon_factory=)`` calls it.
DaemonFactory = Callable[..., Any]


@dataclass(frozen=True)
class UiExample:
    #: Names the scratch dir: ``kamp-846``.
    name: str
    driver: Path
    #: Every check the driver records. A tree that reports fewer stopped early,
    #: and is a mismatch, never a control that "failed as expected" (KAMP-817).
    check_names: Sequence[str]
    #: label -> what it must fail; "branch" first, so it builds the renderer.
    expected_failures: Mapping[str, set[str]]
    #: label -> (file, old, new); each ``old`` occurs exactly once at HEAD.
    mutants: Mapping[str, tuple[str, str, str]]
    #: (scratch, label) -> the tree's own library: a driver may write tags.
    build_fixture: Callable[[Path, str], SyntheticLibrary]
    #: Raises :class:`ControlMismatch` if a tree failed for another reason.
    check_reasons: Callable[[Results], None]
    #: Runs once the daemon is up, before the driver.
    prepare: Callable[[ElectronRun, str], None] = lambda run, label: None
    #: Extra arguments for the driver.
    driver_args: Callable[[SyntheticLibrary], list[str]] = lambda lib: []
    #: (the tree's scratch dir) -> what its daemon is made with, and whatever
    #: that daemon talks to, for as long as the tree runs (KAMP-884).
    daemon: Callable[[Path], AbstractContextManager[DaemonFactory]] = (
        lambda scratch: nullcontext(IsolatedDaemon)
    )

    def run_tree(
        self, label: str, ui_dir: Path, scratch: Path, *, build: bool
    ) -> list[Outcome]:
        print(f"[{label}] renderer {ui_dir}", flush=True)
        lib = self.build_fixture(scratch, label)
        with self.daemon(scratch / label) as factory:
            with ElectronRun(
                scratch / label / "run",
                ui_dir=ui_dir,
                seed=lib,
                build=build,
                daemon_factory=factory,
            ) as run:
                self.prepare(run, label)
                result = run.drive(
                    [find_node(), str(self.driver), *self.driver_args(lib)]
                )
        run.report_teardown()
        if not run.teardown_ok:
            bad = [name for name, ok, _ in run.teardown if not ok]
            raise ControlMismatch(f"{label}: teardown left {bad}")
        outcomes = result.complete(self.check_names)
        print(f"[{label}] {summarize(outcomes)}", flush=True)
        return outcomes

    def run_label(self, label: str, scratch: Path, build: bool) -> list[Outcome]:
        if label not in self.mutants:
            # The branch's own renderer; at most what it is given differs.
            return self.run_tree(label, REPO_ROOT / "kamp_ui", scratch, build=build)
        path, old, new = self.mutants[label]
        with mutant(path, old, new, scratch / "trees" / label) as wt:
            # Unlinked before mutant() removes the worktree (see the helper).
            with linked_node_modules(wt / "kamp_ui"):
                # Always built: the mutant's out/ is its own, in the worktree.
                return self.run_tree(label, wt / "kamp_ui", scratch, build=True)

    def main(self, argv: list[str] | None = None) -> int:
        ap = argparse.ArgumentParser(description=f"The {self.name} UI harness")
        group = ap.add_mutually_exclusive_group(required=True)
        group.add_argument("--tree", choices=sorted(self.expected_failures))
        group.add_argument("--controls", action="store_true")
        ap.add_argument("--scratch", type=Path, default=None)
        ap.add_argument(
            "--no-build", action="store_true", help="reuse the branch's kamp_ui/out"
        )
        args = ap.parse_args(argv)

        scratch = (
            args.scratch or Path(tempfile.mkdtemp(prefix=f"{self.name}-"))
        ).resolve()
        print(f"scratch: {scratch} (kept)", flush=True)
        labels = list(self.expected_failures) if args.controls else [args.tree]
        results: Results = {}
        try:
            for label in labels:
                # "branch" runs first and has built the renderer by then.
                build = not args.no_build and "branch" not in results
                results[label] = self.run_label(label, scratch, build)
        except HarnessIsolationError as exc:
            print(f"REFUSED: {exc}", flush=True)
            return 3
        (scratch / "results.json").write_text(
            json.dumps(
                {k: [o.__dict__ for o in v] for k, v in results.items()}, indent=2
            ),
            encoding="utf-8",
        )
        if not args.controls:
            return 0 if all(o.passed for o in results[args.tree]) else 1
        check_controls(
            results, dict(self.expected_failures), expected_names=self.check_names
        )
        self.check_reasons(results)
        print("controls: every tree failed exactly what it must")
        return 0


def failure_detail(results: Results, label: str, name: str) -> str:
    return next(o.detail for o in results[label] if o.name == name)
