"""Each actor's model picks its runtime: "<prefix>" / "<prefix>:<model>" whose prefix names a coding-agent CLI
(domain/cli_agents.py: kiro, codex, gemini-cli, opencode, qwen-code) → that CLI over ACP; "<provider>:<model>" whose
prefix is a model provider connection → the OpenAI compatible runtime (AO-69); anything else → Claude."""

from __future__ import annotations

from collections.abc import Callable

from mimions.domain.cli_agents import profile_of
from mimions.domain.run import TurnResult, is_kiro

from .base import AgentRuntime, EventSink, ToolGate, TurnSpec

__all__ = ["RuntimeRouter", "is_kiro"]


class RuntimeRouter:
    name = "router"

    def __init__(
        self,
        claude: AgentRuntime,
        kiro: AgentRuntime,
        provider: AgentRuntime | None = None,
        *,
        is_provider: Callable[[str | None], bool] | None = None,
        clis: dict[str, AgentRuntime] | None = None,
    ) -> None:
        self.claude = claude
        self.kiro = kiro
        self.provider = provider
        self.is_provider = is_provider or (lambda _model: False)
        self.clis: dict[str, AgentRuntime] = {"kiro": kiro, **(clis or {})}  # CLI prefix → its runtime (AO-70)
        self.caps = claude.caps

    def _all(self) -> list[AgentRuntime]:
        return [self.claude, *self.clis.values(), *([self.provider] if self.provider is not None else [])]

    def pick(self, model: str | None) -> AgentRuntime:
        # CLIs first: a provider connection may never take a CLI's prefix (AO-70 BR-1), so "codex:x" always means Codex
        profile = profile_of(model)
        if profile is not None and profile.prefix in self.clis:
            return self.clis[profile.prefix]
        if self.provider is not None and self.is_provider(model):
            return self.provider
        return self.claude

    async def run_turn(self, spec: TurnSpec, gate: ToolGate, sink: EventSink) -> TurnResult:
        return await self.pick(spec.model).run_turn(spec, gate, sink)

    async def cancel(self, run_id: str) -> None:
        for runtime in self._all():
            await runtime.cancel(run_id)

    def pid(self, run_id: str) -> int | None:
        for runtime in self._all():
            pid = getattr(runtime, "pid", None)
            found = pid(run_id) if pid is not None else None
            if found is not None:
                return found
        return None

    async def abort(self, run_id: str) -> None:
        for runtime in self._all():
            abort = getattr(runtime, "abort", None)
            if abort is not None:
                await abort(run_id)

    async def close(self) -> None:
        for runtime in self._all():
            close = getattr(runtime, "close", None)
            if close is not None:
                await close()
