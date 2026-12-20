"""Stages: the life of a ticket (understand → plan → build → pr → close) with human gates between them.

A stage template is chosen per ticket (by the kind of work). Each stage names the documents it must produce,
the checks the office runs before it can finish, and the gate (if any) people must pass before the next stage.
Anyone may pass a gate, the requester included; one approval is enough.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from .work import Ticket, TicketStatus


class GatePolicy(BaseModel):
    """A gate: anyone may pass it, and one approval is enough. Who approved is kept in the card's history."""

    external: bool = False  # resolved by an outside event (PR merged, automation approved), not by a card
    show: list[str] = Field(default_factory=list)  # what the card shows (Doc Core)


class StageDef(BaseModel):
    id: str
    title: str = ""
    outputs: list[str] = Field(default_factory=list)  # documents that must exist ("report|document" = either)
    checks: list[str] = Field(default_factory=list)  # builtin check ids, or "repo:<name>" from the project profile
    gate: str | None = None  # gate name (see GatePolicy) passed after this stage
    requires_steps: bool = False  # the AI must declare plan_steps before finishing
    instructions: str = ""  # extra instructions (overrides nothing; added after the defaults)
    tools: list[str] = Field(default_factory=list)  # tool groups / names this stage is offered (tools/groups.py); empty = the default


class StageTemplate(BaseModel):
    name: str
    stages: list[StageDef]

    def stage(self, stage_id: str | None) -> StageDef | None:
        return next((s for s in self.stages if s.id == stage_id), None)

    def next_after(self, stage_id: str) -> StageDef | None:
        ids = [s.id for s in self.stages]
        if stage_id not in ids:
            return None
        i = ids.index(stage_id)
        return self.stages[i + 1] if i + 1 < len(self.stages) else None


class StageStatus(StrEnum):
    """Derived, never stored: see StageService.status()."""

    NOT_STARTED = "not_started"
    QUEUED = "queued"
    WAITING_NETWORK = "waiting_network"  # out of retries for the network: runs again once the API answers (AO-36)
    WAITING_QUOTA = "waiting_quota"  # held while the AI quota is almost used up: runs again after its reset (AO-79)
    WORKING = "working"
    NEEDS_YOU = "needs_you"
    WAITING_EXTERNAL = "waiting_external"
    PAUSED = "paused"
    IN_LINE = "in_line"  # waits its turn in the project's queue (grey, never red: AO-15)
    BLOCKED = "blocked"
    FAILED = "failed"
    IDLE = "idle"
    DONE = "done"


STAGE_STATUS_VI = {
    StageStatus.NOT_STARTED: "chưa bắt đầu",
    StageStatus.QUEUED: "đang xếp hàng",
    StageStatus.WAITING_NETWORK: "chờ mạng",
    StageStatus.WAITING_QUOTA: "chờ hạn mức AI",
    StageStatus.WORKING: "đang làm",
    StageStatus.NEEDS_YOU: "cần người",
    StageStatus.WAITING_EXTERNAL: "chờ bên ngoài",
    StageStatus.PAUSED: "tạm dừng",
    StageStatus.IN_LINE: "xếp hàng",
    StageStatus.BLOCKED: "bị chặn",
    StageStatus.FAILED: "lỗi",
    StageStatus.IDLE: "đang chờ",
    StageStatus.DONE: "xong",
}


class StageOutcome(StrEnum):
    COMPLETED = "completed"
    REJECTED = "rejected"  # a gate sent it back
    REOPENED = "reopened"  # moved back to an earlier stage
    SWITCHED = "switched"  # the ticket moved to another workflow (quick ↔ code)
    STOPPED = "stopped"
    SKIPPED = "skipped"  # the ticket was forced to done before this stage ran or finished


def stage_marks(stage_ids: list[str], ticket: Ticket, runs: list[StageRun]) -> dict[str, str]:
    """How the stepper shows each stage: "past", "cur", "skipped" or "" (not reached). A ticket forced to done keeps
    the stage it stood at, whose run and the ones after were marked skipped: none of them is current (AO-19)."""
    done = ticket.status == TicketStatus.DONE
    at = stage_ids.index(ticket.stage) if ticket.stage in stage_ids else -1
    last = {run.stage: run.outcome for run in sorted(runs, key=lambda run: run.id)}
    marks: dict[str, str] = {}
    for index, stage_id in enumerate(stage_ids):
        if last.get(stage_id) == StageOutcome.SKIPPED.value and (done or index <= at):
            marks[stage_id] = "skipped"
        elif index < at or (index == at and done):
            marks[stage_id] = "past"
        else:
            marks[stage_id] = "cur" if index == at else ""
    return marks


# Checks nobody may waive.
UNWAIVABLE = frozenset({"no_secrets"})


class Step(BaseModel):
    text: str
    done: bool = False
    note: str = ""


class StageRun(BaseModel):
    id: int
    ticket_id: int
    stage: str
    attempt: int
    session_id: str | None = None
    started_at: str
    finished_at: str | None = None
    outcome: str | None = None
    summary: str | None = None
    usage: dict[str, Any] = Field(default_factory=dict)
    cost_usd: float = 0.0
    rules: list[str] = Field(default_factory=list)
    checks: list[dict[str, Any]] = Field(default_factory=list)
    steps: list[Step] = Field(default_factory=list)
    review: dict[str, Any] = Field(default_factory=dict)  # review findings with ids and replies (services/review.py)
    waivers: list[dict[str, Any]] = Field(default_factory=list)  # checks people waived in this run (services/stages.py waive)
    rounds: list[dict[str, Any]] = Field(default_factory=list)  # failed stage_complete rounds since the last reset (AO-23)
    ci: dict[str, Any] = Field(default_factory=dict)  # CI of the pull request at stage pr (domain/ci.py, AO-26)
    waiting: dict[str, Any] = Field(default_factory=dict)  # jobs external checks started, by check id (services/external_wait.py, AO-56)


