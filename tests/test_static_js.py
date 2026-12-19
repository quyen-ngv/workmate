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


def _between(text: str, start: str, end: str) -> str:
    i = text.index(start)
    return text[i : text.index(end, i)]


def test_ac10_waive_and_force_are_inline_forms_without_dialogs() -> None:
    """AO-9: "Miễn" and "Ép trạng thái" open a form on the page (a reason box, a status <select>, a send button that
    stays disabled while the reason is blank); no prompt/confirm/alert blocks the page."""
    js = (STATIC / "team" / "team.js").read_text(encoding="utf-8")
    handlers = _between(js, "if (ds.waive && key)", "if (ds.cmd && key)")
    forms = _between(js, "function checkList(", "// Acceptance criteria tagged [review]")
    for code in (handlers, forms):
        for dialog in ("prompt(", "confirm(", "alert("):
            assert dialog not in code
    assert "ds.force !== undefined" in handlers and "ds.waiveSend" in handlers and "ds.forceSend" in handlers
    assert "<select data-bypass-status>" in forms and "data-bypass-text" in forms and "send.disabled = !el.value.trim()" in forms
    assert 'text.trim() ? "" : "disabled"' in forms and 'form.text.trim() ? "" : "disabled"' in forms
    assert 'form.status === "done"' in forms  # the warning: the stages left are skipped
    assert "bypassInput(e)" in js
