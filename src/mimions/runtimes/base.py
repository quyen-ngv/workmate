"""The contract every agent runtime (Claude SDK, ACP/Kiro, …) implements."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from mimions.domain.run import TurnResult
from mimions.tools.registry import BoundTool


class GateDecision(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    DEFER = "defer"  # park the run; a human decides later


@dataclass(frozen=True)
class GateResult:
    decision: GateDecision
    reason: str = ""


class ToolGate(Protocol):
    """Called for every tool call the model makes, before and after it runs."""

    async def before_tool(self, tool: str, args: dict[str, Any], tool_use_id: str | None) -> GateResult: ...

    async def after_tool(self, tool: str, args: dict[str, Any], result: Any) -> str | None: ...


EventSink = Callable[[str, dict[str, Any]], Awaitable[None]]


@dataclass
class TurnSpec:
    run_id: str
    prompt: str
    cwd: Path
    system_prompt: str
    model: str
    tools: list[str]
    effort: str | None = None  # low | medium | high | xhigh | max; None = the model's default
    coding_preset: bool = False
    resume_session_id: str | None = None
    internal_tools: list[BoundTool] = field(default_factory=list)
    add_dirs: list[Path] = field(default_factory=list)
    max_turns: int = 40
    hook_timeout_s: float = 180.0
    env: dict[str, str] = field(default_factory=dict)  # extra environment for the agent process and its tools
    show_thinking: bool = True  # stream the model's (summarized) thinking as "thinking" events
    # A team's outside MCP servers, resolved for this run (services/mcp_servers.py: secrets merged in, never logged):
    # name → {"type": "http" | "sse", "url", "headers"} or {"type": "stdio", "command", "args", "env"}. Their tools go
    # through the same gate: "external" rule, except the tools a person listed as running unattended.
    mcp_servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    # JSON schema of the final answer: a runtime that supports structured output returns it in TurnResult.structured;
    # the others ignore it (the caller still parses TurnResult.text).
    output_schema: dict[str, Any] | None = None
    # engine/command_guard.py CommandGuard of the run: the runtime registers every shell command with it (time limit)
    command_guard: Any = None
    # A chat's key: a runtime that can keep one process per chat runs this turn on it (no start-up, answer streamed as
    # text_delta events); None = a process for this turn only.
    live_key: str | None = None


@dataclass(frozen=True)
class RuntimeCaps:
    resume: bool
    defer: bool  # can park a tool call and re-issue it on resume
    custom_system_prompt: bool


class AgentRuntime(Protocol):
    name: str
    caps: RuntimeCaps

    async def run_turn(self, spec: TurnSpec, gate: ToolGate, sink: EventSink) -> TurnResult: ...

    async def cancel(self, run_id: str) -> None: ...

    # Optional (looked up with getattr; test fakes may leave them out):
    #   pid(run_id) -> int | None      the CLI process of a running turn
    #   async abort(run_id) -> None    kill that process tree: the turn then ends with an error (a stalled run)
