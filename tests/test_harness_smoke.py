"""KAMP-815: the one-command smoke check, run exactly as a developer would."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.harness.isolation import REPO_ROOT


@pytest.mark.harness
def test_smoke_command_passes(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "scripts.harness", "smoke", "--scratch", str(tmp_path)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "harness smoke: ok" in result.stdout
    assert "FAIL" not in result.stdout
