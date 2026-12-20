"""Model providers over the OpenAI Chat Completions API as an actor runtime (AO-69), in this process.

The office runs the agent loop itself: POST /chat/completions with the tools, run the tool calls of the answer, send the
results back, until the model answers without a tool call. Every tool call passes the run's gate exactly like with
Claude: the coding tools (runtimes/openai_tools.py) under Claude's names, the office tools as `mcp__office__<tool>`.
A name the turn does not offer, or arguments that are not JSON, run nothing and the model is told so.

The conversation is kept in `session_entries` under the turn's session id (one entry per message), so a turn resumes it
after a restart. A tool call the gate defers ends the turn DEFERRED with that call still unanswered; the next turn of
the session runs the unanswered calls first (the gate then finds the person's decision), then goes on.

The API key stays inside the provider's client (adapters/openai_compatible.py), read from the secret file when the turn
starts: it is never part of a message, an event or an error. A team's outside MCP servers are not attached (Q4).
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from minions.domain.run import DeferredTool, TurnResult, TurnStatus, Usage
from minions.ports.connection import ConnectorError
from minions.services.providers import Provider, cost
from minions.tools.registry import ToolError

from .base import EventSink, GateDecision, RuntimeCaps, ToolGate, TurnSpec
from .office_mcp import SERVER_NAME, ToolServer
from .openai_tools import CodingTools
from .session_store import DbSessionStore

log = logging.getLogger(__name__)

OFFICE_PREFIX = f"mcp__{SERVER_NAME}__"
MCP_SKIPPED = "MCP server ngoài chưa dùng được với runtime này"
STOPPED_CALL = "The run was stopped before this call finished; it was not run again. Decide again whether it is still needed."
# the office's effort levels → `reasoning_effort`, sent only to a model declared with reasoning
REASONING_EFFORT = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}
# words engine/failures.py classifies an error by: a refused key waits for a sign-in, a 5xx or a broken road for the network
ERROR_WORDS = {"auth": "invalid api key", "forbidden": "invalid api key", "rate_limited": "rate limited", "network": "network error"}
SHOWN_RESULT_CHARS = 400
THINKING_CHARS = 6000

Resolve = Callable[[str], Awaitable[Provider]]


class OpenAICompatRuntime:
    name = "openai_compatible"
    caps = RuntimeCaps(resume=True, defer=True, custom_system_prompt=True)

    def __init__(self, resolve: Resolve, sessions: DbSessionStore) -> None:
        self.resolve = resolve  # services/providers.py ProviderService.resolve
        self.sessions = sessions
        self._turns: dict[str, tuple[_Turn, asyncio.Task[TurnResult]]] = {}

    async def run_turn(self, spec: TurnSpec, gate: ToolGate, sink: EventSink) -> TurnResult:
        turn = _Turn(spec, gate, sink, self.sessions)
        task = asyncio.create_task(turn.run(self.resolve))
        self._turns[spec.run_id] = (turn, task)
        try:
            result = await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if not turn.stopped or (current is not None and current.cancelling()):
                raise  # the caller itself was cancelled
            result = turn.result(TurnStatus.CANCELLED)
        finally:
            self._turns.pop(spec.run_id, None)
        if result.status != TurnStatus.DEFERRED:
            await turn.close_open_calls()  # only a deferred call waits for the next turn of the session
        return result

    async def cancel(self, run_id: str) -> None:
        """Stop the turn now: the request waiting for the model and a running command end, nothing runs after."""
        found = self._turns.get(run_id)
        if found is not None:
            turn, task = found
            turn.stopped = True
            task.cancel()

    async def abort(self, run_id: str) -> None:
        await self.cancel(run_id)


class _Turn:
    def __init__(self, spec: TurnSpec, gate: ToolGate, sink: EventSink, sessions: DbSessionStore) -> None:
        self.spec = spec
        self.gate = gate
        self.sink = sink
        self.sessions = sessions
        self.tools = CodingTools(spec)
        self.office = ToolServer(spec.internal_tools, gate)  # its call() is the gated call of an office tool
        self.provider: Provider | None = None
        self.session_id: str | None = None
        self.messages: list[dict[str, Any]] = []
        self.texts: list[str] = []
        self.usage = Usage()
        self.measured = True  # every answer of the turn reported its tokens
        self.context_tokens = 0
        self.stopped = False

    async def run(self, resolve: Resolve) -> TurnResult:
        spec = self.spec
        try:
            self.provider = await resolve(spec.model)
        except ConnectorError as exc:
            return TurnResult(status=TurnStatus.ERROR, error=str(exc))
        try:
            if spec.mcp_servers:
                await self.sink("health", {"state": "mcp_skipped", "title": f"{MCP_SKIPPED}: {', '.join(sorted(spec.mcp_servers))}"})
            await self._open_session()
            deferred = await self._run_calls(open_calls(self.messages))
            if deferred is not None:
                return self.result(TurnStatus.DEFERRED, deferred=deferred)
            await self._add({"role": "user", "content": spec.prompt})
            steps = 0
            while not spec.max_turns or steps < spec.max_turns:  # 0 = no limit on the steps of one run, as with Claude
                steps += 1
                calls = await self._ask()
                if not calls:
                    return self.result(TurnStatus.COMPLETED)
                deferred = await self._run_calls(calls)
                if deferred is not None:
                    return self.result(TurnStatus.DEFERRED, deferred=deferred)
            return self.result(TurnStatus.MAX_TURNS)
        except ConnectorError as exc:
            words = ERROR_WORDS.get(exc.kind)
            return self.result(TurnStatus.ERROR, error=f"{self.provider.id}: {exc}" + (f" ({words})" if words else ""))
        finally:
            await self.provider.client.close()

    # ---- the conversation -------------------------------------------------------------------------------------

    async def _open_session(self) -> None:
        resume = self.spec.resume_session_id
        entries = await self.sessions.load({"session_id": resume}) if resume else None
        if entries:
            self.session_id = resume
            self.messages = [e["message"] for e in entries if isinstance(e.get("message"), dict)]
            return
        self.session_id = str(uuid.uuid4())  # no history under that id: a new conversation
        await self._add({"role": "system", "content": self.spec.system_prompt})

    async def _add(self, message: dict[str, Any]) -> None:
        self.messages.append(message)
        await self.sessions.append({"session_id": self.session_id}, [{"uuid": uuid.uuid4().hex, "message": message}])

    def _definitions(self) -> list[dict[str, Any]]:
        office = [
            {"type": "function", "function": {"name": f"{OFFICE_PREFIX}{t.name}", "description": t.definition.description, "parameters": t.definition.input_schema}}
            for t in self.spec.internal_tools
        ]
        return self.tools.definitions() + office

    async def _ask(self) -> list[dict[str, Any]]:
        """One request; the answer joins the conversation. Returns its tool calls."""
        assert self.provider is not None
        provider, spec = self.provider, self.spec
        body: dict[str, Any] = {"model": provider.model, "messages": self.messages}
        tools = self._definitions()
        if tools:
            body["tools"] = tools
        effort = REASONING_EFFORT.get(spec.effort or "")
        if effort and provider.info.reasoning:
            body["reasoning_effort"] = effort
        reply = await provider.client.chat(body)
        self._count(reply.get("usage"))
        message = (reply["choices"][0] or {}).get("message") or {}
        thinking = message.get("reasoning_content") or message.get("reasoning")
        if thinking and spec.show_thinking:
            await self.sink("thinking", {"text": str(thinking).strip()[:THINKING_CHARS]})
        text = _text(message.get("content"))
        if text.strip():
            self.texts.append(text.strip())
            await self.sink("text", {"text": text.strip()})
        calls = [_call(c) for c in message.get("tool_calls") or [] if isinstance(c, dict)]
        await self._add({"role": "assistant", "content": text, **({"tool_calls": calls} if calls else {})})
        return calls

    def _count(self, usage: Any) -> None:
        if not isinstance(usage, dict) or not isinstance(usage.get("prompt_tokens"), int):
            self.measured = False  # the provider did not say: the turn's tokens are not measurable (AC-8)
            return
        self.usage.input_tokens += usage["prompt_tokens"]
        self.usage.output_tokens += int(usage.get("completion_tokens") or 0)
        self.context_tokens = usage["prompt_tokens"]

    # ---- tool calls -------------------------------------------------------------------------------------------

    async def _run_calls(self, calls: list[dict[str, Any]]) -> DeferredTool | None:
        for call in calls:
            deferred = await self._run_call(call)
            if deferred is not None:
                return deferred
        return None

    async def _run_call(self, call: dict[str, Any]) -> DeferredTool | None:
        call_id, name = call["id"], call["function"]["name"]
        try:
            args = json.loads(call["function"].get("arguments") or "{}")
        except ValueError:
            args = None
        if not isinstance(args, dict):
            return await self._answer(call_id, f"The arguments of {name} are not a JSON object; nothing was run.", error=True)
        if name.startswith(OFFICE_PREFIX):
            return await self._office_call(call_id, name, args)
        if name not in self.tools.names:
            offered = ", ".join([*self.tools.names, *(f"{OFFICE_PREFIX}{t.name}" for t in self.spec.internal_tools)])
            return await self._answer(call_id, f"There is no tool {name}; nothing was run. Tools: {offered}", error=True)
        args = self.tools.gate_args(name, args)
        await self.sink("tool_use", {"tool": name, "input": args, "id": call_id})
        verdict = await self.gate.before_tool(name, args, call_id)
        if verdict.decision == GateDecision.DEFER:
            return DeferredTool(tool_use_id=call_id, name=name, input=args)
        if verdict.decision != GateDecision.ALLOW:
            return await self._answer(call_id, verdict.reason or "Denied by the office policy.", error=True)
        try:
            text, error = await self.tools.run(name, args, call_id), False
        except ToolError as exc:
            text, error = str(exc), True
        note = await self.gate.after_tool(name, args, text)
        return await self._answer(call_id, f"{text}\n\n{note}" if note else text, error=error)

    async def _office_call(self, call_id: str, name: str, args: dict[str, Any]) -> DeferredTool | None:
        await self.sink("tool_use", {"tool": name, "input": args, "id": call_id})
        reply = await self.office.call(name.removeprefix(OFFICE_PREFIX), args)  # the gate decides inside
        if self.office.deferred is not None:
            self.office.deferred = None
            return DeferredTool(tool_use_id=call_id, name=name, input=args)
        return await self._answer(call_id, str(reply["text"]), error=bool(reply["isError"]))

    async def close_open_calls(self) -> None:
        """Answer the calls a stopped or failed turn left without a result, so a resumed session never runs them by
        itself (a command a person stopped stays stopped) and the provider gets a result for every call."""
        if self.session_id is None:
            return
        for call in open_calls(self.messages):
            await self._add({"role": "tool", "tool_call_id": call["id"], "content": STOPPED_CALL})

    async def _answer(self, call_id: str, text: str, *, error: bool) -> None:
        await self.sink("tool_result", {"id": call_id, "error": error, "text": text[:SHOWN_RESULT_CHARS]})
        await self._add({"role": "tool", "tool_call_id": call_id, "content": text})

    # ---- the result -------------------------------------------------------------------------------------------

    def result(self, status: TurnStatus, *, deferred: DeferredTool | None = None, error: str | None = None) -> TurnResult:
        usage = self.usage.model_copy(update={"model": self.spec.model, "unmeasured": not self.measured})
        price = cost(usage, self.provider.info, self.provider.base_url) if self.provider is not None else None
        usage.cost_unmeasured = price is None
        return TurnResult(
            status=status, session_id=self.session_id, text="\n\n".join(self.texts), usage=usage, cost_usd=price or 0.0,
            deferred=deferred, error=error, context_tokens=self.context_tokens,
        )  # fmt: skip


def open_calls(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The tool calls of the conversation's last answer that have no result yet (a call deferred last turn)."""
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.get("role") == "assistant":
            answered = {m.get("tool_call_id") for m in messages[index + 1 :] if m.get("role") == "tool"}
            return [c for c in message.get("tool_calls") or [] if c.get("id") not in answered]
    return []


def _call(raw: dict[str, Any]) -> dict[str, Any]:
    """A tool call as it goes back to the provider; a local server that sends no id gets one."""
    function = raw.get("function") or {}
    arguments = function.get("arguments")
    return {
        "id": str(raw.get("id") or f"call_{uuid.uuid4().hex[:12]}"),
        "type": "function",
        "function": {"name": str(function.get("name") or ""), "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments or {})},
    }


def _text(content: Any) -> str:
    """The text of an answer: a string, or a list of parts some providers send."""
    if isinstance(content, list):
        return "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return str(content or "")
