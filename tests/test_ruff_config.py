"""The repo's ruff configuration catches what the AI review used to catch alone (AO-81)."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PRIVATE_METHOD_TWICE = '''class Executor:
    def _runtime_suffix(self) -> str:
        return "claude"

    def _runtime_suffix(self) -> str:
        return "kiro"
'''

DUMMY_LOOP_VARIABLE = '''def names(pairs: list[tuple[str, int]]) -> list[str]:
    found = []
    for name, _ in pairs:
        found.append(name)
    return found
'''


def _ruff(source: str) -> subprocess.CompletedProcess[str]:
    # A name under src/ so the run uses the repo's rules without the tests/* ignores.
    return subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--no-cache", "--output-format", "concise", "--stdin-filename", "src/minions/sample.py", "-"],
        input=source, capture_output=True, text=True, encoding="utf-8", cwd=ROOT, check=False,
    )


def test_ac1_ruff_reports_private_method_defined_twice():
    result = _ruff(PRIVATE_METHOD_TWICE)

    assert result.returncode == 1
    assert "F811 Redefinition of unused `_runtime_suffix`" in result.stdout


def test_ac1_ruff_accepts_underscore_as_dummy_loop_variable():
    result = _ruff(DUMMY_LOOP_VARIABLE)

    assert result.returncode == 0, result.stdout
