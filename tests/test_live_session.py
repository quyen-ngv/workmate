"""Live chat sessions in the Claude runtime: one CLI process per chat while people talk to it, the answer streamed as
it is written, and a new process (resumed) when the turn asks for something else or the last one failed."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, StreamEvent, SystemMessage, TextBlock

from mimions.domain.run import TurnStatus
from mimions.runtimes import claude_sdk
from mimions.runtimes.base import GateDecision, GateResult, TurnSpec
from mimions.runtimes.claude_sdk import ClaudeSdkRuntime, _sdk_tool, _TurnCtx
from mimions.tools.registry import ToolError


class Gate:
    async def before_tool(self, tool: str, args: dict[str, Any], tool_use_id: str | None) -> GateResult:
        return GateResult(GateDecision.ALLOW)

    async def after_tool(self, tool: str, args: dict[str, Any], result: Any) -> None:
        return None


class FakeClient:
    """Stands in for ClaudeSDKClient: every query answers with the next scripted reply (or raises it)."""

    made: list[FakeClient] = []
    replies: list[Any] = []

    def __init__(self, options: Any) -> None:
        self.options = options
        self.prompts: list[str] = []
        self.connected = self.disconnected = False
        FakeClient.made.append(self)

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnected = True

    async def __aenter__(self) -> FakeClient:
        await self.connect()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.disconnect()

    async def query(self, prompt: str) -> None:
        self.prompts.append(prompt)
        self._reply = FakeClient.replies.pop(0)
        if isinstance(self._reply, Exception):
            raise self._reply

    async def receive_response(self):
        session = "sess-1"
        if len(self.prompts) == 1:
            yield SystemMessage("init", {"model": "claude-test", "session_id": session})
        for chunk in self._reply:
            yield StreamEvent(uuid="u", session_id=session, event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": chunk}})
        yield AssistantMessage([TextBlock("".join(self._reply))], model="claude-test")
        yield ResultMessage("success", 1, 1, False, 1, session, usage={"input_tokens": 3, "output_tokens": 2}, result="".join(self._reply))


@pytest.fixture(autouse=True)
def fake_client(monkeypatch) -> None:
    FakeClient.made, FakeClient.replies = [], []
    monkeypatch.setattr(claude_sdk, "ClaudeSDKClient", FakeClient)


def spec(prompt: str, *, run: str, live: str | None = "chat-1", system: str = "sys", model: str = "m") -> TurnSpec:
    return TurnSpec(run_id=run, prompt=prompt, cwd=Path.cwd(), system_prompt=system, model=model, tools=["Read"], live_key=live)


async def turn(runtime: ClaudeSdkRuntime, s: TurnSpec) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    events: list[tuple[str, dict[str, Any]]] = []

    async def sink(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    return await runtime.run_turn(s, Gate(), sink), events


async def test_messages_of_one_chat_go_to_one_process_and_the_answer_streams() -> None:
    runtime = ClaudeSdkRuntime()
    FakeClient.replies = [["Chào", " bạn"], ["Ừ"]]
    first, events = await turn(runtime, spec("xin chào", run="r1"))
    second, _ = await turn(runtime, spec("tiếp", run="r2"))
    assert len(FakeClient.made) == 1 and FakeClient.made[0].prompts == ["xin chào", "tiếp"] and not FakeClient.made[0].disconnected
    assert [p["text"] for k, p in events if k == "text_delta"] == ["Chào", " bạn"] and ("text", {"text": "Chào bạn", "subagent": False}) in events
    assert first.status == TurnStatus.COMPLETED and first.text == "Chào bạn" and first.session_id == "sess-1"
    assert second.text == "Ừ" and second.session_id == "sess-1"  # no init on the second query: the session is remembered
    assert FakeClient.made[0].options.include_partial_messages is True and runtime.live_keys() == ["chat-1"]
    await runtime.close()
    assert FakeClient.made[0].disconnected and runtime.live_keys() == []


async def test_another_prompt_or_model_starts_a_new_process_and_closes_the_old_one() -> None:
    runtime = ClaudeSdkRuntime()
    FakeClient.replies = [["a"], ["b"], ["c"]]
    await turn(runtime, spec("1", run="r1"))
    await turn(runtime, spec("2", run="r2", system="sys v2"))
    await turn(runtime, spec("3", run="r3", system="sys v2", model="other"))
    assert len(FakeClient.made) == 3 and [c.disconnected for c in FakeClient.made] == [True, True, False]
    await runtime.close()


async def test_chats_do_not_share_a_process_and_a_turn_without_a_key_runs_alone() -> None:
    runtime = ClaudeSdkRuntime()
    FakeClient.replies = [["a"], ["b"], ["c"]]
    await turn(runtime, spec("1", run="r1", live="chat-1"))
    await turn(runtime, spec("2", run="r2", live="chat-2"))
    await turn(runtime, spec("3", run="r3", live=None))
    assert len(FakeClient.made) == 3 and sorted(runtime.live_keys()) == ["chat-1", "chat-2"]
    assert FakeClient.made[2].disconnected and FakeClient.made[2].options.include_partial_messages is False
    await runtime.close()


async def test_a_failed_turn_closes_the_process_and_the_next_message_starts_clean() -> None:
    runtime = ClaudeSdkRuntime()
    FakeClient.replies = [["a"], RuntimeError("CLI died"), ["c"]]
    await turn(runtime, spec("1", run="r1"))
    failed, _ = await turn(runtime, spec("2", run="r2"))
    assert failed.status == TurnStatus.ERROR and "CLI died" in (failed.error or "") and runtime.live_keys() == []
    again, _ = await turn(runtime, spec("3", run="r3"))
    assert again.status == TurnStatus.COMPLETED and len(FakeClient.made) == 2 and FakeClient.made[0].disconnected
    await runtime.close()


async def test_a_quiet_chat_is_closed_after_the_idle_time() -> None:
    runtime = ClaudeSdkRuntime()
    runtime.live_idle_s = 0.05
    FakeClient.replies = [["a"]]
    await turn(runtime, spec("1", run="r1"))
    import asyncio

    for _ in range(40):
        if not runtime.live_keys():
            break
        await asyncio.sleep(0.05)
    assert runtime.live_keys() == [] and FakeClient.made[0].disconnected


class Bound:
    def __init__(self, name: str, answer: str) -> None:
        self.name, self.answer = name, answer
        self.definition = type("D", (), {"description": "d", "input_schema": {"type": "object"}})()

    async def call(self, args: dict[str, Any]) -> str:
        if self.answer == "boom":
            raise ToolError("nope")
        return self.answer


async def test_office_tools_of_a_live_process_act_for_the_running_turn() -> None:
    first, second = Bound("tickets_list", "run r1"), Bound("tickets_list", "run r2")
    ctx = _TurnCtx(Gate(), None, {"tickets_list": first})
    handler = _sdk_tool(first, ctx).handler
    assert (await handler({}))["content"][0]["text"] == "run r1"
    ctx.tools = {"tickets_list": second}  # the next turn points the live client at its own tools
    assert (await handler({}))["content"][0]["text"] == "run r2"
    ctx.tools = {"tickets_list": Bound("tickets_list", "boom")}
    assert (await handler({}))["is_error"] is True


async def test_a_stopped_turn_keeps_its_process_for_the_next_message() -> None:
    runtime = ClaudeSdkRuntime()
    FakeClient.replies = [["a"], ["b"]]
    real_receive = FakeClient.receive_response

    async def interrupted(self):
        async for msg in real_receive(self):
            if isinstance(msg, ResultMessage):
                msg = ResultMessage("error_during_execution", 1, 1, True, 1, "sess-1", terminal_reason="aborted_streaming")
            yield msg

    FakeClient.receive_response = interrupted
    try:
        stopped, _ = await turn(runtime, spec("1", run="r1"))
    finally:
        FakeClient.receive_response = real_receive
    assert stopped.status == TurnStatus.CANCELLED and runtime.live_keys() == ["chat-1"]
    again, _ = await turn(runtime, spec("2", run="r2"))
    assert again.status == TurnStatus.COMPLETED and len(FakeClient.made) == 1
    await runtime.close()
