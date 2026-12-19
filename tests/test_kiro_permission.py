"""Kiro's session/request_permission seen by the office gate, from payloads captured off kiro-cli 2.37.0 (tests/fixtures).

kiro-cli v3 sends only a title in `toolCall` ("Write File"); the tool, the file and the command are under `_meta.kiro`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mimions.runtimes.base import GateDecision, GateResult, TurnSpec
from mimions.runtimes.kiro_acp import _Turn

FIXTURES = Path(__file__).parent / "fixtures"


def payload(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"kiro_permission_{name}.json").read_text(encoding="utf-8"))


class RecordingGate:
    def __init__(self, decision: GateDecision = GateDecision.ALLOW) -> None:
        self.decision = decision
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def before_tool(self, tool: str, args: dict[str, Any], tool_use_id: str | None) -> GateResult:
        self.calls.append((tool, args))
        return GateResult(self.decision, "outside the workspace")

    async def after_tool(self, tool: str, args: dict[str, Any], result: Any) -> None:
        return None


async def _ignore(_kind: str, _data: dict[str, Any]) -> None:
    return None


def turn_with(gate: RecordingGate, tmp_path: Path) -> _Turn:
    spec = TurnSpec(run_id="run_k1", prompt="", cwd=tmp_path, system_prompt="", model="kiro", tools=[])
    return _Turn(["kiro-cli"], spec, gate, _ignore)


async def test_ac2_write_permission_reaches_the_gate_as_write_with_full_path(tmp_path: Path):
    gate = RecordingGate()

    await turn_with(gate, tmp_path).on_permission(payload("write"))

    assert gate.calls == [("Write", {"file_path": "C:\\ws\\proj\\hello.txt", "content": ""})]


async def test_ac2_permission_without_meta_keeps_reading_the_tool_call(tmp_path: Path):
    request = payload("write")
    del request["_meta"]
    gate = RecordingGate()

    await turn_with(gate, tmp_path).on_permission(request)

    assert gate.calls == [("Write File", {})]


async def test_ac2_unknown_tool_id_falls_back_to_the_consent_capability(tmp_path: Path):
    request = payload("write")
    request["_meta"]["kiro"]["toolId"] = "fs_write_v9"
    gate = RecordingGate()

    await turn_with(gate, tmp_path).on_permission(request)

    assert gate.calls == [("Write", {"file_path": "C:\\ws\\proj\\hello.txt", "content": ""})]


async def test_ac3_replace_permission_reaches_the_gate_as_edit_with_full_path(tmp_path: Path):
    gate = RecordingGate()

    await turn_with(gate, tmp_path).on_permission(payload("edit"))

    assert gate.calls == [("Edit", {"file_path": "C:\\ws\\proj\\a.txt", "old_string": "", "new_string": ""})]


async def test_ac3_edit_without_resource_falls_back_to_the_tool_call(tmp_path: Path):
    request = payload("edit")
    request["_meta"]["kiro"]["consent"]["resource"] = ""
    gate = RecordingGate()

    await turn_with(gate, tmp_path).on_permission(request)

    assert gate.calls == [("Replace in File", {})]


async def test_ac4_shell_permission_reaches_the_gate_as_bash_with_its_command(tmp_path: Path):
    gate = RecordingGate()

    await turn_with(gate, tmp_path).on_permission(payload("shell"))

    assert gate.calls == [("Bash", {"command": "echo ok"})]


async def test_ac4_shell_without_command_takes_it_from_the_consent_resource(tmp_path: Path):
    request = payload("shell")
    del request["_meta"]["kiro"]["command"]
    gate = RecordingGate()

    await turn_with(gate, tmp_path).on_permission(request)

    assert gate.calls == [("Bash", {"command": "echo ok"})]


@pytest.mark.parametrize(("decision", "option_id"), [(GateDecision.DENY, "reject"), (GateDecision.ALLOW, "accept")])
async def test_ac5_gate_verdict_on_a_write_picks_the_matching_option(tmp_path: Path, decision: GateDecision, option_id: str):
    gate = RecordingGate(decision)

    reply = await turn_with(gate, tmp_path).on_permission(payload("write"))

    assert reply == {"outcome": {"outcome": "selected", "optionId": option_id}}


async def test_ac6_absolute_resource_reaches_the_gate_unchanged(tmp_path: Path):
    request = payload("write")
    request["_meta"]["kiro"]["consent"]["resource"] = "C:\\other\\x.txt"
    gate = RecordingGate()

    await turn_with(gate, tmp_path).on_permission(request)

    assert gate.calls == [("Write", {"file_path": "C:\\other\\x.txt", "content": ""})]


async def test_ac6_relative_resource_without_workspace_root_stays_as_given(tmp_path: Path):
    request = payload("write")
    request["_meta"]["kiro"]["consent"]["workspaceRoot"] = ""
    gate = RecordingGate()

    await turn_with(gate, tmp_path).on_permission(request)

    assert gate.calls == [("Write", {"file_path": "hello.txt", "content": ""})]
