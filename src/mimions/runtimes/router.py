"""Each actor's model picks its runtime: "kiro" / "kiro:<model>" → Kiro CLI (ACP), anything else → Claude."""

from __future__ import annotations

from mimions.domain.run import TurnResult

from .base import AgentRuntime, EventSink, ToolGate, TurnSpec


def is_kiro(model: str | None) -> bool:
    return bool(model) and (model == "kiro" or str(model).startswith("kiro:"))


class RuntimeRouter:
    name = "router"

    def __init__(self, claude: AgentRuntime, kiro: AgentRuntime) -> None:
        self.claude = claude
        self.kiro = kiro
        self.caps = claude.caps

    def pick(self, model: str | None) -> AgentRuntime:
        return self.kiro if is_kiro(model) else self.claude

    async def run_turn(self, spec: TurnSpec, gate: ToolGate, sink: EventSink) -> TurnResult:
        return await self.pick(spec.model).run_turn(spec, gate, sink)

    async def cancel(self, run_id: str) -> None:
        await self.claude.cancel(run_id)
        await self.kiro.cancel(run_id)

    def pid(self, run_id: str) -> int | None:
        for runtime in (self.claude, self.kiro):
            pid = getattr(runtime, "pid", None)
            found = pid(run_id) if pid is not None else None
            if found is not None:
                return found
        return None

    async def abort(self, run_id: str) -> None:
        for runtime in (self.claude, self.kiro):
            abort = getattr(runtime, "abort", None)
            if abort is not None:
                await abort(run_id)

    async def close(self) -> None:
        for runtime in (self.claude, self.kiro):
            close = getattr(runtime, "close", None)
            if close is not None:
                await close()
