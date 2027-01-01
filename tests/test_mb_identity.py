"""Kamp's one MusicBrainz identity (KAMP-861).

Every process that talks to MusicBrainz must send the same User-Agent, built
from one version source. These tests pin the version precedence, that the
identity reaches musicbrainzngs, that no other module names the contact or
sets a user agent, and that each real worker entry applies it in a fresh
interpreter (where nothing from the parent carries over).
"""

from __future__ import annotations

import importlib.metadata
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import musicbrainzngs
import pytest

from kamp_daemon import mb_identity

_REPO = Path(__file__).resolve().parent.parent


class TestKampVersion:
    def test_pyproject_wins_and_is_marked_dev(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[tool.poetry]\nversion = "9.8.7"\n')
        with (
            patch.object(mb_identity, "_PYPROJECT", pyproject),
            patch("importlib.metadata.version", return_value="1.0.0"),
        ):
            assert mb_identity.kamp_version() == "9.8.7-dev"

    def test_pep621_project_table_is_read_too(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "2.0.0"\n')
        with patch.object(mb_identity, "_PYPROJECT", pyproject):
            assert mb_identity.kamp_version() == "2.0.0-dev"

    def test_installed_metadata_when_no_pyproject(self, tmp_path: Path) -> None:
        with (
            patch.object(mb_identity, "_PYPROJECT", tmp_path / "absent.toml"),
            patch("importlib.metadata.version", return_value="3.1.4"),
        ):
            assert mb_identity.kamp_version() == "3.1.4"

    def test_unknown_when_nothing_is_installed(self, tmp_path: Path) -> None:
        # A spawn worker in a frozen build with no dist-info used to raise
        # PackageNotFoundError here and fail the whole import.
        with (
            patch.object(mb_identity, "_PYPROJECT", tmp_path / "absent.toml"),
            patch(
                "importlib.metadata.version",
                side_effect=importlib.metadata.PackageNotFoundError("kamp"),
            ),
        ):
            assert mb_identity.kamp_version() == "unknown"

    def test_a_broken_pyproject_never_raises(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("this is [not toml")
        with (
            patch.object(mb_identity, "_PYPROJECT", pyproject),
            patch("importlib.metadata.version", return_value="4.0.0"),
        ):
            assert mb_identity.kamp_version() == "4.0.0"


class TestUserAgent:
    def test_apply_sets_the_agent_musicbrainzngs_sends(self) -> None:
        saved = musicbrainzngs.musicbrainz._useragent
        try:
            musicbrainzngs.musicbrainz._useragent = ""
            mb_identity.apply_user_agent()
            assert musicbrainzngs.musicbrainz._useragent == mb_identity.user_agent()
        finally:
            musicbrainzngs.musicbrainz._useragent = saved

    def test_agent_names_app_version_and_contact(self) -> None:
        agent = mb_identity.user_agent()
        assert agent.startswith(f"kamp/{mb_identity.kamp_version()} ")
        assert mb_identity.CONTACT in agent


def _offenders(root: Path) -> list[Path]:
    """Python files under *root*, other than mb_identity.py, that name the
    contact or set a MusicBrainz user agent themselves."""
    found: list[Path] = []
    for path in sorted(root.rglob("*.py")):
        if path.name == "mb_identity.py":
            continue
        text = path.read_text(encoding="utf-8")
        if mb_identity.CONTACT in text or "set_useragent(" in text:
            found.append(path)
    return found


class TestOneIdentitySource:
    def test_no_product_module_sets_its_own_agent(self) -> None:
        offenders = [
            p for d in ("kamp_daemon", "kamp_core") for p in _offenders(_REPO / d)
        ]
        assert offenders == []

    def test_the_scan_flags_a_planted_copy(self, tmp_path: Path) -> None:
        # Positive control: without it, a scan that never matched would pass.
        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg" / "rogue.py").write_text(
            'import musicbrainzngs\nmusicbrainzngs.set_useragent("x", "1")\n'
        )
        (tmp_path / "pkg" / "contact.py").write_text(f'C = "{mb_identity.CONTACT}"\n')
        (tmp_path / "pkg" / "mb_identity.py").write_text("set_useragent(\n")
        (tmp_path / "pkg" / "notes.md").write_text("set_useragent(\n")
        assert [p.name for p in _offenders(tmp_path)] == ["contact.py", "rogue.py"]


# Fresh interpreters: spawn workers start clean, so a test that runs the
# worker in this process would see the agent pytest already set.
_PIPELINE_SHIM = """
import queue, sys
import musicbrainzngs
import kamp_daemon.pipeline_impl as impl
from kamp_daemon.config import Config
from kamp_daemon.pipeline import _pipeline_worker
seen = []
impl.run = lambda *a, **k: seen.append(musicbrainzngs.musicbrainz._useragent)
q = queue.Queue
_pipeline_worker(None, Config.__new__(Config), None, q(), q(), q())
print(seen[0] if seen else "NOT-RUN")
"""

_EXTENSION_SHIM = """
import queue
import musicbrainzngs
from kamp_daemon.ext.worker import _extension_worker
seen = []
class Probe:
    def __init__(self, ctx):
        pass
    def go(self):
        seen.append(musicbrainzngs.musicbrainz._useragent)
class Ctx:
    pending_mutations = []
q = queue.Queue
_extension_worker(Probe, "go", (), Ctx(), q(), q())
print(seen[0] if seen else "NOT-RUN")
"""


_SEEN_AGENT = "musicbrainzngs.musicbrainz._useragent"
_SEEN_MARKER = (
    "getattr(musicbrainzngs.musicbrainz._safe_read, '_kamp_logs_refusals', False)"
)


def _agent_seen_by(shim: str) -> str:
    out = subprocess.run(
        [sys.executable, "-c", shim],
        cwd=_REPO,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    # The last line, which is empty when no agent was ever set.
    return out.stdout.rstrip("\n").split("\n")[-1]


class TestWorkersApplyTheIdentity:
    @pytest.mark.parametrize(
        "shim", [_PIPELINE_SHIM, _EXTENSION_SHIM], ids=["pipeline", "extension"]
    )
    def test_real_worker_entry_sends_the_product_agent(self, shim: str) -> None:
        assert _agent_seen_by(shim) == mb_identity.user_agent()

    @pytest.mark.parametrize(
        "shim", [_PIPELINE_SHIM, _EXTENSION_SHIM], ids=["pipeline", "extension"]
    )
    def test_real_worker_entry_logs_musicbrainz_refusals(self, shim: str) -> None:
        # KAMP-892: a spawn child starts unwrapped, like it starts unnamed.
        assert _SEEN_AGENT in shim
        assert _agent_seen_by(shim.replace(_SEEN_AGENT, _SEEN_MARKER)) == "True"
