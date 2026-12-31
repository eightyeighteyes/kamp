"""KAMP-855: the gate that lets `sandbox-macos` skip PRs that cannot affect it.

The gate is the only thing standing between a required check and a PR that
changes what that check tests, so these tests run the real CLI against real
`git diff` output in throwaway repositories, and exercise every way the gate
can be wrong in the dangerous direction (saying "skip" when it must run).
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

import pytest

from scripts.ci import macos_gate as gate

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "ci" / "macos_gate.py"

# The shapes a release-please bump edits (KAMP-872). Each carries version-looking
# lines in OTHER places, because the gate must tell the project version from
# a dependency's: a `version` in another table or key is a real change.
PYPROJECT_BASE = (
    "[project]\n"
    'name = "kamp"\n'
    'version = "1.0.0"\n'
    "\n"
    "[tool.poetry.dependencies]\n"
    'rumps = {version = ">=0.4", markers = "darwin"}\n'
    'python-version = "3.11"\n'
    "\n"
    "[tool.poetry.group.dev.dependencies.foo]\n"
    'version = "1"\n'
)
PACKAGE_BASE = (
    "{\n"
    '  "name": "kamp",\n'
    '  "version": "1.0.0",\n'
    '  "scripts": {\n'
    '    "test": "node --test"\n'
    "  },\n"
    '  "dependencies": {\n'
    '    "version": "1"\n'
    "  }\n"
    "}\n"
)
MANIFEST_BASE = '{\n  ".": "1.0.0"\n}\n'

# Seeded in every base commit so renames and edits have something to act on.
BASE_FILES = {
    "README.md": "readme\n",
    "kamp_core/x.py": "x = 1\n",
    "kamp_daemon/ext/sandbox/_macos.py": "m = 1\n",
    "docs/a.md": "a\n",
    "other.txt": "other\n",
    "pyproject.toml": PYPROJECT_BASE,
    "kamp_ui/package.json": PACKAGE_BASE,
    ".release-please-manifest.json": MANIFEST_BASE,
    "CHANGELOG.md": "# changelog\n",
}


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            # A throwaway repo in tmp_path, never the project's own history.
            "commit.gpgsign=false",
            *args,
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def _write(repo: Path, files: dict[str, Optional[str]]) -> None:
    for name, content in files.items():
        path = repo / name
        if content is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def build_pr_repo(
    root: Path,
    pr_changes: dict[str, Optional[str]],
    *,
    merge: bool = True,
    base_moves: Optional[dict[str, Optional[str]]] = None,
) -> Path:
    """A repo shaped like GitHub's pull_request checkout.

    With ``merge`` HEAD is a merge commit: ``HEAD^1`` is the base branch and
    ``HEAD^2`` the PR head, so ``git diff HEAD^1 HEAD`` is exactly the PR.
    """
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _write(repo, dict(BASE_FILES))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    _git(repo, "checkout", "-b", "pr")
    _write(repo, pr_changes)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "pr change", "--allow-empty")
    if not merge:
        return repo
    _git(repo, "checkout", "main")
    # The base branch moved on: HEAD^1 must not be the merge-base.
    (repo / "unrelated.txt").write_text("moved on\n")
    _write(repo, base_moves or {})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base moved")
    _git(repo, "merge", "--no-ff", "-m", "merge pr", "pr")
    return repo


def run_gate(cwd: Path, event: str = "pull_request") -> tuple[int, str, str]:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--event", event],
        cwd=cwd,
        capture_output=True,
        text=True,
    )
    return result.returncode, result.stdout.strip(), result.stderr


def decision(
    tmp_path: Path,
    pr_changes: dict[str, Optional[str]],
    event: str = "pull_request",
    base_moves: Optional[dict[str, Optional[str]]] = None,
) -> str:
    repo = build_pr_repo(tmp_path, pr_changes, base_moves=base_moves)
    code, out, err = run_gate(repo, event)
    assert code == 0, err
    return out


# --- must trigger: any of these can change what the macOS tests see ---------

MUST_TRIGGER = [
    ".github/workflows/ci.yml",
    "scripts/ci/macos_gate.py",
    "kamp_daemon/ext/sandbox/_macos.py",
    "kamp_core/library.py",
    "tests/test_extension_sandbox_macos.py",
    "poetry.lock",
    "pyproject.toml",
    "Makefile",
    "kamp.spec",
    ".githooks/pre-commit",
    "extensions/kamp-groover/index.js",
    "scripts/harness/README.md",
    "tests/fixtures/notes.md",
    "kamp_ui/package.json",
    "kamp_ui/src/renderer/src/App.tsx",
    "kamp_ui/src/shared/panelPlacement.ts",
    "kamp_ui/src/renderer/src/Other.tsx",
    "foo/bar.bin",
    "unknown.cfg",
]


@pytest.mark.parametrize("path", MUST_TRIGGER)
def test_protected_path_triggers_the_macos_job(tmp_path: Path, path: str) -> None:
    assert decision(tmp_path, {path: "changed\n"}) == "macos=true"


def test_a_mix_with_one_protected_path_triggers(tmp_path: Path) -> None:
    changes: dict[str, Optional[str]] = {"docs/new.md": "d\n", "kamp_core/y.py": "y\n"}
    assert decision(tmp_path, changes) == "macos=true"


# --- must not trigger: nothing the macOS job reads ---------------------------

MUST_NOT_TRIGGER = [
    "docs/x.md",
    "docs/spikes/img.png",
    "project/notes.txt",
    "README.md",
    "USAGE.md",
    "claude.md",
    "kamp_core/CLAUDE.md",
    ".github/CLAUDE.md",
    "extensions/kamp-groover/README.md",
]


@pytest.mark.parametrize("path", MUST_NOT_TRIGGER)
def test_documentation_only_change_skips_the_macos_job(
    tmp_path: Path, path: str
) -> None:
    assert decision(tmp_path, {path: "changed\n"}) == "macos=false"


def test_several_documentation_files_together_skip(tmp_path: Path) -> None:
    changes: dict[str, Optional[str]] = {
        "docs/x.md": "x\n",
        "README.md": "r\n",
        "project/p.txt": "p\n",
    }
    assert decision(tmp_path, changes) == "macos=false"


def test_deleting_a_documentation_file_skips(tmp_path: Path) -> None:
    assert decision(tmp_path, {"docs/a.md": None}) == "macos=false"


# --- renames: the old path counts too ----------------------------------------


def test_moving_code_into_docs_triggers(tmp_path: Path) -> None:
    repo = build_pr_repo(tmp_path, {"kamp_core/x.py": None, "docs/x.py": "x = 1\n"})
    # Positive control: plain `git diff` collapses the rename to the new path
    # alone, which is documentation, so the gate would skip without --no-renames.
    plain = _git(repo, "diff", "--name-only", "HEAD^1", "HEAD").split()
    assert plain == ["docs/x.py"]
    assert gate.needs_macos(plain) is False
    code, out, err = run_gate(repo)
    assert (code, out) == (0, "macos=true"), err


def test_moving_documentation_between_documentation_paths_skips(
    tmp_path: Path,
) -> None:
    repo = build_pr_repo(tmp_path, {"docs/a.md": None, "kamp_core/a.md": "a\n"})
    # Both the old and the new path are documentation, so the rename-aware diff
    # does not make the gate trigger needlessly.
    code, out, _ = run_gate(repo)
    assert (code, out) == (0, "macos=false")


# --- release-please bumps (KAMP-872) -----------------------------------------
#
# A release PR edits one `version` line in pyproject.toml and kamp_ui/package.json,
# plus the manifest and CHANGELOG. The two code files are read by the macOS job
# (see the read-set tests below), so they cannot be skippable by path; the gate
# skips them only when the diff is provably nothing but that one line.

BUMPED_PYPROJECT = PYPROJECT_BASE.replace('version = "1.0.0"', 'version = "1.1.0"', 1)
BUMPED_PACKAGE = PACKAGE_BASE.replace('"version": "1.0.0"', '"version": "1.1.0"', 1)
BUMPED_MANIFEST = MANIFEST_BASE.replace("1.0.0", "1.1.0")


def test_the_fixtures_really_bump_one_line() -> None:
    # Guards the replace() calls above: a no-op replace would make every
    # "skips" case below vacuous (an empty diff runs the job).
    assert BUMPED_PYPROJECT != PYPROJECT_BASE
    assert BUMPED_PACKAGE != PACKAGE_BASE
    assert BUMPED_MANIFEST != MANIFEST_BASE


@pytest.mark.parametrize(
    "changes",
    [
        {"pyproject.toml": BUMPED_PYPROJECT},
        {"kamp_ui/package.json": BUMPED_PACKAGE},
        {".release-please-manifest.json": BUMPED_MANIFEST},
        {
            "pyproject.toml": BUMPED_PYPROJECT,
            "kamp_ui/package.json": BUMPED_PACKAGE,
            ".release-please-manifest.json": BUMPED_MANIFEST,
            "CHANGELOG.md": "# changelog\n\n## 1.1.0\n",
        },
    ],
    ids=["pyproject", "package", "manifest", "full-release-pr"],
)
def test_a_version_only_bump_skips_the_macos_job(
    tmp_path: Path, changes: dict[str, Optional[str]]
) -> None:
    assert decision(tmp_path, changes) == "macos=false"


def test_a_version_bump_is_judged_against_the_base_the_pr_merges_into(
    tmp_path: Path,
) -> None:
    # The base branch edited package.json's scripts after the PR branched. The
    # gate diffs HEAD^1..HEAD (the same two refs as changed_paths), so that
    # edit is already in HEAD^1 and the PR is still the one version line.
    drifted = PACKAGE_BASE.replace("node --test", "node --test x")
    bumped = drifted.replace('"version": "1.0.0"', '"version": "1.1.0"')
    repo = build_pr_repo(
        tmp_path,
        {"kamp_ui/package.json": BUMPED_PACKAGE},
        base_moves={"kamp_ui/package.json": drifted},
    )
    # Resolve the merge by hand-checking what the merged file holds.
    assert (repo / "kamp_ui/package.json").read_text() == bumped
    code, out, err = run_gate(repo)
    assert (code, out) == (0, "macos=false"), err


def test_a_pr_that_edits_something_else_is_not_hidden_by_base_drift(
    tmp_path: Path,
) -> None:
    # The PR's own edit of the scripts block must show even though the base
    # also touched package.json: the diff is the PR's, not main's.
    edited = BUMPED_PACKAGE.replace("node --test", "node --test y")
    assert (
        decision(
            tmp_path,
            {"kamp_ui/package.json": edited},
            base_moves={"README.md": "moved\n"},
        )
        == "macos=true"
    )


def _edit(text: str, old: str, new: str) -> str:
    assert old in text, old
    return text.replace(old, new, 1)


RUNS_DESPITE_A_VERSION_BUMP: dict[str, dict[str, Optional[str]]] = {
    "package-bump-plus-scripts-edit": {
        "kamp_ui/package.json": _edit(BUMPED_PACKAGE, "node --test", "node x")
    },
    "pyproject-bump-plus-dependency-edit": {
        "pyproject.toml": _edit(BUMPED_PYPROJECT, ">=0.4", ">=0.5")
    },
    "bump-plus-code-edit": {
        "pyproject.toml": BUMPED_PYPROJECT,
        "kamp_core/y.py": "y = 1\n",
    },
    # A `version` key under another key is a dependency edit, not a release.
    "package-nested-version-key": {
        "kamp_ui/package.json": _edit(
            PACKAGE_BASE, '    "version": "1"', '    "version": "2"'
        )
    },
    "pyproject-second-top-level-version-line": {
        "pyproject.toml": _edit(PYPROJECT_BASE, 'version = "1"', 'version = "2"')
    },
    "pyproject-bump-plus-second-version-line": {
        "pyproject.toml": _edit(BUMPED_PYPROJECT, 'version = "1"', 'version = "2"')
    },
    "pyproject-inline-table-version": {
        "pyproject.toml": _edit(PYPROJECT_BASE, ">=0.4", ">=0.9")
    },
    # `python-version` ends in "version" but is not the project version.
    "pyproject-python-version-line": {
        "pyproject.toml": _edit(
            PYPROJECT_BASE, 'python-version = "3.11"', 'python-version = "3.12"'
        )
    },
    # The version line replaced by a line that is not a version line.
    "package-version-line-renamed": {
        "kamp_ui/package.json": _edit(
            PACKAGE_BASE, '"version": "1.0.0"', '"versions": "1.0.0"'
        )
    },
    # One hunk, two removed and two added lines: not "one line changed".
    "package-multi-line-change": {
        "kamp_ui/package.json": _edit(
            _edit(PACKAGE_BASE, '"version": "1.0.0"', '"version": "1.1.0"'),
            '"name": "kamp"',
            '"name": "kamp2"',
        )
    },
    # Two hunks: the version line and a distant line.
    "package-version-plus-distant-hunk": {
        "kamp_ui/package.json": _edit(
            BUMPED_PACKAGE, '    "version": "1"', '    "version": "9"'
        )
    },
    "pyproject-version-line-gains-a-line": {
        "pyproject.toml": _edit(
            BUMPED_PYPROJECT, 'version = "1.1.0"\n', 'version = "1.1.0"\nextra = 1\n'
        )
    },
    "package-version-line-deleted": {
        "kamp_ui/package.json": _edit(PACKAGE_BASE, '  "version": "1.0.0",\n', "")
    },
    "package-file-deleted": {"kamp_ui/package.json": None},
    "pyproject-file-deleted": {"pyproject.toml": None},
    "package-moved-into-docs": {
        "kamp_ui/package.json": None,
        "docs/package.json": BUMPED_PACKAGE,
    },
}


@pytest.mark.parametrize(
    "changes",
    RUNS_DESPITE_A_VERSION_BUMP.values(),
    ids=RUNS_DESPITE_A_VERSION_BUMP.keys(),
)
def test_anything_beyond_the_one_version_line_runs_the_macos_job(
    tmp_path: Path, changes: dict[str, Optional[str]]
) -> None:
    assert decision(tmp_path, changes) == "macos=true"


def test_a_crlf_rewrite_of_a_version_file_runs(tmp_path: Path) -> None:
    # A whole-file line-ending rewrite changes every line, not just the version.
    crlf = BUMPED_PACKAGE.replace("\n", "\r\n")
    assert decision(tmp_path, {"kamp_ui/package.json": crlf}) == "macos=true"


def test_an_error_reading_the_diff_fails_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = build_pr_repo(tmp_path, {"pyproject.toml": BUMPED_PYPROJECT})

    def boom(*_a: object, **_k: object) -> bool:
        raise gate.GateError("git exploded")

    monkeypatch.setattr(gate, "version_only_change", boom)
    assert gate.decide("pull_request", repo) == (True, "git exploded")


def test_needs_macos_stays_path_only() -> None:
    # The read-set invariant below asks about single paths; the content rule
    # lives in `decide`, so a bare path to a file the job reads still runs.
    assert gate.needs_macos(["pyproject.toml"]) is True
    assert gate.needs_macos(["kamp_ui/package.json"]) is True
    assert gate.needs_macos([".release-please-manifest.json"]) is False


# Positive controls: each mutation below is a plausible way to get the rule
# wrong, and must flip a case above. They are also run by hand on the script.


def test_positive_control_skipping_the_version_files_by_path_is_caught(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "version_only_change", lambda _repo, _path: True)
    changes = RUNS_DESPITE_A_VERSION_BUMP["package-bump-plus-scripts-edit"]
    repo = build_pr_repo(tmp_path, changes)
    assert gate.decide("pull_request", repo) == (False, ""), "the mutant skips it"
    # ...and the real rule does not.
    monkeypatch.undo()
    assert gate.decide("pull_request", repo) == (True, "")


def test_positive_control_not_counting_removed_and_added_lines_is_caught(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Mutant: drop the "exactly one removed + one added, one hunk" check. A bump
    # plus an edit of the second top-level `version = ` line (a dependency
    # table's) has only version-looking lines and starts at the real version
    # line, so the line rules alone would let it through.
    changes = RUNS_DESPITE_A_VERSION_BUMP["pyproject-bump-plus-second-version-line"]
    repo = build_pr_repo(tmp_path, changes)
    assert gate.decide("pull_request", repo) == (True, ""), "the real rule runs it"
    monkeypatch.setattr(gate, "_is_single_line_swap", lambda *_a: True)
    assert gate.decide("pull_request", repo) == (False, ""), "the mutant skips it"


# --- the real workflow: what sandbox-macos runs ------------------------------

CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _sandbox_macos_pytest_args() -> list[list[str]]:
    """The arguments of every `pytest` command in the sandbox-macos job."""
    lines = CI_YML.read_text(encoding="utf-8").splitlines()
    start = lines.index("  sandbox-macos:")
    block: list[str] = []
    for line in lines[start + 1 :]:
        if line.startswith("  ") and not line.startswith("   "):
            break
        block.append(line)
    out: list[list[str]] = []
    for line in block:
        if "run:" in line and "pytest" in line:
            out.append(line.split("pytest", 1)[1].split())
    return out


def _pinned_node_ids() -> list[str]:
    return [arg for args in _sandbox_macos_pytest_args() for arg in args if "::" in arg]


def test_the_real_sandbox_macos_step_list_matches_the_tests_the_scan_reads() -> None:
    # MACOS_JOB_TESTS is what the read-set scan derives the skip list from; if
    # a step adds a test file the scan does not know, a file it reads could
    # become skippable.
    named = {
        arg.split("::", 1)[0]
        for args in _sandbox_macos_pytest_args()
        for arg in args
        if arg.startswith("tests/")
    }
    assert named, "the job runs pytest on named files"
    assert named <= {p.relative_to(REPO_ROOT).as_posix() for p in MACOS_JOB_TESTS}


def test_every_pinned_node_id_exists() -> None:
    # A renamed test must fail here, not become "0 tests deselected, green".
    ids = _pinned_node_ids()
    assert ids, "the harness step pins node ids"
    for node_id in ids:
        file_name, test_name = node_id.split("::", 1)
        source = (REPO_ROOT / file_name).read_text(encoding="utf-8")
        assert re.search(rf"^def {re.escape(test_name)}\(", source, re.M), node_id


def test_the_pinned_harness_step_keeps_the_macos_only_coverage() -> None:
    # Only macOS can show the keychain block doing anything: on Linux
    # macos_keychain never loads, so `_mac_kc is None` is trivially true. The
    # two probe tests and the darwin control are the macOS-meaningful ones.
    assert set(_pinned_node_ids()) >= {
        "tests/test_harness_site.py::test_keychain_modules_are_unreachable_under_the_harness",
        "tests/test_harness_site.py::test_direct_keychain_import_raises_under_the_harness",
        "tests/test_harness_site.py::test_darwin_control_keychain_loads_without_the_harness",
    }


def test_sandbox_macos_keeps_its_job_id_and_has_no_name() -> None:
    # The required check is matched by job id (KAMP-855); a `name:` or rename
    # would leave the ruleset waiting on a check that never reports.
    text = CI_YML.read_text(encoding="utf-8").splitlines()
    start = text.index("  sandbox-macos:")
    assert not text[start + 1].strip().startswith("name:")


# --- fail open: when in doubt, run the job -----------------------------------


def test_empty_diff_runs_the_job(tmp_path: Path) -> None:
    repo = build_pr_repo(tmp_path, {})
    code, out, _ = run_gate(repo)
    assert (code, out) == (0, "macos=true")


@pytest.mark.parametrize("event", ["workflow_dispatch", "schedule", ""])
def test_any_unknown_event_runs_the_job(tmp_path: Path, event: str) -> None:
    # A docs-only diff, so only the event can explain "true".
    assert decision(tmp_path, {"docs/x.md": "x\n"}, event=event) == "macos=true"


def test_a_push_to_main_skips_the_job_whatever_it_changed(tmp_path: Path) -> None:
    # KAMP-871: the PR run already tested the merge ref, so a post-merge run
    # only doubles the demand for a scarce runner. A macOS-relevant diff, so
    # only the event can explain "false".
    changes: dict[str, Optional[str]] = {"kamp_core/library.py": "x = 1\n"}
    assert decision(tmp_path, changes, event="push") == "macos=false"


def test_outside_a_git_repo_runs_the_job(tmp_path: Path) -> None:
    code, out, err = run_gate(tmp_path)
    assert (code, out) == (0, "macos=true")
    assert err.strip(), "the reason for failing open goes to stderr"


def test_a_non_merge_head_runs_the_job(tmp_path: Path) -> None:
    # A plain checkout of the PR head: HEAD^1 exists, HEAD^2 does not, so the
    # diff would compare the PR head with its own parent, not with the base.
    repo = build_pr_repo(tmp_path, {"docs/x.md": "x\n"}, merge=False)
    code, out, err = run_gate(repo)
    assert (code, out) == (0, "macos=true")
    assert "merge" in err


def test_a_root_commit_runs_the_job(tmp_path: Path) -> None:
    repo = tmp_path / "root"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "README.md").write_text("r\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "root")
    code, out, _ = run_gate(repo)
    assert (code, out) == (0, "macos=true")


def test_a_failing_diff_runs_the_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_repo: Path) -> list[str]:
        raise RuntimeError("diff exploded")

    monkeypatch.setattr(gate, "changed_paths", boom)
    assert gate.decide("pull_request", tmp_path) == (True, "diff exploded")


def test_main_fails_open_on_an_unexpected_exception(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(_event: str, _repo: Path) -> tuple[bool, str]:
        raise ValueError("unexpected")

    monkeypatch.setattr(gate, "decide", boom)
    assert gate.main(["--event", "pull_request"]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "macos=true"
    assert "unexpected" in captured.err


def test_an_empty_path_list_needs_macos() -> None:
    assert gate.needs_macos([]) is True


# --- positive control: the tests above can fail ------------------------------


def test_positive_control_a_too_wide_skip_list_is_caught(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Widening the skip list to cover kamp_daemon must flip a must-trigger case.

    This is the mutation run by hand on the real script (add `kamp_daemon/` to
    SKIP_PREFIXES and `test_protected_path_triggers_the_macos_job` goes red);
    here it is pinned so the control cannot rot.
    """
    protected = "kamp_daemon/ext/sandbox/_macos.py"
    assert gate.needs_macos([protected]) is True
    monkeypatch.setattr(gate, "SKIP_PREFIXES", (*gate.SKIP_PREFIXES, "kamp_daemon/"))
    assert gate.needs_macos([protected]) is False


