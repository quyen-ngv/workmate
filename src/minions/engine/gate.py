"""OfficeGate: policy + human approval for every tool call of one run."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from minions.core.stats import RunStats
from minions.domain.org import Actor, PermissionMode, Position
from minions.domain.work import InteractionKind
from minions.engine.rereads import Rereads
from minions.runtimes.base import GateDecision, GateResult
from minions.security.policy import Decision, Risk, ToolCallContext, Verdict, office_tool, suggest_rules, target_of
from minions.services.interactions import input_hash
from minions.tools.registry import tool_def

if TYPE_CHECKING:
    from minions.app import Office

log = logging.getLogger(__name__)

ENV_DUMP = re.compile(
    r"^\s*(env|printenv|set|export\s+-p|declare\s+-x|Get-ChildItem\s+env:|gci\s+env:|dir\s+env:)\s*(\||$)"
    r"|\becho\s+\$\w*(DSN|TOKEN|SECRET|PASSWORD|KEY)\b|\bcat\s+/proc/(self|\d+)/environ",
    re.IGNORECASE,
)
YIELD_MESSAGE = (
    "The office restarts now to run code merged by another ticket. This tool call was NOT run. End your turn now "
    "without any other tool call: your session is kept and you continue from here after the restart."
)


def acts_outside(tool: str) -> bool:
    """One of our own tools that acts outside the machine (`ToolDef.effect` "external": a Jira comment, a pull request…):
    it follows the position's "external" rule (usually ask)."""
    definition = tool_def(office_tool(tool))
    return definition is not None and definition.effect == "external"


