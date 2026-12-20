"""Claude Code via the Claude Agent SDK (uses the user's local Claude login / subscription)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    PermissionResultDeny,
    RateLimitEvent,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    create_sdk_mcp_server,
    tool,
)

from minions.core.shell_output import shorten_output
from minions.domain.run import DeferredTool, RateLimit, TurnResult, TurnStatus, Usage
from minions.proctree import kill_tree
from minions.security.shell import TICKET_TMP
from minions.tools.registry import BoundTool, ToolError

from .base import EventSink, GateDecision, RuntimeCaps, ToolGate, TurnSpec

log = logging.getLogger(__name__)
THINKING_LIMIT = 6000
MAX_MESSAGE_BYTES = 32 * 1024 * 1024  # the SDK default (1 MB) is too small for large file reads
RESULT_PREVIEW = 4000  # what a person opens under an activity line: enough of a command's output to read it
# Windows caps a whole command line at 32,767 characters; the prompt shares it with every other argument.
PROMPT_ARG_LIMIT = 8000

INTERNAL_SERVER = "office"
LIVE_IDLE_S = 600.0  # a live chat session nobody wrote to for this long is closed (resumed from the store later)
SHELLS = {"Bash": "sh", "PowerShell": "ps"}  # shell tools whose commands the office limits (engine/command_guard.py)
# The CLI loads the machine owner's auto-memory (MEMORY.md) and CLAUDE.md files whatever setting_sources says: an
# actor sees only the data of its ticket and team (AO-95). Set last, so no spec or machine env turns them back on.
PRIVATE_SOURCES_OFF = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1"}


@dataclass
class _TurnCtx:
    """What the hooks and the office tools of a client act on. A live client keeps one across turns and each turn
    points it at its own gate, command guard and tools (bound to that turn's run)."""

    gate: ToolGate
    guard: Any
    tools: dict[str, BoundTool] = field(default_factory=dict)


@dataclass
class _TurnState:
    texts: list[str] = field(default_factory=list)
    rate_limit: RateLimit | None = None
    result: ResultMessage | None = None
    assistant_error: str | None = None
    model: str = ""
    session_id: str | None = None
    seen_usage: dict[str, dict[str, int]] = field(default_factory=dict)  # message_id → tokens already sent (AO-16)
    context_tokens: int = 0


@dataclass
class _Live:
    """One CLI process kept connected for a chat: the next message goes to it instead of starting a new process."""

    client: ClaudeSDKClient
    ctx: _TurnCtx
    signature: str
    prompt_file: Path | None
    session_id: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    used: float = field(default_factory=time.monotonic)


def _signature(spec: TurnSpec, login: dict[str, str]) -> str:
    """What a live client was started with: a turn asking for anything else gets a new client (resumed)."""
    parts = {
        "model": spec.model, "cwd": str(spec.cwd), "system": spec.system_prompt, "tools": spec.tools, "effort": spec.effort,
        "preset": spec.coding_preset, "office": sorted(t.name for t in spec.internal_tools), "dirs": [str(d) for d in spec.add_dirs],
        "mcp": spec.mcp_servers, "max_turns": spec.max_turns, "thinking": spec.show_thinking, "schema": spec.output_schema, "env": spec.env,
        "login": login,
    }
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


class ClaudeSdkRuntime:
    name = "claude"
    caps = RuntimeCaps(resume=True, defer=True, custom_system_prompt=True)

    def __init__(self, *, cli_path: str | None = None, session_store: Any = None, login_env: Callable[[], dict[str, str]] | None = None) -> None:
        self.cli_path = cli_path
        # the office's own sign-in (AO-98), read at each run: a token saved or removed applies to the next run
        self.login_env = login_env or dict
        # transcripts mirrored to the office database (runtimes/session_store.py): a resume no longer needs the
        # CLI's local file, so it works after a restart, in a new container or from another working directory
        self.session_store = session_store
        self.live_idle_s = LIVE_IDLE_S
        self._live: dict[str, _Live] = {}
        self._reaper: asyncio.Task[None] | None = None
        self._clients: dict[str, ClaudeSDKClient] = {}

    async def cancel(self, run_id: str) -> None:
        client = self._clients.get(run_id)
        if client is not None:
            await client.interrupt()

    def pid(self, run_id: str) -> int | None:
        """The CLI process of a running turn. The SDK keeps it on a private attribute: None when that changes."""
        client = self._clients.get(run_id)
        process = getattr(getattr(client, "_transport", None), "_process", None)
        pid = getattr(process, "pid", None)
        return pid if isinstance(pid, int) else None

    async def abort(self, run_id: str) -> None:
        pid = self.pid(run_id)
        if pid is not None:
            kill_tree(pid)

    async def run_turn(self, spec: TurnSpec, gate: ToolGate, sink: EventSink) -> TurnResult:
        if spec.live_key and self.live_idle_s > 0:
            return await self._live_turn(spec, gate, sink)
        prompt_file = _prompt_file(spec.system_prompt)
        options = self._options(spec, gate, prompt_file)
        state = _TurnState()
        try:
            async with ClaudeSDKClient(options=options) as client:
                self._clients[spec.run_id] = client
                await self._consume(client, spec, sink, state)
        except Exception as exc:  # the CLI process failed to start or crashed
            log.exception("claude run %s failed", spec.run_id)
            return TurnResult(status=TurnStatus.ERROR, error=_error_text(exc), rate_limit=state.rate_limit, session_id=state.session_id)
        finally:
            self._clients.pop(spec.run_id, None)
            if prompt_file is not None:
                prompt_file.unlink(missing_ok=True)
        return _state_result(state)

    async def _live_turn(self, spec: TurnSpec, gate: ToolGate, sink: EventSink) -> TurnResult:
        """A chat turn on the chat's live client: started (and resumed) on first need or when the turn asks for
        another model, folder, prompt or tool set; closed after an error or `live_idle_s` without a message."""
        key = str(spec.live_key)
        self._start_reaper()
        signature = _signature(spec, self.login_env())
        live = self._live.get(key)
        if live is not None and live.signature != signature:
            await self._close_live(key)
            live = None
        state = _TurnState()
        try:
            if live is None:
                ctx = _TurnCtx(gate, spec.command_guard, {t.name: t for t in spec.internal_tools})
                prompt_file = _prompt_file(spec.system_prompt)
                client = ClaudeSDKClient(options=self._options(spec, gate, prompt_file, ctx=ctx))
                live = _Live(client, ctx, signature, prompt_file)
                self._live[key] = live
                await client.connect()
            async with live.lock:
                live.ctx.gate, live.ctx.guard = gate, spec.command_guard
                live.ctx.tools = {t.name: t for t in spec.internal_tools}
                self._clients[spec.run_id] = live.client
                state.session_id = live.session_id
                try:
                    await self._consume(live.client, spec, sink, state)
                    live.session_id = state.session_id
                finally:
                    self._clients.pop(spec.run_id, None)
                    live.used = time.monotonic()
        except Exception as exc:
            log.exception("claude live run %s failed", spec.run_id)
            await self._close_live(key)
            return TurnResult(status=TurnStatus.ERROR, error=_error_text(exc), rate_limit=state.rate_limit, session_id=state.session_id)
        result = _state_result(state)
        if result.status not in (TurnStatus.COMPLETED, TurnStatus.CANCELLED):
            # a parked, cut-off or failed turn: the next one starts a clean process, resumed from the session
            # (a turn a person stopped was interrupted cleanly: its process takes the next message)
            await self._close_live(key)
        return result

    async def _consume(self, client: ClaudeSDKClient, spec: TurnSpec, sink: EventSink, state: _TurnState) -> None:
        texts = state.texts
        await client.query(spec.prompt)
        async for msg in client.receive_response():
            if isinstance(msg, AssistantMessage):
                state.assistant_error = msg.error or state.assistant_error
                used = getattr(msg, "usage", None)
                if isinstance(used, dict) and msg.parent_tool_use_id is None:  # the context of the main conversation (AO-35)
                    state.context_tokens = sum(int(used.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
                for block in msg.content:
                    if isinstance(block, TextBlock) and block.text.strip():
                        texts.append(block.text)
                        await sink("text", {"text": block.text, "subagent": msg.parent_tool_use_id is not None})
                    elif isinstance(block, ThinkingBlock) and block.thinking.strip():
                        await sink("thinking", {"text": block.thinking[:THINKING_LIMIT], "subagent": msg.parent_tool_use_id is not None})
                    elif isinstance(block, ToolUseBlock):
                        await sink("tool_use", {"tool": block.name, "input": block.input, "id": block.id})
                if (grown := _usage_growth(msg, state.seen_usage)) is not None:
                    await sink("usage", grown)
            elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
                for block in msg.content:
                    if isinstance(block, ToolResultBlock):
                        await sink("tool_result", {"id": block.tool_use_id, "error": bool(block.is_error), "text": _result_text(block.content)})
            elif isinstance(msg, RateLimitEvent):
                info = msg.rate_limit_info
                state.rate_limit = rate_limit = RateLimit(
                    status=info.status, kind=info.rate_limit_type, utilization=info.utilization, resets_at=info.resets_at
                )
                await sink("rate_limit", rate_limit.model_dump())
            elif isinstance(msg, SystemMessage) and msg.subtype == "init":
                state.model = str((msg.data or {}).get("model") or "")
                state.session_id = str((msg.data or {}).get("session_id") or "") or None
            elif isinstance(msg, SystemMessage) and msg.subtype == "compact_boundary":
                await sink("compacted", {"data": msg.data})
            elif isinstance(msg, StreamEvent):
                delta = (msg.event or {}).get("delta") or {}
                if msg.event.get("type") == "content_block_delta" and delta.get("type") == "text_delta" and msg.parent_tool_use_id is None:
                    await sink("text_delta", {"text": delta.get("text") or ""})
            elif isinstance(msg, ResultMessage):
                state.result = msg
                state.session_id = getattr(msg, "session_id", None) or state.session_id

    def _start_reaper(self) -> None:
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.get_running_loop().create_task(self._reap_forever())

    async def _reap_forever(self) -> None:
        while self._live:
            await asyncio.sleep(min(60.0, self.live_idle_s))
            now = time.monotonic()
            for key, live in list(self._live.items()):
                if not live.lock.locked() and now - live.used > self.live_idle_s:
                    await self._close_live(key)

    async def _close_live(self, key: str) -> None:
        live = self._live.pop(key, None)
        if live is None:
            return
        try:
            await live.client.disconnect()
        except Exception:  # a client whose process already died
            log.debug("closing live client %s", key, exc_info=True)
        if live.prompt_file is not None:
            live.prompt_file.unlink(missing_ok=True)

    async def close(self) -> None:
        """Close every live client (office shutdown)."""
        for key in list(self._live):
            await self._close_live(key)
        if self._reaper is not None:
            self._reaper.cancel()

    def live_keys(self) -> list[str]:
        return list(self._live)

    def _options(self, spec: TurnSpec, gate: ToolGate, prompt_file: Path | None = None, *, ctx: _TurnCtx | None = None) -> ClaudeAgentOptions:
        # Hooks and office tools act on `ctx`: a live client keeps it and every turn points it at its own gate and tools.
        ctx = ctx or _TurnCtx(gate, spec.command_guard, {t.name: t for t in spec.internal_tools})
        live = spec.live_key is not None

        async def pre_tool_use(data: Any, tool_use_id: str | None, _ctx: Any) -> dict[str, Any]:
            args = data.get("tool_input") or {}
            res = await ctx.gate.before_tool(data["tool_name"], args, tool_use_id)
            out: dict[str, Any] = {"hookEventName": "PreToolUse", "permissionDecision": res.decision.value}
            if res.reason:
                out["permissionDecisionReason"] = res.reason
            tool = data["tool_name"]
            if ctx.guard is not None and res.decision == GateDecision.ALLOW and tool in SHELLS and args.get("command"):
                # Only after the gate allowed the command as written: the prefix lets the office stop it in time.
                out["updatedInput"] = {**args, "command": ctx.guard.wrap(tool_use_id, str(args["command"]), SHELLS[tool])}
            return {"hookSpecificOutput": out}

        def told(event: str, tool_use_id: str | None, *more: str | None) -> dict[str, Any]:
            guard_note = ctx.guard.tool_ended(tool_use_id) if ctx.guard is not None else None
            notes = "\n\n".join(n for n in (guard_note, *more) if n)  # one blank line between the notes
            return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": notes}} if notes else {}

        async def post_tool_use(data: Any, tool_use_id: str | None, _ctx: Any) -> dict[str, Any]:
            args = data.get("tool_input") or {}
            if ctx.guard is not None and isinstance(args.get("command"), str):
                args = {**args, "command": ctx.guard.unwrap(args["command"])}
            after = await ctx.gate.after_tool(data["tool_name"], args, data.get("tool_response"))
            out = told("PostToolUse", tool_use_id, after if isinstance(after, str) else None)
            if data["tool_name"] in SHELLS:
                short = shorten_output(data.get("tool_response"), Path(spec.cwd) / TICKET_TMP, tool_use_id or "call")
                if short is not None:
                    out.setdefault("hookSpecificOutput", {"hookEventName": "PostToolUse"})["updatedToolOutput"] = short
            return out

        async def post_tool_use_failure(_data: Any, tool_use_id: str | None, _ctx: Any) -> dict[str, Any]:
            return told("PostToolUseFailure", tool_use_id)

        async def can_use_tool(name: str, _args: dict[str, Any], _ctx: Any) -> Any:
            # Every call is decided by the PreToolUse hook; reaching here means the CLI asked on its own.
            return PermissionResultDeny(message=f"{name} was not approved by the office policy")

        extra_args: dict[str, str | None] = {}
        system_prompt: Any
        # The preset's per-machine sections (cwd, git status, date) move out of the system prompt, so every ticket of a
        # stage shares its cache (AO-77); the SDK sends the flag at initialize, whichever way the prompt is passed.
        preset = {"type": "preset", "preset": "claude_code", "exclude_dynamic_sections": True}
        if prompt_file is not None:
            # A long prompt goes in a file: on the command line it breaks the Windows limit (WinError 206).
            if spec.coding_preset:
                system_prompt = preset
                extra_args["append-system-prompt-file"] = str(prompt_file)
            else:
                system_prompt = {"type": "file", "path": str(prompt_file)}
        elif spec.coding_preset:
            system_prompt = {**preset, "append": spec.system_prompt}
        else:
            system_prompt = spec.system_prompt
        mcp_servers: dict[str, Any] = {name: dict(cfg) for name, cfg in spec.mcp_servers.items() if name != INTERNAL_SERVER}
        if spec.internal_tools:
            mcp_servers[INTERNAL_SERVER] = create_sdk_mcp_server(
                name=INTERNAL_SERVER, version="0.1.0", tools=[_sdk_tool(t, ctx) for t in spec.internal_tools]
            )
        return ClaudeAgentOptions(
            model=spec.model,
            cwd=str(spec.cwd),
            add_dirs=[str(d) for d in spec.add_dirs],
            resume=spec.resume_session_id,
            session_store=self.session_store,
            system_prompt=system_prompt,
            tools=spec.tools,
            setting_sources=[],  # actors never inherit the user's own ~/.claude settings or memories
            permission_mode="default",
            can_use_tool=can_use_tool,
            hooks={
                "PreToolUse": [HookMatcher(matcher=None, hooks=[pre_tool_use], timeout=spec.hook_timeout_s)],
                "PostToolUse": [HookMatcher(matcher=None, hooks=[post_tool_use], timeout=spec.hook_timeout_s)],
                "PostToolUseFailure": [HookMatcher(matcher=None, hooks=[post_tool_use_failure], timeout=spec.hook_timeout_s)],
            },
            mcp_servers=mcp_servers,
            strict_mcp_config=True,
            verbatim_prompts=True,  # chat content must not trigger @file expansion or slash commands
            max_turns=spec.max_turns or None,  # 0 = no limit on the steps of one run
            include_partial_messages=live,  # a live chat streams its answer as it is written (text_delta events)
            max_buffer_size=MAX_MESSAGE_BYTES,  # a big file read or tool result must not kill the run
            # The model decides when to think; "summarized" returns readable thinking so the user can follow it.
            thinking={"type": "adaptive", "display": "summarized"} if spec.show_thinking else None,
            effort=spec.effort or None,  # type: ignore[arg-type]  # how deep the model thinks; None = its default
            # The CLI then gives the model a StructuredOutput tool and returns its input as ResultMessage.structured_output.
            output_format={"type": "json_schema", "schema": spec.output_schema} if spec.output_schema else None,
            cli_path=self.cli_path,
            # the office's sign-in last too: a spec never points the CLI back at the machine owner's ~/.claude (AO-98)
            env={"CLAUDE_AGENT_SDK_CLIENT_APP": "minions/0.1", **_bash_timeouts(ctx.guard), **spec.env, **PRIVATE_SOURCES_OFF, **self.login_env()},
            extra_args=extra_args,
        )


def _bash_timeouts(guard: Any) -> dict[str, str]:
    """The CLI's own Bash timeout, a minute past the office limit: the office stops a long foreground command before
    the CLI moves it to the background (the CLI never stops it)."""
    if guard is None:
        return {}
    ms = str(int((guard.limit_s + 60) * 1000))
    return {"BASH_DEFAULT_TIMEOUT_MS": ms, "BASH_MAX_TIMEOUT_MS": ms}


def _error_text(exc: BaseException) -> str:
    """The error of a turn that crashed, with its cause: the SDK reports a refused command line (WinError 206) as
    "Claude Code not found", and only the cause tells the two apart."""
    text = f"{type(exc).__name__}: {exc}"
    cause = exc.__cause__
    if cause is not None and str(cause) and str(cause) not in text:
        text += f" (cause: {type(cause).__name__}: {cause})"
    return text


def _prompt_file(system_prompt: str) -> Path | None:
    """A file holding the system prompt when it is too long for the command line, else None."""
    if len(system_prompt) <= PROMPT_ARG_LIMIT:
        return None
    fd, name = tempfile.mkstemp(prefix="ao-prompt-", suffix=".md")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(system_prompt)
    return Path(name)


def _result_text(content: Any) -> str:
    """A short preview of what a tool returned (the full result stays in the agent's own context)."""
    if isinstance(content, list):
        content = " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    text = str(content or "").strip()
    return text[:RESULT_PREVIEW] + ("…" if len(text) > RESULT_PREVIEW else "")


def _sdk_tool(bound: BoundTool, ctx: _TurnCtx | None = None) -> Any:
    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        current = ctx.tools.get(bound.name, bound) if ctx is not None else bound  # the tool bound to the running turn
        dog = getattr(ctx.gate, "watchdog", None) if ctx is not None else None
        try:
            with dog.office_tool(bound.name) if dog is not None else contextlib.nullcontext():
                text = await current.call(args)
        except ToolError as exc:
            return {"content": [{"type": "text", "text": str(exc)}], "is_error": True}
        except Exception as exc:  # a tool that breaks answers with an error at once; the CLI must not wait on it
            log.exception("office tool %s failed", bound.name)
            return {"content": [{"type": "text", "text": f"{bound.name} failed: {type(exc).__name__}: {exc}"}], "is_error": True}
        return {"content": [{"type": "text", "text": text}]}

    return tool(bound.name, bound.definition.description, bound.definition.input_schema)(handler)


def _main_model(model_usage: dict[str, Any] | None) -> str:
    """The model that wrote most of the turn (the CLI may also use a small model for side tasks)."""
    def output(name: str) -> int:
        entry = (model_usage or {}).get(name)
        return int(entry.get("outputTokens") or 0) if isinstance(entry, dict) else 0

    return max(model_usage, key=output) if model_usage else ""


def _context_window(model_usage: dict[str, Any] | None) -> int:
    """The context window the CLI reports for the main model of the turn, 0 when it reports none (AO-76 BR-2)."""
    entry = (model_usage or {}).get(_main_model(model_usage))
    return int(entry.get("contextWindow") or 0) if isinstance(entry, dict) else 0


USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_5m_tokens")


def _usage_growth(msg: AssistantMessage, seen: dict[str, dict[str, int]]) -> dict[str, int] | None:
    """The tokens a message adds to the turn while it runs (AO-16 BR-5). The CLI sends one message per content block,
    each with the usage of the whole API message so far: count a message_id once, then only what it grew by.
    A subagent's messages are left out, as the turn's final usage leaves them out."""
    if msg.parent_tool_use_id is not None or not msg.message_id or not msg.usage:
        return None
    now = Usage.from_sdk(msg.usage).model_dump(include=set(USAGE_KEYS))
    before = seen.get(msg.message_id) or {}
    grown = {k: max(0, now[k] - before.get(k, 0)) for k in USAGE_KEYS}
    seen[msg.message_id] = {k: max(now[k], before.get(k, 0)) for k in USAGE_KEYS}
    return grown if any(grown.values()) else None


def _state_result(state: _TurnState) -> TurnResult:
    """The result of a turn, a ticket run's as a live chat's, with the size of its context (AO-35, AO-76)."""
    result = _to_turn_result(state.result, state.texts, state.rate_limit, state.assistant_error, state.model, state.session_id)
    result.context_tokens = state.context_tokens
    return result


def _to_turn_result(
    result: ResultMessage | None,
    texts: list[str],
    rate_limit: RateLimit | None,
    assistant_error: str | None,
    model: str = "",
    session_id: str | None = None,
) -> TurnResult:
    if result is None:
        return TurnResult(
            status=TurnStatus.ERROR, error="no result from Claude", rate_limit=rate_limit, usage=Usage(model=model), session_id=session_id
        )
    usage = Usage.from_sdk(result.usage)
    usage.model = model or _main_model(result.model_usage)
    structured = getattr(result, "structured_output", None)
    common = {
        "session_id": result.session_id,
        "text": "\n\n".join(texts).strip(),
        "usage": usage,
        "cost_usd": float(result.total_cost_usd or 0.0),
        "rate_limit": rate_limit,
        "structured": structured if isinstance(structured, dict) else None,
        "context_window": _context_window(result.model_usage),
    }
    reason = result.terminal_reason or ""
    if result.deferred_tool_use is not None:
        d = result.deferred_tool_use
        return TurnResult(status=TurnStatus.DEFERRED, deferred=DeferredTool(tool_use_id=d.id, name=d.name, input=d.input), **common)
    rate_limited = (
        assistant_error == "rate_limit"
        or result.api_error_status == 429
        or (rate_limit is not None and rate_limit.status == "rejected")
    )
    if result.is_error and rate_limited:
        return TurnResult(status=TurnStatus.RATE_LIMITED, error="rate limited", **common)
    if reason.startswith("aborted"):
        return TurnResult(status=TurnStatus.CANCELLED, **common)
    if reason == "max_turns" or result.subtype == "error_max_turns":
        return TurnResult(status=TurnStatus.MAX_TURNS, **common)
    if result.is_error:
        detail = "; ".join(result.errors or []) or result.result or result.subtype
        return TurnResult(status=TurnStatus.ERROR, error=detail, **common)
    return TurnResult(status=TurnStatus.COMPLETED, **common)