# --- fixture sanity: derive what the macOS job reads from the tests ----------

# The files `sandbox-macos` runs (see .github/workflows/ci.yml). KAMP-872
# narrowed its harness step to three tests in test_harness_site.py, but the
# scan deliberately keeps every test_harness_*.py: the sentinels below
# (App.tsx, panelPlacement.ts, electron.test.mjs) are read only by the other
# harness tests, so shrinking the set drops them, and a superset only makes
# the gate more careful. A test below checks the real step list is inside it.
MACOS_JOB_TESTS = [
    REPO_ROOT / "tests" / "test_extension_sandbox_macos.py",
    REPO_ROOT / "tests" / "test_extension_sandbox_common.py",
    *sorted((REPO_ROOT / "tests").glob("test_harness_*.py")),
]


def _flatten_div(node: ast.expr) -> Optional[list[str]]:
    """`REPO_ROOT / "a" / "b"` -> ["a", "b"]; None for anything else."""
    parts: list[str] = []
    while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        if not (
            isinstance(node.right, ast.Constant) and isinstance(node.right.value, str)
        ):
            return None
        parts.append(node.right.value)
        node = node.left
    if isinstance(node, ast.Name) and node.id == "REPO_ROOT" and parts:
        return list(reversed(parts))
    return None


_QUOTED = re.compile(r"""(["'])([^"'\n\\]{1,200})\1""")
_ROOT_CHAIN = re.compile(r"""REPO_ROOT((?:\s*/\s*(["'])[^"'\n\\]+\2)+)""")


