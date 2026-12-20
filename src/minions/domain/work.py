"""Projects, tickets and what hangs off them (comments, documents, interactions)."""

from __future__ import annotations

import re
import shlex
import sys
import unicodedata
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, computed_field, model_validator

from .org import WorkspaceKind


def split_command(text: str) -> list[str]:
    """One command line as an argv list, quotes respected. On Windows a backslash is part of a path, never an
    escape (`C:\\tools\\mvn.cmd -q "clean test"`). An unclosed quote raises ValueError."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars=False)
    lexer.whitespace_split = True
    lexer.commenters = ""
    if sys.platform == "win32":
        lexer.escape = ""
    return list(lexer)


class ProjectAccess(StrEnum):
    READ_ONLY = "read_only"  # tickets work in their own folder and may read the project folder
    WORKTREE = "worktree"  # git repo: one worktree + branch per ticket tree (safe, reviewable)
    DIRECT = "direct"  # work directly in the folder; one ticket run at a time per project


class Project(BaseModel):
    id: str
    name: str
    description: str = ""
    path: str | None = None  # the project's folder (read access in chat; work access per `access`)
    access: ProjectAccess = ProjectAccess.READ_ONLY
    main_branch: str = "main"
    test_command: str | None = None
    is_default: bool = False
    team_id: str | None = None
    kind: str = "code"  # code | reference | automation
    # The repository: with `code_connection` its canonical slug on that code host ("PAY/ledger-api"); without, free text.
    repo_url: str | None = None
    code_connection: str | None = None  # id of the code-host connection the repository is on
    # How to set up, build, test, lint and run the project (argv lists, see doc/plans design §9.2).
    profile: dict[str, Any] = Field(default_factory=dict)
    # How much the AI may do without a click (security/policy.py): read_only | workspace | full.
    permission_mode: str = "workspace"
    allow_rules: list[str] = Field(default_factory=list)  # "always allow" rules chosen on approval cards
    # "Chạy từng ticket một" (SI-31): None = not chosen, off (AO-47): only code stages on the same lines wait for each other.
    one_at_a_time: bool | None = None
    # "Tạo ticket khi CI nhánh chính đỏ" (AO-39): a red check on `main_branch` becomes a quick ticket. Off by default.
    ci_tickets: bool = False

    @model_validator(mode="after")
    def _test_command_is_the_profile_test(self) -> Project:
        """`test_command` is the old single field: when the profile declares no test, it is the profile's test, so
        the repo check, the merge and "commands that run without asking" all read one place (the profile)."""
        if self.test_command and self.test_command.strip() and not self.profile.get("test"):
            try:
                argv = split_command(self.test_command)
            except ValueError:  # an unclosed quote: as before, split on spaces
                argv = self.test_command.split()
            if argv:
                self.profile = {**self.profile, "test": argv}
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def runs_one_at_a_time(self) -> bool:
        return bool(self.one_at_a_time)

    @property
    def workspace_kind(self) -> WorkspaceKind:
        if self.access == ProjectAccess.WORKTREE and self.path:
            return WorkspaceKind.GIT_WORKTREE
        return WorkspaceKind.FOLDER


class TicketStatus(StrEnum):
    BACKLOG = "backlog"
    TODO = "todo"
    IN_PROGRESS = "in_progress"
    IN_REVIEW = "in_review"
    BLOCKED = "blocked"
    DONE = "done"
    CANCELLED = "cancelled"


S = TicketStatus

# Manual transitions. Entering IN_PROGRESS only happens through checkout.
TRANSITIONS: dict[TicketStatus, set[TicketStatus]] = {
    S.BACKLOG: {S.TODO, S.CANCELLED},
    S.TODO: {S.BACKLOG, S.BLOCKED, S.CANCELLED},
    S.IN_PROGRESS: {S.TODO, S.IN_REVIEW, S.BLOCKED, S.DONE, S.CANCELLED},
    S.IN_REVIEW: {S.TODO, S.BLOCKED, S.DONE, S.CANCELLED},
    S.BLOCKED: {S.TODO, S.CANCELLED},
    S.DONE: {S.TODO},
    S.CANCELLED: {S.TODO},
}

CHECKOUT_FROM: set[TicketStatus] = {S.BACKLOG, S.TODO, S.BLOCKED, S.IN_REVIEW}


class Priority(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class Ticket(BaseModel):
    id: int
    key: str
    project_id: str | None = None
    type: str = "task"
    title: str
    description: str = ""
    status: TicketStatus = TicketStatus.TODO
    priority: Priority = Priority.MEDIUM
    assignee_actor_id: str | None = None
    assignee_user: bool = False
    parent_id: int | None = None
    created_by: str = "user"
    checkout_run_id: str | None = None
    data_class: str = "internal"
    origin_conversation_id: str | None = None
    due_at: str | None = None  # YYYY-MM-DD, set by whoever plans the work
    created_at: str = ""
    updated_at: str = ""
    # Team copilot: stages, people and links (see domain/stage.py)
    team_id: str | None = None
    stage: str | None = None
    stage_template: str | None = None
    owner_user_id: str | None = None
    mode: str = "wait"  # wait | assume: when people do not answer, wait or go on with stated assumptions
    paused: bool = False
    jira_key: str | None = None
    jira_url: str | None = None
    pr_url: str | None = None
    confluence_url: str | None = None
    checks_json: str | None = None  # this ticket's own choices for the test checks (services/test_scope.py)
    models_json: str | None = None  # this ticket's model and effort, and each stage's (services/models.py)


def branch_name(root: Ticket) -> str:
    return f"t/{root.key.lower()}-{_slug(root.title)}"


def _slug(text: str, limit: int = 24) -> str:
    ascii_text = unicodedata.normalize("NFD", text.lower().replace("đ", "d")).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")
    return slug[:limit].rstrip("-") or "work"


class Comment(BaseModel):
    id: int
    ticket_id: int
    author_kind: str  # "user" | "actor" | "system" | "change" (a requirement change notice)
    author_id: str | None = None
    body: str
    created_at: str = ""


class Document(BaseModel):
    ticket_id: int
    key: str  # "spec", "plan", "handoff", "test-report", …
    revision: int
    body: str
    updated_by: str
    updated_at: str = ""
    approved_revision: int | None = None  # the revision a gate approved; a newer one reopens the gate


class InteractionKind(StrEnum):
    APPROVE_TOOL = "approve_tool"
    QUESTION = "question"
    CONFIRM_TICKET = "confirm_ticket"  # an actor proposed a ticket from chat; the user confirms
    ASK_COLLEAGUE = "ask_colleague"  # a ticket run asked a colleague in the ticket's meeting group
    APPROVE_AUTOMATION = "approve_automation"  # an actor wants a script to run on its own; the user reviews it
    APPROVE_ACCESS = "approve_access"  # an actor needs to change files of a read-only project; the user decides
    ENV_ACCESS = "env_access"  # the AI asks for time-limited access to a shared environment; a Dev/Lead decides
    APPROVE_STAGE = "approve_stage"  # a stage gate: people with the right role approve the stage's documents
    PROPOSE_TICKETS = "propose_tickets"  # the AI proposes a list of tickets; an owner or lead approves it once
    WAIVE_CHECK = "waive_check"  # the AI asks to skip a failing check that does not apply; a person decides
    ROUND_LIMIT = "round_limit"  # the AI failed the stage's checks as many rounds as allowed; a person takes over or gives more
    CI_RED = "ci_red"  # the pull request's CI is red again after the AI's rounds (AO-26); a person gives one more or takes over
    EXTERNAL_TIMEOUT = "external_timeout"  # a job an external check started ran past its deadline (AO-56); wait, waive or start again
    REVIEW_LEARNED = "review_learned"  # what the run after a done ticket proposes to remember (AO-78); a person keeps or drops each item


class InteractionStatus(StrEnum):
    PENDING = "pending"
    ANSWERED = "answered"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class Interaction(BaseModel):
    id: str
    kind: InteractionKind
    actor_id: str | None = None
    ticket_id: int | None = None
    run_id: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    status: InteractionStatus = InteractionStatus.PENDING
    response: dict[str, Any] | None = None
    resolved_by: str | None = None
    created_at: str = ""
    resolved_at: str | None = None
