"""The CI workflow must not stack macOS jobs for superseded pushes (KAMP-871).

macOS runners are scarce and `sandbox-macos` is a required check, so a PR that
is pushed to three times in a row used to hold three queue slots (or runners)
at once, for results nobody reads. A workflow-level ``concurrency`` group that
cancels the older pull_request runs gives the slot back.

PyYAML is not a project dependency, so this reads the block as text. The block
is small and its shape is what matters: a group per PR, a group per commit on
push, and cancellation for pull_request events only.
"""

from __future__ import annotations

import re
from pathlib import Path

CI = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"


def _top_level_block(name: str) -> str:
    """The indented body of a top-level ``name:`` key, or "" when absent."""
    match = re.search(
        rf"^{re.escape(name)}:[ \t]*\n((?:[ \t]+.*\n|[ \t]*\n)+)", CI.read_text(), re.M
    )
    return match.group(1) if match else ""


def _concurrency_value(key: str) -> str:
    block = _top_level_block("concurrency")
    match = re.search(rf"^[ \t]+{re.escape(key)}:[ \t]*(.+?)[ \t]*$", block, re.M)
    assert match, f"ci.yml concurrency block has no {key!r}"
    return match.group(1)


def test_a_new_push_to_a_pr_cancels_the_run_it_supersedes() -> None:
    """Cancel only for pull_request events; main pushes must each finish."""
    value = _concurrency_value("cancel-in-progress")
    assert "github.event_name == 'pull_request'" in value


def test_pull_requests_share_a_group_per_pr() -> None:
    """Runs of one PR must collide, and runs of different PRs must not."""
    group = _concurrency_value("group")
    assert "github.event.pull_request.number" in group
    assert "github.workflow" in group


def test_each_push_to_main_gets_its_own_group() -> None:
    """A group per ref would let GitHub drop the pending run of a main commit.

    With cancel-in-progress false a newer pending run still replaces an older
    pending one in the same group, so two quick merges would lose the first
    merge's post-merge check. Keying on the sha keeps every one.
    """
    assert "github.sha" in _concurrency_value("group")
