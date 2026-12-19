"""The web page's scripts are ES modules: a syntax error there leaves the whole page empty, and the tests of the API
never see it. Each script is checked the way the browser loads it."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "src" / "mimions" / "web" / "static"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("script", sorted(STATIC.rglob("*.js")), ids=lambda p: p.relative_to(STATIC).as_posix())
def test_the_script_parses_as_a_module(script: Path, tmp_path: Path) -> None:
    copy = tmp_path / (script.stem + ".mjs")  # .mjs: node checks it as a module, as <script type="module"> loads it
    copy.write_bytes(script.read_bytes())
    done = subprocess.run(["node", "--check", str(copy)], capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0, done.stderr
