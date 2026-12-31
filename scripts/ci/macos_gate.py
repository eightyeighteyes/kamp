"""Decide whether the `sandbox-macos` CI job has anything to test (KAMP-855).

macOS runners are scarce, and the job waits for one even on a PR that only
edits docs. The job is a *required* check, so it cannot simply not run: a
check that never reports leaves the PR pending forever. Instead ci.yml runs
this script in a cheap `changes` job and gives `sandbox-macos` an `if:` on the
result; a job skipped by `if:` reports `skipped`, which satisfies a required
check. A push to main skips it too (KAMP-871): the PR run already covered it.

The list below is therefore the risk, not the mechanism. It is an *inverse*
list: only paths that provably cannot be read by the macOS job's tests may be
skipped, and everything unknown runs the job. Every failure mode answers
"run it" (see ``main``).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path
from typing import Sequence

# Prefixes the macOS job's tests never read: prose and planning notes.
# kamp_ui/** is deliberately NOT here. The macOS job's harness tests read
# kamp_ui/package.json, kamp_ui/src/renderer/src/App.tsx and
# kamp_ui/src/shared/panelPlacement.ts (a mutant target), and probe
# kamp_ui/resources for mpv; with that many readers a UI-only PR is not
# provably irrelevant, so a UI PR still runs the job.
SKIP_PREFIXES: tuple[str, ...] = (
    "docs/",
    "project/",
)

# Markdown anywhere is prose, EXCEPT under these prefixes: the harness README
# documents commands the harness tests exercise, and tests/ may carry
# markdown fixtures.
MARKDOWN_RUNS_UNDER: tuple[str, ...] = (
    "scripts/",
    "tests/",
)


# Files release-please rewrites on every release (KAMP-872). Nothing reads it.
SKIP_FILES: frozenset[str] = frozenset({".release-please-manifest.json"})

# Files the macOS job DOES read (the harness tests read kamp_ui/package.json;
# pyproject.toml configures the test run), yet a release PR edits exactly one
# line of each. They are NOT skippable by path: ``needs_macos`` stays
# path-only, and ``decide`` skips one only when ``version_only_change`` proves
# the diff is the project version line and nothing else.
#
# The regex is strict on purpose: pyproject's is anchored at column 0, so
# `python-version = ...` and the inline `{version = ...}` of a dependency do
# not match; package.json's needs the top-level two-space indent, so a nested
# "version" key does not either. Neither is enough alone (a second table can
# hold a column-0 `version = `), so the changed line must also be the FIRST
# such line in the file, which is the project's.
VERSION_LINE: dict[str, re.Pattern[str]] = {
    "pyproject.toml": re.compile(r'^version = "[^"\n]*"$'),
    "kamp_ui/package.json": re.compile(r'^  "version": "[^"\n]*",?$'),
}

_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


class GateError(Exception):
    """The diff could not be trusted; the caller must run the job."""


def is_skippable(path: str) -> bool:
    """True only if the macOS job provably cannot read ``path``."""
    if path in SKIP_FILES or path.startswith(SKIP_PREFIXES):
        return True
    return path.endswith(".md") and not path.startswith(MARKDOWN_RUNS_UNDER)


def needs_macos(paths: Sequence[str]) -> bool:
    """False only when every changed path is skippable; empty means run."""
    if not paths:
        return True
    return not all(is_skippable(p) for p in paths)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True)


def changed_paths(repo: Path) -> list[str]:
    """Paths the PR changes, from the pull_request merge commit.

    actions/checkout builds a merge of the PR head into the base: HEAD^1 is
    the base and HEAD^2 the PR head. On anything else HEAD^1..HEAD is not the
    PR, so refuse rather than guess.
    """
    if _git(repo, "rev-parse", "--verify", "--quiet", "HEAD^2").returncode != 0:
        raise GateError("HEAD is not a merge commit, cannot tell what the PR changes")
    # --no-renames lists both sides of a rename: moving kamp_core/x.py to
    # docs/x.py must not look like a docs-only change.
    diff = _git(repo, "diff", "--name-only", "--no-renames", "-z", "HEAD^1", "HEAD")
    if diff.returncode != 0:
        raise GateError(f"git diff failed: {diff.stderr.decode(errors='replace')}")
    return [p.decode("utf-8", "surrogateescape") for p in diff.stdout.split(b"\0") if p]


def _is_single_line_swap(
    hunks: list[str], removed: list[str], added: list[str]
) -> bool:
    """One hunk that removes exactly one line and adds exactly one."""
    return len(hunks) == 1 and len(removed) == 1 and len(added) == 1


def _first_line_number(text: str, pattern: re.Pattern[str]) -> int | None:
    for number, line in enumerate(text.split("\n"), start=1):
        if pattern.match(line):
            return number
    return None


def _show(repo: Path, rev: str, path: str) -> str:
    shown = _git(repo, "show", f"{rev}:{path}")
    if shown.returncode != 0:
        raise GateError(f"git show {rev}:{path} failed")
    return shown.stdout.decode("utf-8", "replace")


def version_only_change(repo: Path, path: str) -> bool:
    """True only if the PR's whole change to ``path`` is its project version line.

    Uses the same two refs as ``changed_paths`` (HEAD^1, the base the PR merges
    into, and HEAD), so base-branch drift cannot hide an unrelated edit. Added,
    deleted or renamed files give an empty diff here and so answer False.
    """
    pattern = VERSION_LINE[path]
    diff = _git(
        repo,
        "diff",
        "-U0",
        "--no-renames",
        "--diff-filter=M",
        "HEAD^1",
        "HEAD",
        "--",
        path,
    )
    if diff.returncode != 0:
        raise GateError(f"git diff failed: {diff.stderr.decode(errors='replace')}")
    lines = diff.stdout.decode("utf-8", "replace").split("\n")
    # Everything before the first hunk is the file header (---/+++ lines).
    first = next((i for i, line in enumerate(lines) if line.startswith("@@")), None)
    if first is None:
        return False
    body = lines[first:]
    hunks = [line for line in body if line.startswith("@@")]
    removed = [line[1:] for line in body if line.startswith("-")]
    added = [line[1:] for line in body if line.startswith("+")]
    if not _is_single_line_swap(hunks, removed, added):
        return False
    if not all(pattern.match(line) for line in (*removed, *added)):
        return False
    header = _HUNK.match(hunks[0])
    if header is None:
        return False
    old_at, new_at = int(header.group(1)), int(header.group(2))
    return old_at == _first_line_number(
        _show(repo, "HEAD^1", path), pattern
    ) and new_at == _first_line_number(_show(repo, "HEAD", path), pattern)


def decide(event: str, repo: Path) -> tuple[bool, str]:
    """(run the macOS job?, why it was a fail-open decision, or "")."""
    if event == "push":
        # ci.yml triggers `push` for main only (KAMP-871). The PR run already
        # tested the merge ref, so a post-merge run only doubles the demand for
        # a scarce runner. This used to be the backstop for what a PR skipped,
        # but the skip list is docs-only, which cannot break macOS.
        return False, ""
    if event != "pull_request":
        return True, f"event {event!r} always runs the macOS job"
    try:
        paths = changed_paths(repo)
        if not paths:
            return True, ""
        # Every path must still pass is_skippable (docs, project/, markdown
        # outside scripts/ and tests/, the manifest) UNLESS it is a version
        # file whose whole diff is the one version line. The content rule can
        # only ever remove a path from the list, never make an unknown path
        # skippable, and an error in it fails open below.
        remaining = [
            p for p in paths if not (p in VERSION_LINE and version_only_change(repo, p))
        ]
        if not remaining:
            # Every changed path was a version-only bump.
            return False, ""
        return needs_macos(remaining), ""
    except Exception as exc:  # fail open: a wrong "skip" removes the gate
        return True, str(exc)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", required=True, help="github.event_name")
    args = parser.parse_args(argv)
    try:
        run, reason = decide(args.event, Path.cwd())
    except Exception as exc:  # belt and braces around decide itself
        run, reason = True, str(exc)
    if reason:
        print(f"macos_gate: {reason}", file=sys.stderr)
    print(f"macos={'true' if run else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