@dataclass
class OfficeGate:
    office: Office
    actor: Actor
    position: Position
    run_id: str
    workspace: Path
    ticket_id: int | None = None
    ticket_key: str | None = None
    read_dirs: list[Path] = field(default_factory=list)
    tainted: bool = False
    parked_interaction: str | None = None
    asked: list[str] = field(default_factory=list)
    seen_change_id: int = 0  # requirement changes already shown to this run
    seen_steer_id: int = 0  # directions from people already shown to this run
    policies: list[Any] = field(default_factory=list)  # team policy rules in effect (services/rules.py)
    watchdog: Any = None  # engine/watchdog.py: a detected loop stops the next call
    stats: RunStats = field(default_factory=RunStats)
    # The team's outside MCP servers of this run: server → globs of its tools that run without asking (set by the executor)
    mcp_allowed: dict[str, list[str]] = field(default_factory=dict)
    # runs/<run_id> folders of the ticket's runs: the AI may read the check logs in them (set by the executor, AO-42)
    check_log_dirs: list[Path] = field(default_factory=list)
    # Guidelines with spec.files (AO-34): given after the first Read/Edit/Write of a matching file, once in this run
    scoped_rules: list[Any] = field(default_factory=list)
    rules_given: set[str] = field(default_factory=set)
    rereads: Rereads = field(default_factory=Rereads)
    yielded: bool = False  # a call was held back because the office restarts on merged code (AO-83)

    async def before_tool(self, tool: str, args: dict[str, Any], tool_use_id: str | None) -> GateResult:
        office = self.office
        if office.executor.yielding(self.run_id):
            # Between two tool calls: the one in progress (a check, a git command) has ended, the next one does not run.
            self.yielded = True
            await self._audit(tool, tool, Risk.READ, "interrupted", "restart")
            return GateResult(GateDecision.DENY, YIELD_MESSAGE)
        if self.ticket_id is not None:
            steers = await office.tickets.comments_after(self.ticket_id, "steer", self.seen_steer_id)
            if steers:
                # A person steered the work while this run was going: stop this one call and pass the direction on.
                self.seen_steer_id = steers[-1].id
                notes = "\n".join(f"- {c.body}" for c in steers)
                await self._audit(tool, tool, Risk.READ, "interrupted", "steer")
                return GateResult(
                    GateDecision.DENY,
                    f"NEW DIRECTION from the team while you were working. This tool call was NOT run.\n{notes}\n"
                    "Adjust your plan to it, then continue.",
                )
            # A requirement changed while this run was working: stop the next call and say so, once. The deny
            # reason is how a running agent hears about it without waiting for the next wake.
            changes = await office.tickets.changes_after(self.ticket_id, self.seen_change_id)
            if changes:
                self.seen_change_id = changes[-1].id
                notes = "\n".join(f"- {c.body}" for c in changes)
                await self._audit(tool, tool, Risk.READ, "interrupted", "requirement change")
                return GateResult(
                    GateDecision.DENY,
                    "REQUIREMENTS CHANGED while you were working. This tool call was NOT run.\n"
                    f"{notes}\nRe-read the ticket and its documents (ticket_get, doc_get), adjust your plan and work "
                    "to the change, then continue. Mention the change in your final comment.",
                )
        if self.watchdog is not None and not tool.endswith(("ask_human", "dossier_update", "ticket_comment", "ticket_set_status")):
            message = self.watchdog.stop_message()
            if message:
                await self._audit(tool, tool, Risk.READ, "interrupted", "watchdog loop")
                return GateResult(GateDecision.DENY, message)
            # Many edits of one file with no command: hold back the next one once so the AI checks the file (SI-26).
            message = self.watchdog.nudge_message(tool, args)
            if message:
                await self._audit(tool, tool, Risk.READ, "interrupted", "watchdog nudge")
                return GateResult(GateDecision.DENY, message)
        project = await self._project()
        check = await evaluate_call(
            office, self.actor.id, self.position, project, self.workspace, self.read_dirs, self.tainted, self.policies,
            tool, args, on_ticket=self.ticket_id is not None, mcp_allowed=self.mcp_allowed, check_log_dirs=self.check_log_dirs,
        )
        verdict = check.verdict
        if check.env_dump:
            await self._audit(tool, str(args.get("command"))[:200], Risk.READ, "denied", "env dump")
            return GateResult(GateDecision.DENY, verdict.reason)
        if check.rule is not None:
            rule = check.rule
            await self._audit(tool, target_of(tool, args) or tool, Risk.READ, "denied", f"rule {rule.ref}")
            await office.runs.event(self.run_id, "rule", {"id": rule.id, "ref": rule.ref, "title": rule.title, "tool": tool, "effect": "deny"})
            return GateResult(GateDecision.DENY, verdict.reason)
        target = target_of(tool, args) or tool

        if verdict.decision == Decision.ALLOW:
            short = self.rereads.short_answer(args, self.workspace) if tool == "Read" else None
            if short is not None:
                return GateResult(GateDecision.DENY, short)
            # A one-time 'allow' for this call (a click, or a card approved by a wider permission) is used up here
            # too: left unused it would run the call unasked once the permission is narrowed again (SI-9).
            await office.interactions.consume_grant(self.actor.id, self.ticket_id, tool, args, decision="allow")
            self._count(tool, args)
            if verdict.taints:
                self.tainted = True
            if verdict.risk != Risk.READ:
                await self._audit(tool, target, verdict.risk, "allowed")
            return GateResult(GateDecision.ALLOW)
        if verdict.decision == Decision.DENY:
            await self._audit(tool, target, verdict.risk, "denied", verdict.reason)
            return GateResult(GateDecision.DENY, verdict.reason)

        # ASK: a human decision recorded earlier for exactly this call wins (resume after a park).
        granted = await office.interactions.consume_grant(self.actor.id, self.ticket_id, tool, args)
        if granted:
            await self._audit(tool, target, verdict.risk, f"human:{granted}")
            if granted == "allow":
                self.tainted = self.tainted or verdict.taints
                self._count(tool, args)
                return GateResult(GateDecision.ALLOW)
            return GateResult(GateDecision.DENY, "The user rejected this action. Do not retry it; continue another way or ask.")

        item = await office.interactions.create(
            InteractionKind.APPROVE_TOOL,
            {
                "tool": tool,
                "input": _shown_input(args, office.redact),
                "input_hash": input_hash(tool, args),
                "target": office.redact(target)[:300],
                "suggestions": verdict.suggestions if verdict.suggestions is not None else suggest_rules(tool, office.redact(target)),
                "project": project.name if project and not project.is_default else None,
                "reason": verdict.reason,
                "risk": verdict.risk.value,
                "actor": self.actor.name,
                "ticket": self.ticket_key,
                # what the call was decided with: a wider permission later re-checks exactly this call (SI-2)
                "context": {"workspace": str(self.workspace), "read_dirs": [str(d) for d in self.read_dirs], "tainted": self.tainted},
            },
            actor_id=self.actor.id,
            ticket_id=self.ticket_id,
            run_id=self.run_id,
        )
        self.asked.append(item.id)
        answered = await office.interactions.wait(item.id, office.settings.approval_wait_s)
        if answered is None:
            await office.interactions.mark_parked(item.id)
            self.parked_interaction = item.id
            await self._audit(tool, target, verdict.risk, "parked", item.id)
            return GateResult(GateDecision.DEFER, "Waiting for the user's approval")
        decision = await office.interactions.consume_grant(self.actor.id, self.ticket_id, tool, args)
        await self._audit(tool, target, verdict.risk, f"human:{decision}")
        if decision == "allow":
            self.tainted = self.tainted or verdict.taints
            self._count(tool, args)
            return GateResult(GateDecision.ALLOW)
        return GateResult(GateDecision.DENY, "The user rejected this action. Do not retry it; continue another way or ask.")

    async def _project(self) -> Any:
        if self.ticket_id is None:
            return None
        try:
            ticket = await self.office.tickets.get(self.ticket_id)
            return await self.office.projects.get(ticket.project_id) if ticket.project_id else None
        except Exception:  # a missing project must not break a run: the default mode applies
            return None

    def _count(self, tool: str, args: dict[str, Any]) -> None:
        if self.stats.workspace is None:
            self.stats.workspace = self.workspace
        try:
            self.stats.record(tool, args)
        except Exception:  # statistics must never break a run
            log.debug("could not count %s", tool, exc_info=True)

    async def after_tool(self, tool: str, args: dict[str, Any], result: Any) -> str | None:
        """A note for the AI about what the call just did (the project's on_edit command failed on the file, team rules
        for the file it read or edited), or None."""
        from minions.services.on_edit import EDIT_TOOLS, run_on_edit

        if self.ticket_id is None:
            return None
        failed = await run_on_edit(self.office, self.run_id, await self._project(), self.workspace, tool, args) if tool in EDIT_TOOLS else None
        rules = await self._give_rules(tool, args)
        return "\n\n".join(n for n in (failed, rules) if n) or None

    async def _give_rules(self, tool: str, args: dict[str, Any]) -> str | None:
        """The path rules the file matches that this run has not been given yet, all in one note."""
        from minions.services.on_edit import matches, relative_in, touched_file

        path = touched_file(tool, args)
        relative = relative_in(self.workspace, path) if path and self.scoped_rules else None
        if relative is None:
            return None
        rules = [r for r in self.scoped_rules if r.id not in self.rules_given and matches(r.files, relative)]
        if not rules:
            return None
        for rule in rules:
            self.rules_given.add(rule.id)
            payload = {"id": rule.id, "ref": rule.ref, "title": rule.title, "tool": tool, "file": relative, "effect": "delivered"}
            await self.office.runs.event(self.run_id, "rule", payload)
        texts = "\n\n".join(f"[{r.id}] {r.title} (files {', '.join(r.files)})\n{r.body.strip()}" for r in rules)
        note = f"Team rules for {relative} and the other files they name; follow them:\n{texts}"
        tokens = len(note) // 4  # what the path rules add to the context, with the stage's rules (AO-48)
        await self.office.runs.event(self.run_id, "rules_size", {"title": f"Rules theo đường dẫn cho {relative}: {tokens} token", "tokens": tokens, "file": relative})
        return note

    async def _audit(self, tool: str, target: str, risk: Risk, outcome: str, detail: str = "") -> None:
        await self.office.audit.record(
            f"tool:{tool}",
            outcome,
            actor_id=self.actor.id,
            run_id=self.run_id,
            ticket_id=self.ticket_id,
            target=target,
            detail={"risk": risk.value, "detail": detail},
        )


