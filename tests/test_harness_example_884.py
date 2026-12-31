"""KAMP-884: the Re-check dialog Electron example's control expectations.

Written before any run, and --controls fails if a tree disagrees. These tests
pin them, and the facts they rest on, so an edit can't quietly weaken the
control. The end-to-end run itself needs 47483 free.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import pytest

from kamp_core.tag_reader import read_track_tags
from scripts.harness import ui_example
from scripts.harness.controls import ControlMismatch, Outcome
from scripts.harness.daemon import IsolatedDaemon
from scripts.harness.examples import kamp884_recheck_modal as ex
from scripts.harness.isolation import REPO_ROOT
from scripts.harness.tagcompare.evidence import _mbid


def test_check_names_are_the_drivers_unique_checks() -> None:
    assert len(ex.CHECK_NAMES) == len(set(ex.CHECK_NAMES)) == 12
    source = ex.DRIVER.read_text(encoding="utf-8")
    for name in ex.CHECK_NAMES:
        assert source.count(f"'{name}'") + source.count(f'"{name}"') == 1, name


def test_expected_failures_are_pinned() -> None:
    assert ex.EXPECTED_FAILURES == {
        "branch": set(),
        "mutant-apply-needs-changes": {ex.RECORDED},
        "mutant-promises-a-review": {ex.STAYS},
        "mutant-no-edit-mark": {ex.EDITS},
        "mutant-no-release": {ex.MATCHED},
        "mutant-no-reasons": {ex.FLAGGED},
        "mutant-no-slow-text": {ex.SLOW},
        "mutant-string-detail-only": {ex.EXPIRY},
        "mutant-countdown-open": {ex.WAITS},
        "mutant-live-album": {ex.FOLLOWED, ex.LATE_REPLY, ex.MERGE},
        "mutant-no-follow": {ex.FOLLOWED, ex.LATE_REPLY, ex.MERGE},
        "mutant-follow-too-early": {ex.MERGE},
        "mutant-late-reply-lands": {ex.LATE_REPLY},
    }
    assert set(ex.MUTANTS) == set(ex.EXPECTED_FAILURES) - {"branch"}


@pytest.mark.parametrize("label", sorted(ex.MUTANTS))
def test_each_mutant_edit_matches_exactly_once(label: str) -> None:
    path, old, new = ex.MUTANTS[label]
    assert (REPO_ROOT / path).read_text(encoding="utf-8").count(old) == 1
    assert old != new


def test_every_check_but_the_last_has_a_mutant_that_fails_it() -> None:
    # The last one asserts a count above zero and no refused connection.
    controlled = set().union(*ex.EXPECTED_FAILURES.values())
    assert controlled == set(ex.CHECK_NAMES) - {ex.STAND_IN}


def test_every_mutant_must_fail_for_its_own_reason() -> None:
    assert set(ex.REASONS) == {
        (label, name) for label, names in ex.EXPECTED_FAILURES.items() for name in names
    }
    good = {
        label: [
            Outcome(name, "FAIL", ex.REASONS.get((label, name), ""))
            for name in ex.CHECK_NAMES
        ]
        for label in ex.MUTANTS
    }
    ex.check_reasons(good)
    for label, name in ex.REASONS:
        other = {
            **good,
            label: [
                Outcome(o.name, "FAIL", "error" if o.name == name else o.detail)
                for o in good[label]
            ],
        }
        with pytest.raises(ControlMismatch):
            ex.check_reasons(other)


def test_the_files_carry_what_each_check_needs(tmp_path: Path) -> None:
    lib = ex.build_fixture(tmp_path, "branch")
    releases = ex.catalogue().releases
    for album, (spec, _) in ex.folders().items():
        files = [
            read_track_tags(p, p.name)
            for p in sorted((lib.root / ex.ARTIST / album).iterdir())
        ]
        assert len(files) == lib.albums[album] == spec.tracks
        assert {t.album for t in files} == {album}
        listed = spec not in ex.UNLISTED
        assert (_mbid(spec.release) in releases) is listed
        assert {t.release_mbid for t in files} == {
            _mbid(spec.release) if listed else ""
        }
    # A rename is one MusicBrainz would make, and only the merge's target is
    # an album the library already has.
    for after, before in ex.RENAMES.items():
        assert before in ex.folders()
        assert (after in ex.folders()) is (after == ex.MERGED.album)


def test_every_request_is_written_down_and_refused_only_while_down(
    tmp_path: Path,
) -> None:
    asked = ex.Asked(tmp_path)
    assert asked("/ws/2/release/a") == 0
    asked.down.touch()
    assert asked("/ws/2/release/b") == 503
    assert asked.log.read_text(encoding="utf-8").splitlines() == [
        "0 /ws/2/release/a",
        "503 /ws/2/release/b",
    ]


def test_the_daemon_is_pointed_at_the_loopback_cache(tmp_path: Path) -> None:
    with ex.daemon(tmp_path) as factory:
        env = factory(object(), code_dir=tmp_path)._child_env({})
    assert env["KAMP_HARNESS_MB_HOST"].startswith("127.0.0.1:")
    assert env["KAMP_HARNESS_MB_INNER_RETRIES"] == "1"


# ---------------------------------------------------------------- UiExample(daemon=)


class _Run:
    """An ElectronRun that starts nothing and remembers its daemon."""

    teardown_ok = True
    teardown: list[Any] = []
    made: list[dict[str, Any]] = []

    def __init__(self, layout: Path, **kw: Any) -> None:
        self.made.append(kw)

    def __enter__(self) -> "_Run":
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def drive(self, argv: list[str]) -> Any:
        class Result:
            def complete(self, names: Any) -> list[Outcome]:
                return [Outcome(n, "PASS", "") for n in names]

        return Result()

    def report_teardown(self) -> None:
        pass


def test_a_tree_runs_inside_its_own_daemon_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    monkeypatch.setattr(ui_example, "ElectronRun", _Run)
    monkeypatch.setattr(ui_example, "find_node", lambda: "node")
    monkeypatch.setattr(_Run, "made", [])
    events: list[Any] = []

    @contextmanager
    def daemon(tree: Path) -> Iterator[Any]:
        events.append(("open", tree))
        yield "my factory"
        events.append("closed")

    example = replace(
        ex.EXAMPLE,
        build_fixture=lambda scratch, label: ex.SyntheticLibrary(
            tmp_path / "m" / "l", "A", {}, "mp3", 1
        ),
        prepare=lambda run, label: events.append("prepared"),
        daemon=daemon,
    )
    example.run_tree("branch", tmp_path, tmp_path, build=False)
    assert events == [("open", tmp_path / "branch"), "prepared", "closed"]
    assert _Run.made[0]["daemon_factory"] == "my factory"

    default = ui_example.UiExample.__dataclass_fields__["daemon"].default
    with default(tmp_path) as factory:  # type: ignore[operator]
        assert factory is IsolatedDaemon
