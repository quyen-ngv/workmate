"""The code and the tests stay clean for ruff (AO-12)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_ac5_ruff_check_of_src_and_tests_passes() -> None:
    result = subprocess.run([sys.executable, "-m", "ruff", "check", "src", "tests"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")

    assert result.returncode == 0, result.stdout
