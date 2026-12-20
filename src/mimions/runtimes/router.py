"""Each actor's model picks its runtime: "<provider>:<model>" whose prefix is a model provider connection → the OpenAI
compatible runtime (AO-69), "kiro" / "kiro:<model>" → Kiro CLI (ACP), anything else → Claude."""

from __future__ import annotations

from collections.abc import Callable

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
    ) -> None:
        self.claude = claude
        self.kiro = kiro
        self.provider = provider
        self.is_provider = is_provider or (lambda _model: False)
        self.caps = claude.caps

    def _all(self) -> list[AgentRuntime]:
        return [r for r in (self.claude, self.kiro, self.provider) if r is not None]

    def pick(self, model: str | None) -> AgentRuntime:
        # Kiro first: a provider connection may never be called "kiro" (R-2), so "kiro:x" always means Kiro
        if is_kiro(model):
            return self.kiro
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