def _text_candidates(source: str) -> list[str]:
    """Path candidates by text alone, for source `ast` cannot parse.

    Generous on purpose: every short quoted literal, and every `REPO_ROOT / ...`
    chain joined. Extra candidates only matter if they are real repo files, in
    which case reading more is the safe direction.
    """
    found = [m.group(2) for m in _QUOTED.finditer(source)]
    for chain in _ROOT_CHAIN.finditer(source):
        parts = [m.group(2) for m in _QUOTED.finditer(chain.group(1))]
        found.append("/".join(parts))
    return found


def _ast_candidates(tree: ast.AST) -> list[str]:
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.append(node.value)
        chain = _flatten_div(node) if isinstance(node, ast.BinOp) else None
        if chain:
            out.append("/".join(chain))
    return out


def _assert_sentinels(read: set[str], sentinels: tuple[str, ...]) -> None:
    for sentinel in sentinels:
        assert sentinel in read, sentinel


def files_read_by_the_macos_job(sources: Optional[list[Path]] = None) -> set[str]:
    """Repo files named by the macOS tests and by the harness they import.

    Static and deliberately generous: every string constant that is an existing
    repo file counts (this is how `MUTANT_FILE = "kamp_ui/src/..."` and the
    mutant tables in the examples are found), as is every `REPO_ROOT / ...`
    chain. Over-reading only makes the gate more careful; under-reading is the
    risk, hence the sentinels in the test below.

    A file `ast` cannot parse (CI's 3.11 rejects 3.12+ syntax such as PEP 701
    f-strings) is scanned as text instead, never skipped: a skipped file would
    read nothing and let its paths become skippable.
    """
    if sources is None:
        # scripts/ci/ is the gate and its watchdog: they only NAME the files
        # they skip (macos_gate.py lists the manifest), they never read them,
        # and nothing the macOS job runs imports them.
        ci_dir = REPO_ROOT / "scripts" / "ci"
        sources = [
            *MACOS_JOB_TESTS,
            *sorted(
                p
                for p in (REPO_ROOT / "scripts").rglob("*.py")
                if ci_dir not in p.parents
            ),
        ]
    found: set[str] = set()
    for source in sources:
        text = source.read_text(encoding="utf-8")
        try:
            candidates = _ast_candidates(ast.parse(text))
        except SyntaxError:
            candidates = _text_candidates(text)
        for candidate in candidates:
            # A trailing dot is prose, not a file name: Windows ignores it in
            # `is_file()`, so "docs/x.md." in a message would count as a read.
            if "\n" in candidate or len(candidate) > 200 or candidate.endswith("."):
                continue
            path = REPO_ROOT / candidate
            try:
                if path.is_file():
                    found.add(path.relative_to(REPO_ROOT).as_posix())
            except (OSError, ValueError):
                continue
    return found


