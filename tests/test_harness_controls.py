"""KAMP-815: positive-control helpers (worktrees, mutants, can't-fail checks)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.harness.controls import (
    ControlMismatch,
    HarnessCannotFail,
    MutantError,
    Outcome,
    Scenario,
    ScenarioSkipped,
    StateSnapshot,
    WrongTreeError,
    assert_imported_from,
    check_controls,
    mutant,
    run_scenarios,
    worktree,
)
from scripts.harness.isolation import REPO_ROOT, ScratchLayout, harness_env


def _git(repo: Path, *args: str) -> str:
    # A throwaway repo: identity and signing are pinned so the test never
    # depends on (or prompts through) the developer's git config.
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=harness",
            "-c",
            "user.email=harness@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-C",
            str(repo),
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    (r / "mod.py").write_text("x = 1\nrestart()\nrearm()\n")
    _git(r, "add", "mod.py")
    _git(r, "commit", "-q", "-m", "one")
    (r / "mod.py").write_text("x = 2\nrestart()\nrearm()\n")
    _git(r, "commit", "-q", "-am", "two")
    return r


# ---------------------------------------------------------------- worktrees


def test_worktree_checks_out_the_ref_and_is_removed(repo: Path, tmp_path: Path) -> None:
    with worktree("HEAD~1", tmp_path / "scratch", repo=repo) as wt:
        assert (wt / "mod.py").read_text().startswith("x = 1")
        assert wt.exists()
    assert not wt.exists()
    assert str(wt) not in _git(repo, "worktree", "list")


def test_mutant_applies_exactly_one_edit(repo: Path, tmp_path: Path) -> None:
    with mutant(
        "mod.py", "rearm()\n", "", tmp_path / "scratch", ref="HEAD", repo=repo
    ) as wt:
        assert (wt / "mod.py").read_text() == "x = 2\nrestart()\n"
    assert (repo / "mod.py").read_text().endswith("rearm()\n")  # repo untouched


def test_mutant_with_no_match_raises(repo: Path, tmp_path: Path) -> None:
    with pytest.raises(MutantError, match="0 times"):
        with mutant("mod.py", "absent()", "", tmp_path / "s", repo=repo):
            pass


def test_mutant_with_two_matches_raises(repo: Path, tmp_path: Path) -> None:
    with pytest.raises(MutantError, match="2 times"):
        with mutant("mod.py", "()\n", "", tmp_path / "s", repo=repo):
            pass


# ---------------------------------------------------------------- imported tree


def test_assert_imported_from_accepts_the_tree_under_test(tmp_path: Path) -> None:
    layout = ScratchLayout(tmp_path / "run").create()
    assert_imported_from(REPO_ROOT, harness_env(layout, code_dir=REPO_ROOT))


def test_assert_imported_from_rejects_another_tree(tmp_path: Path) -> None:
    # An empty dir has no kamp_core, so Python falls through to the editable
    # install in the main checkout: exactly the silent mix-up to catch.
    other = tmp_path / "not-a-tree"
    other.mkdir()
    layout = ScratchLayout(tmp_path / "run").create()
    with pytest.raises(WrongTreeError):
        assert_imported_from(other, harness_env(layout, code_dir=other))


# ---------------------------------------------------------------- scenarios


def _ok(**_: object) -> str:
    return "fine"


def _boom(**_: object) -> str:
    raise AssertionError("expected restart")


def _skip(**_: object) -> str:
    raise ScenarioSkipped("stream unfetchable")


def test_run_scenarios_records_outcomes_and_always_tears_down() -> None:
    torn: list[str] = []
    out = run_scenarios(
        [Scenario("a", _ok), Scenario("b", _boom), Scenario("c", _skip)],
        after_each=lambda: torn.append("x"),
    )
    assert [(o.name, o.result) for o in out] == [
        ("a", "PASS"),
        ("b", "FAIL"),
        ("c", "SKIPPED"),
    ]
    assert "expected restart" in out[1].detail
    assert torn == ["x", "x", "x"]
    assert not out[2].passed  # skipped is never a pass


def test_run_scenarios_only_filter() -> None:
    out = run_scenarios([Scenario("restart", _ok), Scenario("wrap", _ok)], only="wrap")
    assert [o.name for o in out] == ["wrap"]


def _outcomes(**results: str) -> list[Outcome]:
    return [Outcome(name, result, "") for name, result in results.items()]


def test_check_controls_accepts_a_control_that_fails_as_expected() -> None:
    check_controls(
        {
            "branch": _outcomes(a="PASS", b="PASS"),
            "main": _outcomes(a="FAIL", b="PASS"),
        },
        {"branch": set(), "main": {"a"}},
    )


def test_control_that_passes_everything_cannot_fail() -> None:
    with pytest.raises(HarnessCannotFail, match="passed every scenario"):
        check_controls(
            {"branch": _outcomes(a="PASS"), "main": _outcomes(a="PASS")},
            {"branch": set(), "main": {"a"}},
        )


def test_control_that_passes_an_expected_failure_cannot_fail() -> None:
    with pytest.raises(HarnessCannotFail, match="'a'"):
        check_controls(
            {
                "branch": _outcomes(a="PASS", b="PASS"),
                "main": _outcomes(a="PASS", b="FAIL"),
            },
            {"branch": set(), "main": {"a", "b"}},
        )


def test_skipped_expected_failure_is_not_evidence() -> None:
    with pytest.raises(HarnessCannotFail, match="SKIPPED"):
        check_controls(
            {
                "branch": _outcomes(a="PASS", b="PASS"),
                "main": _outcomes(a="SKIPPED", b="FAIL"),
            },
            {"branch": set(), "main": {"a", "b"}},
        )


def test_skipped_on_the_subject_counts_as_a_failure() -> None:
    with pytest.raises(ControlMismatch, match="SKIPPED"):
        check_controls(
            {"branch": _outcomes(a="SKIPPED"), "main": _outcomes(a="FAIL")},
            {"branch": set(), "main": {"a"}},
        )


def test_control_failing_an_unexpected_scenario_is_a_mismatch() -> None:
    with pytest.raises(ControlMismatch, match="'b'"):
        check_controls(
            {
                "branch": _outcomes(a="PASS", b="PASS"),
                "main": _outcomes(a="FAIL", b="FAIL"),
            },
            {"branch": set(), "main": {"a"}},
        )


def test_no_control_at_all_cannot_fail() -> None:
    with pytest.raises(HarnessCannotFail, match="no positive control"):
        check_controls({"branch": _outcomes(a="PASS")}, {"branch": set()})


# ---------------------------------------------------------------- snapshots


def test_state_snapshot_sees_a_write(tmp_path: Path) -> None:
    f = tmp_path / "library.db"
    f.write_bytes(b"one")
    missing = tmp_path / "library.db-wal"
    before = StateSnapshot.take([f, missing])
    assert StateSnapshot.take([f, missing]).changed(before) == []
    with f.open("ab") as fh:
        fh.write(b"two")
    after = StateSnapshot.take([f, missing])
    assert after.changed(before) == [f]
    with pytest.raises(AssertionError, match="library.db"):
        after.assert_unchanged_since(before)


def test_state_snapshot_sees_a_file_appear(tmp_path: Path) -> None:
    f = tmp_path / ".token"
    before = StateSnapshot.take([f])
    f.write_text("x")
    assert StateSnapshot.take([f]).changed(before) == [f]
