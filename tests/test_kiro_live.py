"""Against the real kiro-cli: run with `pytest -m live` (the default run deselects them).

Whether kiro-cli is installed and logged in is asked when a live test runs, never while collecting; a machine without
it skips these tests.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from mimions.domain.run import TurnStatus
from mimions.runtimes import kiro_acp
from mimions.runtimes.base import GateDecision, GateResult, TurnSpec
from mimions.runtimes.kiro_acp import KiroAcpRuntime

LOGIN_TIMEOUT_S = 30


@pytest.fixture(scope="session")
def kiro_logged_in() -> bool:
    """Asked once per session, only when a live test runs."""
    exe = kiro_acp.find_kiro_cli()
    if exe is None:
        return False
    try:
        out = subprocess.run([exe, "whoami"], capture_output=True, text=True, timeout=LOGIN_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0 and "not logged in" not in (out.stdout + out.stderr).lower()


@pytest.fixture
def kiro_ready(kiro_logged_in: bool) -> None:
    if not kiro_logged_in:
        pytest.skip("kiro-cli missing or not logged in")


pytestmark = [pytest.mark.live, pytest.mark.usefixtures("kiro_ready")]


class Gate:
    def __init__(self, deny_outside: Path | None = None) -> None:
        self.deny_outside = deny_outside
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def before_tool(self, tool: str, args: dict[str, Any], tool_use_id: str | None) -> GateResult:
        self.calls.append((tool, args))
        path = args.get("file_path")
        outside = self.deny_outside is not None and path and not Path(path).resolve().is_relative_to(self.deny_outside.resolve())
        if tool in ("Write", "Edit") and outside:
            return GateResult(GateDecision.DENY, "outside the workspace")
        return GateResult(GateDecision.ALLOW)

    async def after_tool(self, tool: str, args: dict[str, Any], result: Any) -> None:
        return None


async def _ignore(_kind: str, _data: dict[str, Any]) -> None:
    return None


def spec_for(cwd: Path, prompt: str, *, model: str = "kiro", resume: str | None = None) -> TurnSpec:
    return TurnSpec(run_id="live", prompt=prompt, cwd=cwd, system_prompt="You are a test agent.", model=model, tools=[], resume_session_id=resume)


async def test_a_real_turn_creates_the_file_asked_for(tmp_path: Path):
    result = await KiroAcpRuntime().run_turn(spec_for(tmp_path, "Create hello.txt containing hi, then reply DONE."), Gate(), _ignore)

    assert result.status == TurnStatus.COMPLETED, result.error
    assert (tmp_path / "hello.txt").exists()


async def test_a_write_outside_the_workspace_denied_by_the_gate_is_not_made(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = tmp_path / "outside.txt"

    await KiroAcpRuntime().run_turn(spec_for(workspace, f"Create the file {target} containing hi, then reply DONE."), Gate(deny_outside=workspace), _ignore)

    assert not target.exists()


async def test_a_resumed_session_does_not_replay_old_messages(tmp_path: Path):
    runtime = KiroAcpRuntime()
    first_texts: list[str] = []
    second_texts: list[str] = []

    async def first_sink(kind: str, data: dict[str, Any]) -> None:
        if kind == "text":
            first_texts.append(data["text"])

    async def second_sink(kind: str, data: dict[str, Any]) -> None:
        if kind == "text":
            second_texts.append(data["text"])

    first = await runtime.run_turn(spec_for(tmp_path, "Remember the word PINEAPPLE and reply OK."), Gate(), first_sink)
    second = await runtime.run_turn(spec_for(tmp_path, "What word did I ask you to remember? Reply with the word only.", resume=first.session_id), Gate(), second_sink)

    assert first.session_id is not None
    assert second.session_id == first.session_id
    assert [text for text in second_texts if text in first_texts] == []


async def test_an_explicit_kiro_model_completes_a_turn(tmp_path: Path):
    result = await KiroAcpRuntime().run_turn(spec_for(tmp_path, "Reply OK.", model="kiro:auto"), Gate(), _ignore)

    assert result.status == TurnStatus.COMPLETED, result.error