# PEP 701 (3.12+): a backslash inside an f-string expression. CI runs 3.11,
# where `ast.parse` rejects this; the 3.13 dev venv accepts it. The scan must
# still find the paths in such a file, so it falls back to a text scan.
PEP701_SNIPPET = (
    'NAME = "x"\n'
    "line = f\"{NAME.replace('a', '\\n')}\"\n"
    'MUTANT_FILE = "kamp_core/server.py"\n'
    'TARGET = REPO_ROOT / "kamp_ui" / "package.json"\n'
)


def _unparseable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make `ast.parse` fail the way 3.11 does on PEP 701 source."""

    def boom(*_a: object, **_k: object) -> ast.Module:
        raise SyntaxError("f-string expression part cannot include a backslash")

    monkeypatch.setattr(ast, "parse", boom)


def test_the_text_scan_finds_paths_without_parsing() -> None:
    # Independent of the interpreter: the fallback never calls ast.
    found = _text_candidates(PEP701_SNIPPET)
    assert "kamp_core/server.py" in found
    assert "kamp_ui/package.json" in found


def test_an_unparseable_file_still_contributes_its_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "reader.py"
    src.write_text(PEP701_SNIPPET, encoding="utf-8")
    _unparseable(monkeypatch)
    assert {"kamp_core/server.py", "kamp_ui/package.json"} <= (
        files_read_by_the_macos_job([src])
    )


def test_positive_control_treating_unparseable_as_empty_is_caught(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skipping a file `ast` rejects would read nothing and fail the sentinels."""
    src = tmp_path / "reader.py"
    src.write_text(PEP701_SNIPPET, encoding="utf-8")
    _unparseable(monkeypatch)
    monkeypatch.setattr(sys.modules[__name__], "_text_candidates", lambda _t: [])
    with pytest.raises(AssertionError):
        _assert_sentinels(files_read_by_the_macos_job([src]), ("kamp_core/server.py",))


