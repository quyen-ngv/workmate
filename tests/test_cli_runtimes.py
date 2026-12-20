"""AO-70: Codex, Gemini CLI, opencode and Qwen Code run on one ACP runtime, driven against a scripted ACP agent
(tests/fake_cli_agent.py) in place of each CLI; the router picks a CLI by the model's prefix."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import psutil
import pytest

from mimions.domain.cli_agents import CODEX, GEMINI_CLI, OPENCODE, PROFILES, QWEN_CODE, RESERVED_PREFIXES, CliProfile
from mimions.domain.run import TurnStatus
from mimions.runtimes.acp import AcpRuntime
from mimions.runtimes.base import GateDecision, GateResult, TurnSpec
from mimions.runtimes.kiro_acp import KiroAcpRuntime
from mimions.runtimes.router import RuntimeRouter
from mimions.tools.registry import BoundTool, ToolDef, schema

AGENT = [sys.executable, str(Path(__file__).parent / "fake_cli_agent.py")]
CLIS = [CODEX, GEMINI_CLI, OPENCODE, QWEN_CODE]
IDS = [p.prefix for p in CLIS]


class Gate:
    """Allows work inside the workspace, refuses writes elsewhere and every office tool when `deny_office` is set."""

    def __init__(self, workspace: Path, *, deny_office: bool = False) -> None:
        self.workspace = workspace.resolve()
        self.deny_office = deny_office
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def before_tool(self, tool: str, args: dict[str, Any], tool_use_id: str | None) -> GateResult:
        self.calls.append((tool, args))
        if self.deny_office and tool.startswith("mcp__office__"):
            return GateResult(GateDecision.DENY, "Office tool chặn trong lúc chờ duyệt")
        path = args.get("file_path")
        if tool == "Write" and path and not Path(path).resolve().is_relative_to(self.workspace):
            return GateResult(GateDecision.DENY, f"{path} is outside this ticket's workspace")
        return GateResult(GateDecision.ALLOW)

    async def after_tool(self, tool: str, args: dict[str, Any], result: Any) -> None:
        return None


class Sink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, kind: str, data: dict[str, Any]) -> None:
        self.events.append((kind, data))


def office_tool(comments: list[str]) -> BoundTool:
    async def ticket_comment(args: dict[str, Any], _ctx: Any) -> str:
        comments.append(args["body"])
        return "Comment added."

    return BoundTool(ToolDef("ticket_comment", "Add a comment", schema({"body": {"type": "string"}}), ticket_comment), ctx=None)  # type: ignore[arg-type]


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws" / "AO-7"
    ws.mkdir(parents=True)
    return ws


def spec_for(workspace: Path, prompt: str, model: str, *, comments: list[str] | None = None, resume: str | None = None, **env: str) -> TurnSpec:
    return TurnSpec(
        run_id="run_c1", prompt=prompt, cwd=workspace, system_prompt="Bạn là Minh, Developer.", model=model, tools=[],
        resume_session_id=resume, internal_tools=[office_tool(comments if comments is not None else [])],
        env={"FAKE_ACP_LOG": str(workspace / "agent_log.json"), **env},
    )  # fmt: skip


def agent_log(workspace: Path) -> dict[str, Any]:
    return json.loads((workspace / "agent_log.json").read_text(encoding="utf-8"))


async def run(profile: CliProfile, spec: TurnSpec, gate: Gate | None = None, sink: Sink | None = None):
    return await AcpRuntime(profile, command=AGENT).run_turn(spec, gate or Gate(spec.cwd), sink or Sink())


# ---- AC-1: one step on each CLI --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("profile", "asked"),
    [
        (CODEX, {"argv": ["-c", 'model="m1"'], "set_model": None}),
        (GEMINI_CLI, {"argv": ["--model", "m1"], "set_model": None}),
        (OPENCODE, {"argv": [], "set_model": "m1"}),
        (QWEN_CODE, {"argv": ["--model", "m1"], "set_model": None}),
    ],
    ids=IDS,
)
async def test_ac1_one_step_on_the_cli_completes_with_its_text_and_model(workspace: Path, profile: CliProfile, asked: dict[str, Any]) -> None:
    result = await run(profile, spec_for(workspace, "Làm AO-7", f"{profile.prefix}:m1"))

    log = agent_log(workspace)
    assert result.status == TurnStatus.COMPLETED
    assert result.text == "Xong việc từ CLI giả."
    assert {"argv": log["argv"][:2], "set_model": log.get("set_model")} == asked


async def test_ac1_a_model_with_only_the_prefix_asks_the_cli_for_no_model(workspace: Path) -> None:
    result = await run(GEMINI_CLI, spec_for(workspace, "Làm AO-7", "gemini-cli"))

    log = agent_log(workspace)
    assert result.status == TurnStatus.COMPLETED
    assert (log["argv"], log.get("set_model")) == ([], None)


async def test_ac1_a_cli_that_exits_at_start_fails_the_turn_with_its_name_and_stderr(workspace: Path) -> None:
    result = await run(QWEN_CODE, spec_for(workspace, "Làm AO-7", "qwen-code:m2", FAKE_ACP_EXIT="1"))

    assert result.status == TurnStatus.ERROR
    assert result.error == "Qwen Code: qwen exited\nfake cli: cannot start, config file is broken"


# ---- AC-2: tools go through the gate ----------------------------------------------------------------------------


@pytest.mark.parametrize("profile", CLIS, ids=IDS)
async def test_ac2_a_write_outside_the_workspace_is_refused_by_the_gate(workspace: Path, profile: CliProfile) -> None:
    gate = Gate(workspace)

    await run(profile, spec_for(workspace, "WRITE_OUTSIDE", f"{profile.prefix}:m1"), gate)

    outside = os.sep.join([str(workspace), "..", "ngoai.txt"])
    assert gate.calls == [("Write", {"file_path": outside, "content": "print('xin chao')\n"})]
    assert agent_log(workspace)["write"]["error"] == f"{outside} is outside this ticket's workspace"
    assert not (workspace.parent / "ngoai.txt").exists()


async def test_ac2_a_write_inside_the_workspace_is_allowed(workspace: Path) -> None:
    await run(OPENCODE, spec_for(workspace, "WRITE_INSIDE", "opencode:a/b"))

    assert (workspace / "src" / "app.py").read_text(encoding="utf-8") == "print('xin chao')\n"


# ---- AC-3: office tools over MCP ------------------------------------------------------------------------------


@pytest.mark.parametrize("profile", CLIS, ids=IDS)
async def test_ac3_an_office_tool_runs_through_the_gate_and_answers_the_cli(workspace: Path, profile: CliProfile) -> None:
    comments: list[str] = []
    gate = Gate(workspace)

    await run(profile, spec_for(workspace, "OFFICE_TOOL", f"{profile.prefix}:m1", comments=comments), gate)

    assert gate.calls == [("mcp__office__ticket_comment", {"body": "CLI giả báo xong"})]
    assert comments == ["CLI giả báo xong"]
    assert agent_log(workspace)["office_tool"] == {"content": [{"type": "text", "text": "Comment added."}], "isError": False}


async def test_ac3_an_office_tool_the_gate_refuses_answers_the_cli_with_the_reason(workspace: Path) -> None:
    comments: list[str] = []

    await run(CODEX, spec_for(workspace, "OFFICE_TOOL", "codex:m1", comments=comments), Gate(workspace, deny_office=True))

    called = agent_log(workspace)["office_tool"]
    assert comments == []
    assert called["isError"] is True
    assert "Office tool chặn trong lúc chờ duyệt" in called["content"][0]["text"]


# ---- AC-4: cancel ------------------------------------------------------------------------------------------------


async def wait_for(check: Any, timeout: float = 20.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not check():
        assert asyncio.get_running_loop().time() < deadline, "timed out"
        await asyncio.sleep(0.05)


def gone_within(pid: int, timeout: float) -> bool:
    try:
        proc = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return True
    _, alive = psutil.wait_procs([proc], timeout=timeout)
    return not alive


def long_started(workspace: Path) -> bool:
    path = workspace / "agent_log.json"  # read while the fake CLI may be writing it: never parsed half-written
    return path.exists() and '"long_started": true' in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("profile", CLIS, ids=IDS)
async def test_ac4_a_cancelled_turn_ends_cancelled_and_stops_the_cli(workspace: Path, profile: CliProfile) -> None:
    runtime = AcpRuntime(profile, command=AGENT)
    turn = asyncio.create_task(runtime.run_turn(spec_for(workspace, "LONG", f"{profile.prefix}:m1"), Gate(workspace), Sink()))
    await wait_for(lambda: long_started(workspace))
    pid = runtime.pid("run_c1")

    await runtime.cancel("run_c1")
    result = await asyncio.wait_for(turn, 20)

    assert result.status == TurnStatus.CANCELLED
    assert gone_within(pid, 5.0)


async def test_ac4_a_cancel_before_the_session_opens_ends_the_turn_without_a_prompt(workspace: Path) -> None:
    runtime = AcpRuntime(GEMINI_CLI, command=AGENT)
    turn = asyncio.create_task(runtime.run_turn(spec_for(workspace, "LONG", "gemini-cli:m1"), Gate(workspace), Sink()))
    await wait_for(lambda: runtime.pid("run_c1") is not None)
    pid = runtime.pid("run_c1")

    await runtime.cancel("run_c1")
    result = await asyncio.wait_for(turn, 20)

    assert result.status == TurnStatus.CANCELLED
    assert "session/prompt" not in agent_log(workspace)["methods"]
    assert gone_within(pid, 5.0)


# ---- AC-5: resume ------------------------------------------------------------------------------------------------


async def test_ac5_a_resumed_run_loads_its_session_instead_of_opening_one(workspace: Path) -> None:
    result = await run(CODEX, spec_for(workspace, "Tiếp tục", "codex:m1", resume="s-42"))

    log = agent_log(workspace)
    assert result.session_id == "s-42"
    assert log["loaded"] == "s-42"
    assert "session/new" not in log["methods"]


async def test_ac5_a_cli_without_load_session_opens_a_new_one_with_the_instructions(workspace: Path) -> None:
    await run(QWEN_CODE, spec_for(workspace, "Tiếp tục", "qwen-code:m2", resume="s-42", FAKE_ACP_LOAD="0"))

    log = agent_log(workspace)
    assert "session/load" not in log["methods"]
    assert log["first_prompt"].startswith("<office_instructions>\nBạn là Minh, Developer.")


async def test_ac5_a_session_that_fails_to_load_falls_back_to_a_new_one(workspace: Path) -> None:
    result = await run(OPENCODE, spec_for(workspace, "Tiếp tục", "opencode:a/b", resume="s-42", FAKE_ACP_LOAD="fail"))

    assert result.status == TurnStatus.COMPLETED
    assert result.session_id == "sess-1"


# ---- AC-14: a CLI that does not let the office gate its tools ------------------------------------------------------


async def test_ac14_a_cli_that_cannot_gate_tools_starts_sandboxed_and_says_so(workspace: Path) -> None:
    sink = Sink()

    await run(CODEX, spec_for(workspace, "Làm AO-7", "codex"), sink=sink)

    assert agent_log(workspace)["argv"] == ["-c", 'sandbox_mode="workspace-write"', "-c", 'approval_policy="on-request"']
    assert [d["state"] for k, d in sink.events if k == "health"] == ["tools_not_gated"]


async def test_ac14_a_cli_that_gates_tools_starts_without_sandbox_flags(workspace: Path) -> None:
    sink = Sink()

    await run(GEMINI_CLI, spec_for(workspace, "Làm AO-7", "gemini-cli"), sink=sink)

    assert agent_log(workspace)["argv"] == []
    assert [k for k, _ in sink.events if k == "health"] == []


# ---- AC-15: the model's prefix picks the runtime ------------------------------------------------------------------


class Probe:
    caps = AcpRuntime.caps

    def __init__(self, name: str) -> None:
        self.name = name
        self.seen: list[str] = []

    async def run_turn(self, spec: TurnSpec, gate: Any, sink: Any) -> str:
        self.seen.append(spec.model)
        return self.name

    async def cancel(self, run_id: str) -> None:
        return None


def router() -> RuntimeRouter:
    clis = {prefix: Probe(prefix) for prefix in ("codex", "gemini-cli", "opencode", "qwen-code")}
    return RuntimeRouter(Probe("claude"), Probe("kiro"), clis=clis)  # type: ignore[arg-type,dict-item]


@pytest.mark.parametrize(
    ("model", "runtime"),
    [("codex:m1", "codex"), ("gemini-cli", "gemini-cli"), ("opencode:a/b", "opencode"), ("qwen-code:m2", "qwen-code"), ("kiro:m3", "kiro"), ("claude-opus-5-5", "claude")],
)
async def test_ac15_the_model_prefix_picks_the_runtime(model: str, runtime: str) -> None:
    spec = TurnSpec(run_id="r", prompt="", cwd=Path("."), system_prompt="", model=model, tools=[])

    picked = await router().run_turn(spec, None, None)  # type: ignore[arg-type]

    assert picked == runtime


@pytest.mark.parametrize("model", ["codexx:m1", "gemini", "kiro-x"])
async def test_ac15_a_prefix_that_only_looks_like_a_cli_runs_on_claude(model: str) -> None:
    spec = TurnSpec(run_id="r", prompt="", cwd=Path("."), system_prompt="", model=model, tools=[])

    picked = await router().run_turn(spec, None, None)  # type: ignore[arg-type]

    assert picked == "claude"


async def test_ac16_kiro_through_the_router_runs_on_the_shared_runtime_as_before(workspace: Path) -> None:
    (workspace / "notes.md").write_text("ghi chú", encoding="utf-8")
    kiro = KiroAcpRuntime(command=[sys.executable, str(Path(__file__).parent / "fake_acp_agent.py")])
    spec = spec_for(workspace, "Làm AO-7", "kiro:claude-sonnet-4.6")

    result = await RuntimeRouter(Probe("claude"), kiro).run_turn(spec, Gate(workspace), Sink())  # type: ignore[arg-type]

    assert result.status == TurnStatus.COMPLETED
    assert (result.usage.model, result.usage.credits, result.usage.unmeasured) == ("kiro:claude-sonnet-4.6", 0.42, False)


def test_ac15_the_reserved_prefixes_are_the_cli_profiles() -> None:
    # AO-101 added copilot, goose, kimi-cli and mistral-vibe to the five of AO-70
    assert sorted(RESERVED_PREFIXES) == ["codex", "copilot", "gemini-cli", "goose", "kimi-cli", "kiro", "mistral-vibe", "opencode", "qwen-code"]
    assert set(PROFILES) == RESERVED_PREFIXES
