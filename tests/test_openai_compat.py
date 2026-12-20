"""AO-69: the OpenAI compatible runtime on its own. The provider is an httpx.MockTransport, the conversation is kept in
a real database, the gate is a stand-in that records each call and answers as told (the office gate is exercised in
tests/test_providers.py)."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from minions.adapters.openai_compatible import ModelInfo, OpenAICompatible, ProviderConfig
from minions.domain.run import TurnResult, TurnStatus, Usage
from minions.runtimes.base import GateDecision, GateResult, TurnSpec
from minions.runtimes.openai_compat import MCP_SKIPPED, STOPPED_CALL, OpenAICompatRuntime
from minions.runtimes.session_store import DbSessionStore
from minions.services.providers import Provider, cost
from minions.tools.registry import BoundTool, ToolDef, schema

CLOUD = "https://openrouter.example/api/v1"
LOCAL = "http://localhost:11434/v1"
TEST_KEY = "sk-test-AO69"


def tool_call(name: str, args: dict[str, Any], call_id: str = "call_1") -> dict[str, Any]:
    message = {"role": "assistant", "content": "", "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}
    return {"choices": [{"message": message}], "usage": {"prompt_tokens": 1000, "completion_tokens": 50}}


def answer(text: str = "Xong bước build.", usage: dict[str, int] | None = None) -> dict[str, Any]:
    reply: dict[str, Any] = {"choices": [{"message": {"role": "assistant", "content": text}}]}
    if usage is not None:
        reply["usage"] = usage
    return reply


class FakeProvider:
    """POST /chat/completions answers the scripted replies in order; every request is kept."""

    def __init__(self, replies: list[dict[str, Any]]) -> None:
        self.replies = replies
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json=self.replies.pop(0))

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


@dataclass
class Gate:
    """Answers `decide(tool, args)` (allow by default) and records every call it sees."""

    decide: Callable[[str, dict[str, Any]], GateResult] = lambda _tool, _args: GateResult(GateDecision.ALLOW)
    seen: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    async def before_tool(self, tool: str, args: dict[str, Any], tool_use_id: str | None) -> GateResult:
        self.seen.append((tool, args))
        return self.decide(tool, args)

    async def after_tool(self, tool: str, args: dict[str, Any], result: Any) -> str | None:
        return None


class Events:
    def __init__(self) -> None:
        self.items: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, kind: str, payload: dict[str, Any]) -> None:
        self.items.append((kind, payload))


@dataclass(frozen=True)
class Chosen:
    """The provider each turn resolves: a fresh client of the fake, as ProviderService gives one per turn."""

    fake: Any
    base_url: str = CLOUD
    info: ModelInfo = field(default_factory=ModelInfo)
    api_key: str = TEST_KEY


def provider(fake: Any, **changes: Any) -> Chosen:
    return Chosen(fake, **changes)


def runtime(db: Any, chosen: Chosen) -> OpenAICompatRuntime:
    async def resolve(_model: str) -> Provider:
        secret = {"api_key": chosen.api_key} if chosen.api_key else {}
        client = OpenAICompatible(ProviderConfig(base_url=chosen.base_url), secret, transport=httpx.MockTransport(chosen.fake))
        return Provider(id="openrouter", base_url=chosen.base_url, model="deepseek/deepseek-chat", info=chosen.info, client=client)

    return OpenAICompatRuntime(resolve, DbSessionStore(db))


def office_tool(name: str, reply: str) -> BoundTool:
    async def handler(_args: dict[str, Any], _ctx: Any) -> str:
        return reply

    definition = ToolDef(name=name, description="Đọc một ticket", input_schema=schema({"ticket": {"type": "string"}}), handler=handler, read_only=True)
    return BoundTool(definition, ctx=None)  # type: ignore[arg-type]  # the handler reads no context


def spec(workspace: Path, **changes: Any) -> TurnSpec:
    workspace.mkdir(parents=True, exist_ok=True)
    values: dict[str, Any] = {
        "run_id": "run-ao69", "prompt": "Làm bước build của AO-69", "cwd": workspace, "system_prompt": "Bạn là kỹ sư của team.",
        "model": "openrouter:deepseek/deepseek-chat", "tools": ["Read", "Write", "Edit", "Bash", "Glob", "Grep"],
    }  # fmt: skip
    return TurnSpec(**{**values, **changes})


def tool_messages(body: dict[str, Any]) -> list[str]:
    return [m["content"] for m in body["messages"] if m["role"] == "tool"]


# ---- AC-1: a tool call goes through the gate, the answer's usage is the run's -------------------------------------


async def test_ac1_unknown_tool_is_answered_without_running_and_turn_completes(db, tmp_path) -> None:
    fake = FakeProvider([tool_call("DeleteRepo", {"name": "shop"}), answer()])
    gate = Gate()

    result = await runtime(db, provider(fake)).run_turn(spec(tmp_path / "ws"), gate, Events())

    assert result.status == TurnStatus.COMPLETED
    assert gate.seen == []
    assert tool_messages(fake.bodies()[1])[0].startswith("There is no tool DeleteRepo; nothing was run.")


async def test_ac1_arguments_that_are_not_json_run_nothing(db, tmp_path) -> None:
    broken = tool_call("Write", {})
    broken["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = "{file_path: notes.txt"
    fake = FakeProvider([broken, answer()])
    gate = Gate()

    await runtime(db, provider(fake)).run_turn(spec(tmp_path / "ws"), gate, Events())

    assert (gate.seen, tool_messages(fake.bodies()[1])) == ([], ["The arguments of Write are not a JSON object; nothing was run."])


async def test_ac1_office_tool_goes_through_gate_under_its_claude_name(db, tmp_path) -> None:
    fake = FakeProvider([tool_call("mcp__office__ticket_get", {"ticket": "AO-69"}), answer()])
    gate = Gate()

    await runtime(db, provider(fake)).run_turn(spec(tmp_path / "ws", internal_tools=[office_tool("ticket_get", "AO-69: Kết nối nhiều model")]), gate, Events())

    assert (gate.seen, tool_messages(fake.bodies()[1])) == ([("mcp__office__ticket_get", {"ticket": "AO-69"})], ["AO-69: Kết nối nhiều model"])


async def test_ac1_office_tool_denied_by_gate_is_not_run(db, tmp_path) -> None:
    fake = FakeProvider([tool_call("mcp__office__ticket_get", {"ticket": "AO-12"}), answer()])
    gate = Gate(decide=lambda _t, _a: GateResult(GateDecision.DENY, "Không được đọc ticket khác."))

    await runtime(db, provider(fake)).run_turn(spec(tmp_path / "ws", internal_tools=[office_tool("ticket_get", "AO-12: bí mật")]), gate, Events())

    assert tool_messages(fake.bodies()[1]) == ["Không được đọc ticket khác."]


async def test_ac1_answer_usage_is_the_turn_usage_and_priced(db, tmp_path) -> None:
    fake = FakeProvider([answer(usage={"prompt_tokens": 1200, "completion_tokens": 300})])

    result = await runtime(db, provider(fake, info=ModelInfo(input_price=3.0, output_price=15.0))).run_turn(spec(tmp_path / "ws"), Gate(), Events())

    assert (result.usage.input_tokens, result.usage.output_tokens, result.cost_usd, result.context_tokens) == (1200, 300, 0.0081, 1200)


# ---- AC-2: a local server without a key gets no Authorization header ----------------------------------------------


async def test_ac2_local_provider_without_key_sends_no_authorization_header(db, tmp_path) -> None:
    fake = FakeProvider([answer(usage={"prompt_tokens": 900, "completion_tokens": 40})])

    await runtime(db, provider(fake, base_url=LOCAL, api_key="")).run_turn(spec(tmp_path / "ws"), Gate(), Events())

    assert "authorization" not in fake.requests[0].headers


async def test_ac2_provider_with_key_sends_it_as_bearer_header(db, tmp_path) -> None:
    fake = FakeProvider([answer(usage={"prompt_tokens": 900, "completion_tokens": 40})])

    await runtime(db, provider(fake)).run_turn(spec(tmp_path / "ws"), Gate(), Events())

    assert fake.requests[0].headers["authorization"] == f"Bearer {TEST_KEY}"


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [("http://localhost:11434/v1", 0.0), ("http://127.0.0.1:1234/v1", 0.0), ("http://[::1]:8000/v1", 0.0), ("https://api.example.com/v1", None)],
)
def test_ac2_cost_without_price_is_zero_only_on_this_machine(base_url: str, expected: float | None) -> None:
    assert cost(Usage(input_tokens=1200, output_tokens=300), ModelInfo(), base_url) == expected


# ---- AC-8: no usage from the provider → not measured, not 0 -------------------------------------------------------


async def test_ac8_answer_without_usage_marks_tokens_unmeasured(db, tmp_path) -> None:
    fake = FakeProvider([answer(usage=None)])

    result = await runtime(db, provider(fake, info=ModelInfo(input_price=0.27, output_price=1.1))).run_turn(spec(tmp_path / "ws"), Gate(), Events())

    assert (result.usage.unmeasured, result.usage.cost_unmeasured) == (True, True)


@pytest.mark.parametrize(
    ("usage", "info", "expected"),
    [
        (Usage(input_tokens=1200, output_tokens=300), ModelInfo(input_price=3.0, output_price=15.0), 0.0081),
        (Usage(input_tokens=1200, output_tokens=300), ModelInfo(), None),
        (Usage(unmeasured=True), ModelInfo(input_price=3.0, output_price=15.0), None),
    ],
)
def test_ac8_cost_of_cloud_model_by_usage_and_price(usage: Usage, info: ModelInfo, expected: float | None) -> None:
    assert cost(usage, info, CLOUD) == expected


# ---- AC-11: a cancelled turn stops at once and sends nothing more ---------------------------------------------------


async def test_ac11_cancel_while_waiting_for_model_ends_cancelled(db, tmp_path) -> None:
    asked = asyncio.Event()
    requests: list[httpx.Request] = []

    async def slow(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        asked.set()
        await asyncio.sleep(60)
        return httpx.Response(200, json=answer())

    turns = runtime(db, provider(slow))
    task = asyncio.create_task(turns.run_turn(spec(tmp_path / "ws"), Gate(), Events()))
    await asyncio.wait_for(asked.wait(), 10)

    await turns.cancel("run-ao69")
    result = await asyncio.wait_for(task, 10)

    assert (result.status, len(requests)) == (TurnStatus.CANCELLED, 1)


async def test_ac11_cancel_while_bash_runs_stops_it_and_calls_no_more_tools(db, tmp_path) -> None:
    command = f'"{sys.executable}" -c "import time; time.sleep(60)"'
    fake = FakeProvider([tool_call("Bash", {"command": command}), answer()])
    events = Events()
    turns = runtime(db, provider(fake))
    task = asyncio.create_task(turns.run_turn(spec(tmp_path / "ws"), Gate(), events))
    for _ in range(200):
        if any(kind == "tool_use" for kind, _ in events.items):
            break
        await asyncio.sleep(0.05)

    await turns.cancel("run-ao69")
    result: TurnResult = await asyncio.wait_for(task, 10)

    assert (result.status, len(fake.requests)) == (TurnStatus.CANCELLED, 1)


async def test_ac11_command_cut_by_cancel_is_not_run_again_on_resume(db, tmp_path) -> None:
    command = f'"{sys.executable}" -c "import time; time.sleep(60)"'
    fake = FakeProvider([tool_call("Bash", {"command": command}), answer()])
    events, gate = Events(), Gate()
    turns = runtime(db, provider(fake))
    task = asyncio.create_task(turns.run_turn(spec(tmp_path / "ws"), gate, events))
    for _ in range(200):
        if any(kind == "tool_use" for kind, _ in events.items):
            break
        await asyncio.sleep(0.05)
    await turns.cancel("run-ao69")
    cancelled = await asyncio.wait_for(task, 10)

    await turns.run_turn(spec(tmp_path / "ws", prompt="Làm tiếp.", resume_session_id=cancelled.session_id), gate, Events())

    assert ([tool for tool, _ in gate.seen], tool_messages(fake.bodies()[1])) == (["Bash"], [STOPPED_CALL])


# ---- AC-12: what the gate refuses does not run, and the model is told why -----------------------------------------


async def test_ac12_denied_rm_rf_leaves_folder_and_model_gets_reason(db, tmp_path) -> None:
    workspace = tmp_path / "ws"
    (workspace / "build").mkdir(parents=True)
    fake = FakeProvider([tool_call("Bash", {"command": "rm -rf build"}), answer()])
    gate = Gate(decide=lambda _t, args: GateResult(GateDecision.DENY, "Team rule R-9 forbids rm -rf.") if "rm -rf" in args.get("command", "") else GateResult(GateDecision.ALLOW))

    await runtime(db, provider(fake)).run_turn(spec(workspace), gate, Events())

    assert ((workspace / "build").is_dir(), tool_messages(fake.bodies()[1])) == (True, ["Team rule R-9 forbids rm -rf."])


async def test_ac12_allowed_bash_returns_its_output(db, tmp_path) -> None:
    fake = FakeProvider([tool_call("Bash", {"command": "echo ok"}), answer()])

    await runtime(db, provider(fake)).run_turn(spec(tmp_path / "ws"), Gate(), Events())

    assert tool_messages(fake.bodies()[1]) == ["ok\n(exit code 0)"]


async def test_ac12_gate_sees_the_absolute_path_the_tool_writes(db, tmp_path) -> None:
    workspace = tmp_path / "ws"
    fake = FakeProvider([tool_call("Write", {"file_path": "docs/notes.md", "content": "AO-69"}), answer()])
    gate = Gate()

    await runtime(db, provider(fake)).run_turn(spec(workspace), gate, Events())

    assert (gate.seen, (workspace / "docs" / "notes.md").read_text(encoding="utf-8")) == (
        [("Write", {"file_path": str((workspace / "docs" / "notes.md").resolve()), "content": "AO-69"})], "AO-69"
    )


@pytest.mark.parametrize("tool", ["Write", "Edit"])
async def test_ac12_write_outside_workspace_is_refused_even_when_gate_allows(db, tmp_path, tool: str) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("giữ nguyên", encoding="utf-8")
    args = {"file_path": "../outside.txt", "content": "ghi đè"} if tool == "Write" else {"file_path": "../outside.txt", "old_string": "giữ nguyên", "new_string": "ghi đè"}
    fake = FakeProvider([tool_call(tool, args), answer()])

    await runtime(db, provider(fake)).run_turn(spec(tmp_path / "ws"), Gate(), Events())

    assert (outside.read_text(encoding="utf-8"), tool_messages(fake.bodies()[1])) == ("giữ nguyên", [f"{outside.resolve()} is outside this ticket's workspace"])


async def test_ac12_glob_pattern_climbing_out_of_workspace_is_refused(db, tmp_path) -> None:
    fake = FakeProvider([tool_call("Glob", {"pattern": "../**/*.txt"}), answer()])

    await runtime(db, provider(fake)).run_turn(spec(tmp_path / "ws"), Gate(), Events())

    assert tool_messages(fake.bodies()[1]) == ["pattern must be relative to path, without '..'"]


async def test_ac12_tool_the_turn_does_not_offer_is_not_run(db, tmp_path) -> None:
    fake = FakeProvider([tool_call("Bash", {"command": "echo ok"}), answer()])
    gate = Gate()

    await runtime(db, provider(fake)).run_turn(spec(tmp_path / "ws", tools=["Read", "Glob", "Grep"]), gate, Events())

    assert (gate.seen, tool_messages(fake.bodies()[1])[0].startswith("There is no tool Bash")) == ([], True)


# ---- AC-13: a deferred call runs after the person's decision, with the whole conversation --------------------------


async def test_ac13_resume_after_defer_sends_whole_history_and_runs_the_tool(db, tmp_path) -> None:
    workspace = tmp_path / "ws"
    fake = FakeProvider([tool_call("Write", {"file_path": "notes.md", "content": "AO-69"}, "call_w"), answer()])
    turns = runtime(db, provider(fake))
    parked = await turns.run_turn(spec(workspace), Gate(decide=lambda _t, _a: GateResult(GateDecision.DEFER)), Events())

    resumed = await turns.run_turn(spec(workspace, prompt="Người duyệt đã cho phép.", resume_session_id=parked.session_id), Gate(), Events())

    roles = [m["role"] for m in fake.bodies()[1]["messages"]]
    assert (parked.status, resumed.status, roles, (workspace / "notes.md").read_text(encoding="utf-8")) == (
        TurnStatus.DEFERRED, TurnStatus.COMPLETED, ["system", "user", "assistant", "tool", "user"], "AO-69"
    )


async def test_ac13_deferred_turn_names_the_call_waiting_for_approval(db, tmp_path) -> None:
    fake = FakeProvider([tool_call("Bash", {"command": "git push"}, "call_p")])

    parked = await runtime(db, provider(fake)).run_turn(spec(tmp_path / "ws"), Gate(decide=lambda _t, _a: GateResult(GateDecision.DEFER)), Events())

    assert (parked.deferred.tool_use_id, parked.deferred.name, parked.deferred.input) == ("call_p", "Bash", {"command": "git push"})


async def test_ac13_resume_of_unknown_session_starts_new_conversation(db, tmp_path) -> None:
    fake = FakeProvider([answer()])

    result = await runtime(db, provider(fake)).run_turn(spec(tmp_path / "ws", resume_session_id="khong-co-phien-nay"), Gate(), Events())

    assert (result.status, [m["role"] for m in fake.bodies()[0]["messages"]]) == (TurnStatus.COMPLETED, ["system", "user"])


# ---- AC-14: a team's outside MCP servers are named, the run goes on ------------------------------------------------


async def test_ac14_outside_mcp_server_gets_one_timeline_line_and_run_goes_on(db, tmp_path) -> None:
    fake = FakeProvider([answer()])
    events = Events()

    result = await runtime(db, provider(fake)).run_turn(spec(tmp_path / "ws", mcp_servers={"jira": {"type": "http", "url": "https://jira.example/mcp"}}), Gate(), events)

    assert (result.status, [p["title"] for k, p in events.items if k == "health"]) == (TurnStatus.COMPLETED, [f"{MCP_SKIPPED}: jira"])


async def test_ac14_no_outside_mcp_server_no_line(db, tmp_path) -> None:
    events = Events()

    await runtime(db, provider(FakeProvider([answer()]))).run_turn(spec(tmp_path / "ws"), Gate(), events)

    assert [k for k, _ in events.items if k == "health"] == []


# ---- AC-18: reasoning_effort only for a model declared with reasoning ----------------------------------------------


@pytest.mark.parametrize(
    ("effort", "reasoning", "expected"),
    [("high", True, "high"), ("high", False, None), ("max", True, "high"), ("xhigh", True, "high"), (None, True, None)],
)
async def test_ac18_reasoning_effort_by_effort_and_model_flag(db, tmp_path, effort: str | None, reasoning: bool, expected: str | None) -> None:
    fake = FakeProvider([answer()])

    await runtime(db, provider(fake, info=ModelInfo(reasoning=reasoning))).run_turn(spec(tmp_path / "ws", effort=effort), Gate(), Events())

    assert fake.bodies()[0].get("reasoning_effort") == expected