def test_a_trailing_dot_is_not_a_file_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A message ending "docs/x.md." is prose, not a read.

    Windows ignores a trailing dot in a file name, so `is_file()` finds the real
    file there (and not on Linux): CI's python-windows job reported
    `docs/discovery-recon.md.` as read, from a message string in a script.
    """
    src = tmp_path / "reader.py"
    src.write_text('MSG = "README.md."\nOK = "README.md"\n', encoding="utf-8")
    real_is_file = Path.is_file

    def windows_is_file(self: Path) -> bool:
        return real_is_file(Path(str(self).rstrip(".")))

    monkeypatch.setattr(Path, "is_file", windows_is_file)
    read = files_read_by_the_macos_job([src])
    assert "README.md" in read
    assert not [p for p in read if p.endswith(".")]


def test_the_read_set_scan_is_not_vacuous() -> None:
    read = files_read_by_the_macos_job()
    # One from each kind of reader: a plain REPO_ROOT / "a/b" read, a
    # MUTANT_FILE constant, a nested `REPO_ROOT / "kamp_ui" / "package.json"`.
    for sentinel in (
        "kamp_ui/src/renderer/src/App.tsx",
        "kamp_ui/src/shared/panelPlacement.ts",
        "kamp_ui/package.json",
        "kamp_core/server.py",
        "scripts/harness/electron.test.mjs",
    ):
        assert sentinel in read, sentinel


def test_nothing_the_macos_job_reads_can_be_skipped() -> None:
    skippable = sorted(
        p for p in files_read_by_the_macos_job() if not gate.needs_macos([p])
    )
    assert skippable == [], (
        "the gate would skip a PR that changes a file the macOS job reads: "
        f"{skippable}. Narrow the skip list in scripts/ci/macos_gate.py."
    )