@dataclass(frozen=True)
class CallCheck:
    verdict: Verdict
    env_dump: bool = False  # denied: prints the environment
    rule: Any = None  # denied by this team policy (services/rules.py)


async def evaluate_call(
    office: Office,
    actor_id: str,
    position: Position,
    project: Any,
    workspace: Path | None,
    read_dirs: list[Path],
    tainted: bool,
    policies: list[Any],
    tool: str,
    args: dict[str, Any],
    *,
    on_ticket: bool,
    mcp_allowed: dict[str, list[str]] | None = None,
    check_log_dirs: list[Path] | None = None,
) -> CallCheck:
    """The permission decision for one call: env dump, team policies, then the policy engine with the project's mode
    and the "always allow" rules as they are now. The gate and the re-check of pending cards share it."""
    if on_ticket and tool in ("Bash", "PowerShell") and ENV_DUMP.search(str(args.get("command") or "")):
        reason = "Printing the environment is not allowed (it may hold granted credentials). Use access_list to see what you can reach."
        return CallCheck(Verdict(Decision.DENY, Risk.READ, reason), env_dump=True)
    if policies:
        from minions.services.rules import policy_denial

        rule = policy_denial(policies, tool, args)
        if rule is not None:
            reason = f"Team rule {rule.id} ({rule.title}) forbids this action. {rule.body[:400]}\nDo it another way, or ask a person (ask_human)."
            return CallCheck(Verdict(Decision.DENY, Risk.READ, reason), rule=rule)
    # Re-read the actor: an "always allow" chosen on a previous card applies right away.
    actor = await office.org.get_actor(actor_id)
    ctx = ToolCallContext(
        position=position,
        workspace=workspace,
        tainted=tainted,
        extra_read_dirs=read_dirs,
        allow_rules=[*(project.allow_rules if project else []), *actor.allow_rules],
        trust_all=actor.permission_mode == PermissionMode.TRUST_ALL,
        mode=project.permission_mode if project else "workspace",
        project_commands=_profile_commands(project),
        mcp_allowed=mcp_allowed or {},
        check_log_dirs=check_log_dirs or [],
    )
    return CallCheck(office.policy.decide(tool, args, ctx, external=acts_outside(tool)))


def _profile_commands(project: Any) -> list[str]:
    """The project's own setup/build/test/lint/run commands (every form a profile may hold them in, with this
    platform's override), as the shell would show them. Settings of the profile (ports, env, timeouts …) are not commands."""
    if project is None:
        return []
    from minions.services.checks import profile_commands

    return list(dict.fromkeys(" ".join(argv) for argv in profile_commands(project.profile or {})))


def _shown_input(args: dict[str, Any], redact: Any, limit: int = 4000) -> dict[str, Any]:
    """What the approver sees: redacted, and summarized when large."""
    raw = redact(json.dumps(args, ensure_ascii=False))
    if len(raw) <= limit:
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            pass
    return {"summary": raw[: limit // 2] + "…"}
