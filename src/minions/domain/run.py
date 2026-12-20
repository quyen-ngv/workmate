"""Wake requests, runs and turn results."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class WakeSource(StrEnum):
    ASSIGNMENT = "assignment"
    COMMENT = "comment"
    INTERACTION = "interaction"
    BLOCKERS_RESOLVED = "blockers_resolved"
    MENTION = "mention"
    MANUAL = "manual"
    CONTINUATION = "continuation"  # the office carries on after the actor set todo; no person woke it


class RunKind(StrEnum):
    TICKET = "ticket"
    CHAT = "chat"
    SYSTEM = "system"  # office work that is no ticket's or chat's turn, e.g. a cross-check or a review


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    PARKED = "parked"  # waiting for a human (deferred tool or question)
    FAILED = "failed"
    CANCELLED = "cancelled"


class WakeRequest(BaseModel):
    id: int
    actor_id: str
    ticket_id: int | None = None
    conversation_id: str | None = None
    source: WakeSource
    payload: dict[str, Any] = Field(default_factory=dict)
    status: str = "pending"  # pending | claimed | done | dropped
    coalesced: int = 0
    not_before: str | None = None
    created_at: str = ""

    @property
    def is_change(self) -> bool:
        """A requirement change is among its reasons: it reaches the owner of a blocked ticket too."""
        return any(reason.get("change") for reason in self.payload.get("reasons", []))


def is_kiro(model: str | None) -> bool:
    """A model "kiro" / "kiro:<model>" runs on the Kiro CLI; anything else on Claude."""
    return bool(model) and (model == "kiro" or str(model).startswith("kiro:"))


def split_model(model: str | None) -> tuple[str, str]:
    """("<provider>", "<model>") of a model "<provider>:<model>", split at the first ":" (AO-69 R-1:
    "ollama:qwen2.5-coder:32b" → ("ollama", "qwen2.5-coder:32b")); ("", model) when it has no ":"."""
    prefix, colon, rest = str(model or "").partition(":")
    return (prefix, rest) if colon else ("", prefix)


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # The part of cache_write_tokens written for 5 minutes, when the runtime tells it apart; the rest is the 1-hour
    # write, priced higher (AO-77 BR-3). Not a fifth kind: totals never add it.
    cache_write_5m_tokens: int = 0
    credits: float = 0.0  # what Kiro charges, in its credits (it reports credits, often no tokens)
    model: str = ""  # the model that answered (reported by the runtime, else the one asked for)
    # A model provider that reported no token count / a cost the office cannot know (AO-69): shown "không đo được", not 0
    unmeasured: bool = False
    cost_unmeasured: bool = False
    cost_estimated: bool = False  # a CLI's tokens priced from services/pricing.py, not a cost it reported (AO-70 BR-5)

    @classmethod
    def from_sdk(cls, raw: dict[str, Any] | None) -> Usage:
        raw = raw or {}
        creation = raw.get("cache_creation") or {}
        return cls(
            input_tokens=int(raw.get("input_tokens") or 0),
            output_tokens=int(raw.get("output_tokens") or 0),
            cache_read_tokens=int(raw.get("cache_read_input_tokens") or 0),
            cache_write_tokens=int(raw.get("cache_creation_input_tokens") or 0),
            cache_write_5m_tokens=int(creation.get("ephemeral_5m_input_tokens") or 0) if isinstance(creation, dict) else 0,
        )

    def total(self) -> int:
        """Every token of the four kinds."""
        return self.input_tokens + self.output_tokens + self.cache_read_tokens + self.cache_write_tokens


class Run(BaseModel):
    id: str
    actor_id: str
    kind: RunKind
    ticket_id: int | None = None
    conversation_id: str | None = None
    status: RunStatus = RunStatus.QUEUED
    session_before: str | None = None
    session_after: str | None = None
    usage: Usage = Field(default_factory=Usage)
    cost_usd: float = 0.0
    tainted: bool = False
    error: str | None = None
    error_kind: str | None = None  # engine/failures.py FailureKind, set when the run failed
    started_at: str | None = None
    finished_at: str | None = None
    stats: dict[str, Any] = Field(default_factory=dict)  # what the run did: files, lines, commands (engine/stats.py)


class TurnStatus(StrEnum):
    COMPLETED = "completed"
    DEFERRED = "deferred"  # a tool call is parked until a human decides
    RATE_LIMITED = "rate_limited"
    MAX_TURNS = "max_turns"
    CANCELLED = "cancelled"
    ERROR = "error"


class DeferredTool(BaseModel):
    tool_use_id: str
    name: str
    input: dict[str, Any]


class RateLimit(BaseModel):
    status: str
    kind: str | None = None
    utilization: float | None = None
    resets_at: int | None = None


class TurnResult(BaseModel):
    status: TurnStatus
    session_id: str | None = None
    text: str = ""
    usage: Usage = Field(default_factory=Usage)
    cost_usd: float = 0.0
    deferred: DeferredTool | None = None
    rate_limit: RateLimit | None = None
    error: str | None = None
    failure_kind: str | None = None  # engine/failures.py FailureKind, set by the executor on an ERROR turn
    retries: int = 0  # automatic retries the executor made before this result
    cut_command: str | None = None  # the shell command still running when an ERROR turn ended (named when it resumes)
    structured: dict[str, Any] | None = None  # the answer matching TurnSpec.output_schema, when the runtime supports it
    context_tokens: int = 0  # the size of the context at the last answer of the turn (input + cache), 0 when unknown
    context_window: int = 0  # tokens of the model's context as the runtime reports it, 0 when it does not