STAGE_TITLES = {
    "understand": "Tìm hiểu",
    "analyze": "Phân tích",
    "breakdown": "Chốt nghiệp vụ",
    "scope": "Chốt cách sửa",
    "plan": "Lên kế hoạch",
    "design": "Thiết kế",
    "build": "Làm",
    "pr": "Pull request",
    "produce": "Thực hiện",
    "close": "Đóng",
}


def _code() -> StageTemplate:
    return StageTemplate(
        name="code",
        stages=[
            StageDef(id="understand", outputs=["requirements", "dossier"], checks=["outputs", "ac_testable", "sources_read"], gate="requirement"),
            StageDef(id="plan", outputs=["plan"], checks=["outputs", "gate_notes_addressed", "plan_has_ac_map", "test_design", "plan_has_options"], gate="plan"),
            StageDef(
                id="build",
                outputs=["handoff"],
                checks=[
                    "main_synced",  # first: the checks below run on the branch merged with main's new commits
                    "outputs",
                    "gate_notes_addressed",  # AO-18: each binding directive CD-n is answered in the summary
                    "steps_done",
                    "tests_changed",
                    "ac_coverage",
                    "ui_evidence",  # SI-23: screenshots of the AC [ui] when UI files changed
                    "no_secrets",
                    "log_lint",
                    "repo:setup",  # optional (profile.setup: fetch the dependencies), skipped when not declared
                    "repo:build",
                    "repo:test",
                    "repo:lint",
                    "coverage_changed_lines",
                    # SELF-9: the new tests go red when the changed code is put back to the merge base. After the coverage
                    # check: this run writes the coverage report again, for the old code
                    "tests_catch_change",
                    "review_clean",
                ],
                requires_steps=True,
            ),
            StageDef(id="pr", checks=["pr_linked", "flaky_rerun"], gate="merge"),
            StageDef(id="close", outputs=["dossier"], checks=["outputs", "kb_noted"], gate="knowledge"),
        ],
    )


def _quick() -> StageTemplate:
    """A small, clear change (a layout fix, a typo, a config value, a bug whose cause is known): one short note and
    one approval, then the change and its pull request. No requirements document, options, handoff or KB stage."""
    return StageTemplate(
        name="quick",
        stages=[
            StageDef(id="scope", outputs=["plan"], checks=["outputs", "gate_notes_addressed", "plan_ac", "sources_read"], gate="plan"),
            StageDef(id="build", checks=["main_synced", "gate_notes_addressed", "ui_evidence", "no_secrets", "log_lint", "repo:setup", "repo:build", "repo:test", "repo:lint", "review_clean"]),
            StageDef(id="pr", checks=["pr_linked"], gate="merge"),
        ],
    )


TEMPLATE_TITLES = {
    "code": "Code (đầy đủ)",
    "quick": "Sửa nhỏ (1 lần duyệt)",
    "automation": "Tự động hoá",
    "research": "Nghiên cứu",
    "doc": "Tài liệu",
    "epic": "Epic (phân tích → nghiệp vụ → task)",
    "task": "Task (thiết kế → code)",
    "task-spec": "Task (chỉ thiết kế)",
}
SWITCHABLE = {"code": "quick", "quick": "code"}  # workflows a ticket can move between before its PR


def _automation() -> StageTemplate:
    return StageTemplate(
        name="automation",
        stages=[
            StageDef(id="understand", outputs=["requirements", "dossier"], checks=["outputs"], gate="requirement"),
            StageDef(id="design", outputs=["plan"], checks=["outputs"], gate="plan"),
            StageDef(id="build", checks=["steps_done", "automation_saved"], requires_steps=True, gate="script"),
            StageDef(id="close", outputs=["dossier"], checks=["outputs", "kb_noted"], gate="knowledge"),
        ],
    )


def _produce(name: str, output: str) -> StageTemplate:
    return StageTemplate(
        name=name,
        stages=[
            StageDef(id="understand", outputs=["requirements", "dossier"], checks=["outputs"], gate="requirement"),
            StageDef(id="produce", outputs=[output], checks=["outputs"], gate="accept"),
            StageDef(id="close", outputs=["dossier"], checks=["outputs", "kb_noted"], gate="knowledge"),
        ],
    )


def default_templates() -> dict[str, StageTemplate]:
    return {
        "code": _code(),
        "quick": _quick(),
        "automation": _automation(),
        "research": _produce("research", "report"),
        "doc": _produce("doc", "document"),
    }


def default_gates() -> dict[str, GatePolicy]:
    return {
        "requirement": GatePolicy(),
        "plan": GatePolicy(),
        "accept": GatePolicy(),
        "script": GatePolicy(external=True),
        "merge": GatePolicy(external=True),
        "knowledge": GatePolicy(),
        # decisions that are not a stage of a ticket
        "proposal": GatePolicy(),  # tickets the AI proposes become real
        "env_access": GatePolicy(),  # time-limited access to a shared environment
    }
