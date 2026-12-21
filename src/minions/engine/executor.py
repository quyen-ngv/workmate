"""Executes one ticket run: checkout → workspace → turn(s) → disposition → release."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from minions import proctree
from minions.core.http import node_ca_file
from minions.core.schedule import local_now
from minions.domain.cli_agents import KIRO, cli_model, profile_of
from minions.domain.errors import Conflict, OfficeError
from minions.domain.org import WorkspaceKind
from minions.domain.run import Run, RunKind, RunStatus, TurnResult, TurnStatus, Usage, WakeRequest, WakeSource
from minions.domain.work import Comment, InteractionKind, InteractionStatus, Ticket, TicketStatus
from minions.ports.connection import Capability
from minions.runtimes.base import TurnSpec
from minions.services import pricing
from minions.services.chat import handle
from minions.services.checks import CheckContext, check_main_synced, command_list, run_argv
from minions.services.models import pick_effort, pick_model, ticket_models, with_stage_model
from minions.services.rules import inline_scoped
from minions.services.runs import LIVE_KEYS, ticket_session_key
from minions.tools import groups as tool_groups
from minions.tools.atlassian_tools import ATLASSIAN_TOOLS
from minions.tools.chat_tools import CHAT_TOOLS
from minions.tools.code_tools import CODE_TOOLS
from minions.tools.docrepo_tools import DOCS_TOOLS
from minions.tools.infra_tools import INFRA_TOOLS
from minions.tools.knowledge_tools import KNOWLEDGE_TOOLS
from minions.tools.office_tools import OFFICE_TOOLS
from minions.tools.proposal_tools import PROPOSE_TICKETS
from minions.tools.registry import BoundTool, ToolCtx, ToolDef
from minions.tools.self_tools import SELF_TOOLS
from minions.tools.source_tools import SOURCE_TOOLS
from minions.tools.stage_tools import STAGE_TOOLS
from minions.tools.work_tools import CHAT_WORK_TOOLS, WORK_TOOLS

from . import context, failures, prompt_pack
from .activity import EDIT_TOOLS
from .clock import AwakeClock
from .command_guard import CommandGuard, command_limit
from .gate import OfficeGate
from .watchdog import Watchdog
from .workspace import ticket_env, ticket_tmp, without_office_venv

# What a chat reads besides talking: documents of the connected systems (Jira, Confluence…), never a write to them.
CHAT_READ_TOOLS = [*SOURCE_TOOLS, *(t for t in ATLASSIAN_TOOLS if t.read_only and t.effect == "read")]
TICKET_TOOLS = OFFICE_TOOLS + KNOWLEDGE_TOOLS + DOCS_TOOLS + WORK_TOOLS + CODE_TOOLS + SOURCE_TOOLS + [PROPOSE_TICKETS]  # every ticket run (stage tools added on top)

if TYPE_CHECKING:
    from minions.app import Office
    from minions.domain.knowledge import Memory
    from minions.domain.org import Actor, Position

log = logging.getLogger(__name__)
S = TicketStatus
MAX_CONTINUATIONS = 3  # automatic "continue" wakes in a row after an actor sets its ticket back to todo
PROGRESS_EVENTS = {"text", "thinking", "tool_use"}  # once one arrives, only a network/API failure is re-run
SHELL_TOOLS = {"Bash", "PowerShell"}
ABORT_GRACE_S = 15.0  # a stalled runtime that was stopped has this long to return before its turn is cancelled
YIELD_NOTE = "⏸ Tạm dừng để office khởi động lại chạy bản mới sau merge; tự làm tiếp từ chỗ đang dở trên bản mới."


class Executor:
    def __init__(self, office: Office) -> None:
        self.office = office
        self._stopped: set[str] = set()  # runs stopped by a person; checked between tries of a failed turn
        self._retry_waits: dict[str, asyncio.Event] = {}  # run_id → wakes the wait before the next try
        self._yielding: set[str] = set()  # runs asked to stop at their next tool call for a restart after a merge (AO-83)
        # chat session key → memories (id, content) already in that session's transcript: a resumed chat is not
        # told the same memories with every message (they would pile up in its context)
        self._chat_memories: dict[str, set[tuple[int, str]]] = {}

    async def run_ticket(self, wake: WakeRequest, run_id: str) -> RunStatus:
        office = self.office
        actor = await office.org.get_actor(wake.actor_id)
        position = await office.org.get_position(actor.position_id)
        assert wake.ticket_id is not None
        await office.runs.start(Run(id=run_id, actor_id=actor.id, kind=RunKind.TICKET, ticket_id=wake.ticket_id))

        try:
            ticket = await office.tickets.checkout(wake.ticket_id, actor.id, run_id, ignore_blockers=wake.is_change)
        except Conflict as exc:
            await office.runs.event(run_id, "skipped", {"reason": str(exc)})
            await office.runs.finish(run_id, RunStatus.CANCELLED, error=str(exc))
            await office.wakes.finish(run_id)
            return RunStatus.CANCELLED

        status = RunStatus.FAILED
        usage, cost, session_id, error = Usage(), 0.0, None, None
        error_kind: str | None = None
        gate: OfficeGate | None = None
        guard: CommandGuard | None = None
        stage_run: Any = None
        counted = False  # the run's tokens are on its stage run already
        try:
            project = await office.projects.get(ticket.project_id) if ticket.project_id else None
            root = await office.tickets.root_of(ticket.id)
            ws = await office.workspaces.realize(ticket, project, position, root)
            if ws.created or ws.notes:
                await office.workspace_care.ready(ticket, project, ws)
            stage_run = await office.stages.ensure_run(ticket) if ticket.stage else None
            main_note = await self._sync_main(ticket, stage_run, project, ws) if stage_run is not None else ""
            read_dirs = list(ws.read_dirs)
            if stage_run is not None:
                read_dirs += await self._reference_dirs(ticket, project)
            team = await office.teams.get_team(ticket.team_id) if stage_run is not None and ticket.team_id else None
            model, effort = await self.ticket_model(ticket, actor, position)
            await office.runs.set_model(run_id, model)
            await self._check_tools(model)
            session_key = ticket_session_key(actor.id, ticket.id)
            if stage_run is not None:
                # One session per stage attempt: a new stage (or a retry) starts fresh from the dossier.
                session_key += f":{stage_run.stage}:{stage_run.attempt}"
                await office.db.execute("UPDATE runs SET stage_run_id = ? WHERE id = ?", (stage_run.id, run_id))
            session_key += self._runtime_suffix(model)
            resume = await office.runs.get_session(session_key, str(ws.path))
            changes = await office.tickets.changes_after(ticket.id, 0)
            gate = OfficeGate(
                office,
                actor,
                position,
                run_id,
                ws.path,
                ticket_id=ticket.id,
                ticket_key=ticket.key,
                read_dirs=read_dirs,
                seen_change_id=changes[-1].id if changes else 0,
                seen_steer_id=await office.tickets.last_comment_id(ticket.id, "steer"),
                check_log_dirs=[office.settings.runs_dir / ticket_run for ticket_run in await office.runs.ids_for_ticket(ticket.id)],
            )
            await office.sources.ensure(ticket)  # a ticket from before SI-39 gets its sources now
            new_comments, first_run = await self._new_comments(actor.id, actor.name, ticket.id, run_id)
            answered = await self._answered(wake)
            office.gates[run_id] = gate
            clock = AwakeClock()
            limit = command_limit(project.profile if project else None, office.settings.command_timeout_s)

            async def command_stopped(command: str, elapsed: float) -> None:
                title = f"Đã dừng lệnh `{' '.join(command.split())[:80]}` sau {int(elapsed)}s (giới hạn {limit:g}s)"
                await office.runs.event(run_id, "health", {"state": "command_timeout", "title": title})

            guard = CommandGuard(run_id, limit, office.settings.runs_dir / run_id / "cmd", clock, on_stop=command_stopped)
            runtime_pid = getattr(office.runtime, "pid", None)
            if runtime_pid is not None:
                guard.root = lambda: runtime_pid(run_id)  # only processes this run's runtime started may be stopped
            guard.start()
            if stage_run is not None:
                settings = office.settings
                stall_after = settings.stall_after_s_by_stage.get(stage_run.stage, settings.stall_after_s)
                gate.watchdog = Watchdog(office, run_id, stall_after, settings.slow_command_s, command_limit_s=limit, clock=clock)
                gate.watchdog.start()
            tools = TICKET_TOOLS
            mcp_servers: dict[str, Any] = {}
            if stage_run is not None:
                compiled = await office.rules.compile(ticket=ticket, project=project, stage=stage_run.stage)
                if profile_of(model) is not None:
                    compiled = inline_scoped(compiled)  # an ACP CLI passes no note after a tool on: path rules stay in the prompt
                gate.policies, gate.scoped_rules = compiled.policies, compiled.scoped
                await office.stages.set_rules(stage_run.id, compiled.refs)
                if compiled.refs:
                    await office.runs.event(run_id, "rules", {"refs": compiled.refs, "titles": [r.title for r in compiled.guidelines + compiled.scoped + compiled.policies]})
                pack = await self._stage_prompt(
                    ticket, stage_run, actor, project, str(ws.path), wake, resume is not None, answered, new_comments, changes,
                    guidelines=compiled.guideline_lines(), main_note=main_note,
                )
                system, prompt = pack.system, pack.turn
                gate.stats.offered = pack.offered
                rules =pack.parts.get("rules", "")
                if rules:  # what the team rules cost in each turn, to judge RULES_LIMIT by (AO-48)
                    title = f"Rules của stage {stage_run.stage}: {len(rules) // 4} token"
                    await office.runs.event(run_id, "rules_size", {"title": title, "tokens": len(rules) // 4})
                replaced = {t.name for t in INFRA_TOOLS}
                tools = [t for t in tools if t.name not in replaced] + STAGE_TOOLS + ATLASSIAN_TOOLS + INFRA_TOOLS + SELF_TOOLS
                tools = await self._offered(tools, ticket)  # no Jira / wiki / code host for this ticket: no such tools
                stage_def = (await office.stages.template_of(ticket)).stage(stage_run.stage)
                every = tools
                tools = tool_groups.for_stage(every, ticket.stage_template, stage_run.stage, stage_def.tools if stage_def else None)
                if len(tools) != len(every):  # the measure AO-29 asks for: what the stage's tool list saves each turn
                    title = f"Tool của stage {stage_run.stage}: {len(tools)}/{len(every)}, khoảng {tool_groups.weight(tools)}/{tool_groups.weight(every)} token mô tả"
                    await office.runs.event(run_id, "tools", {"title": title, "offered": len(tools), "of": len(every)})
                # the outside MCP servers (Kết nối, and any still in the team's settings), secrets merged in; one line
                # in the run for each one left out
                attached = await office.mcp_servers.for_run(team, office.sourcehub.scope(ticket))
                mcp_servers, gate.mcp_allowed = attached.servers, attached.allowed
                for line in attached.skipped:
                    await office.runs.event(run_id, "health", {"state": "mcp_skipped", "title": line})
            else:
                prompt = context.ticket_prompt(
                    ticket,
                    wake,
                    new_comments=new_comments,
                    answered=answered,
                    resumed=resume is not None,
                    project=context.project_line(project, str(ws.path)),
                    changes=changes,
                    root=root if root.id != ticket.id else None,
                    blockers=await office.tickets.open_blockers(ticket.id),
                )
                system = context.system_prompt(
                    position,
                    actor,
                    language=office.settings.language,
                    skills=office.skills.for_actor(actor, position),
                    memories=await office.memory.context_for(actor, f"{ticket.title} {ticket.description}", project_id=ticket.project_id),
                    sources=await office.connections.source_lines(office.sourcehub.scope(ticket)),
                )
            spec = TurnSpec(
                run_id=run_id,
                prompt=prompt,
                cwd=ws.path,
                system_prompt=system,
                model=model,
                effort=effort,
                tools=position.tools,
                coding_preset=position.prompt_preset == "claude_code",
                resume_session_id=resume,
                internal_tools=[
                    BoundTool(t, ToolCtx(office, actor, position, run_id, ticket_id=ticket.id, workspace=ws.path)) for t in tools
                ],
                add_dirs=read_dirs,
                max_turns=position.policy.max_turns,
                hook_timeout_s=office.settings.approval_wait_s + 60,
                env={
                    **self._env(actor, position),
                    **ticket_env(ticket, project),
                    **(await ticket_tmp(ws)),
                    **(await office.access.env_for(ticket.id) if stage_run is not None else {}),
                },
                mcp_servers=mcp_servers,
                command_guard=guard,
            )
            await office.runs.event(
                run_id, "prompt", {"text": prompt, "resume": bool(resume), "cwd": str(ws.path), "stage": ticket.stage}
            )
            if first_run and new_comments:
                await office.sources.add_comments(ticket.id, new_comments)  # in the prompt: read

            edits = _edit_notifier(office, ws.path, f"project:{project.id}" if ws.direct and project else f"ticket:{root.key}")
            result = await self._turn(spec, gate, extra_sink=edits)
            for _ in range(office.settings.corrective_turns):
                if gate.yielded or not await self._needs_disposition(result, ticket.id, run_id):
                    break
                reminder = prompt_pack.disposition_reminder if stage_run is not None else context.disposition_reminder
                spec.prompt = reminder(ticket.key)
                spec.resume_session_id = result.session_id
                usage, cost = _add(usage, cost, result)
                result = await self._turn(spec, gate, extra_sink=edits)
            usage, cost = _add(usage, cost, result)
            session_id = result.session_id
            fresh = False
            if stage_run is not None and result.context_tokens:
                info = await office.providers.model_info(model)
                window = result.context_window or (info.context_window if info is not None else None) or office.settings.context_window
                fresh = await self._context_fill(ticket, run_id, result.context_tokens, window)
            if fresh:
                await office.db.execute("DELETE FROM sessions WHERE key = ?", (session_key,))
            elif session_id and run_id not in office.stages.finished_runs:
                await office.runs.save_session(session_key, actor.id, session_id, str(ws.path))
            if stage_run is not None:
                # the final tokens replace the ones counted during the turn (AO-16), but for tries that ended with none
                usage, cost = _with_live(usage, cost, await office.runs.take_live(run_id))
                await office.stages.add_usage(stage_run.id, usage, cost, session_id)
                counted = True
            status, error = await self._settle(result, ticket, run_id, actor.id, gate, office.providers.runtime_name(model))
            if status == RunStatus.FAILED and result.status == TurnStatus.ERROR:
                error_kind = result.failure_kind
        except OfficeError as exc:
            error = str(exc)
            await self._fallback(ticket, run_id, f"Lượt chạy lỗi: {exc}")
        except Exception as exc:
            log.exception("run %s crashed", run_id)
            error = f"{type(exc).__name__}: {exc}"
            await self._fallback(ticket, run_id, "Lượt chạy bị dừng đột ngột; xem nhật ký ở mục Hoạt động.")
        finally:
            office.gates.pop(run_id, None)
            self._yielding.discard(run_id)
            if gate is not None and gate.watchdog is not None:
                await gate.watchdog.stop()
            if guard is not None:
                try:
                    await guard.close()  # background commands still alive (BR-2)
                except Exception:
                    log.exception("run %s: stopping its commands failed", run_id)
            try:
                await office.ui.stop_run(run_id)  # the temporary app of ui_screenshot lives as long as the run
            except Exception:
                log.exception("run %s: stopping the UI preview failed", run_id)
            await office.tickets.release(ticket.id, run_id)
            if not counted:
                # broken off by an error: what the runtime reported until then is spent all the same (AO-48 BR-3)
                usage, cost = _with_live(usage, cost, await office.runs.take_live(run_id))
                if stage_run is not None and usage.total():
                    await office.stages.add_usage(stage_run.id, usage, cost, None)
            await office.runs.finish(
                run_id,
                status,
                session_after=session_id,
                usage=usage,
                cost_usd=cost,
                tainted=bool(gate and gate.tainted),
                error=error,
                error_kind=error_kind,
                stats=gate.stats.summary() if gate else None,
            )
            await office.wakes.finish(run_id)
            try:
                await office.budget.after_run(ticket.id)
            except Exception:
                log.exception("run %s: the cost cap check failed", run_id)
            if status != RunStatus.PARKED:
                await office.interactions.cancel_for_run(run_id)
            if status != RunStatus.CANCELLED:
                # Answers that arrived while this run was still going have not been seen yet.
                await self._rewake_if_answered(run_id, actor.id, ticket.id)
            if gate is not None:
                await self._drop_seen(actor.id, ticket.id, gate, status)
        return status

    async def ticket_model(self, ticket: Ticket, actor: Actor, position: Position) -> tuple[str, str]:
        """(model, effort) of a run of the ticket, read once when the run starts: a change while it runs is for the next
        run (AO-10 BR-4). The scheduler asks it too, to check the runtime before the run starts (AO-49)."""
        office = self.office
        effort = office.settings.ai_effort
        if not ticket.stage:
            return _model_for(office, actor, position), effort
        team = await office.teams.get_team(ticket.team_id) if ticket.team_id else None
        chosen = ticket_models(ticket.models_json)
        levels = [team.settings.model if team else None, office.settings.ai_model, actor.model, position.model, office.settings.default_model]
        levels = with_stage_model(office.settings.stage_models.get(ticket.stage), levels)
        return pick_model(chosen, ticket.stage, levels), pick_effort(chosen, ticket.stage, effort)

    def _runtime_suffix(self, model: str) -> str:
        """Sessions of each runtime live apart (each CLI, each model provider): one is never resumed on another."""
        profile = profile_of(model)
        if profile is not None:
            return f":{profile.prefix}"
        if self.office.providers.is_provider(model):
            return f":{self.office.providers.runtime_name(model)}"
        return ""

    async def _check_tools(self, model: str) -> None:
        """A provider's model declared without tool calling cannot work: the run fails before any request (AO-69 Q5)."""
        try:
            await self.office.providers.check_tools(model)
        except ValueError as exc:
            raise OfficeError(str(exc)) from exc

    async def _offered(self, tools: list[ToolDef], ticket: Ticket | None) -> list[ToolDef]:
        """The tools a run gets: one that needs an outside system (`ToolDef.needs`) is left out unless every capability
        it needs is there for the ticket, through a connection of its scope (project → team → office). Fewer tokens, and no call that could only fail."""
        office = self.office
        scope = office.sourcehub.scope(ticket)
        known: dict[Capability, bool] = {}
        offered = []
        for tool in tools:
            if tool.enabled is not None and not tool.enabled(office):
                continue
            for capability in tool.needs:
                if capability not in known:
                    known[capability] = await office.connections.has(capability, scope)
            if all(known[c] for c in tool.needs):
                offered.append(tool)
        return offered

    async def _ran_before(self, stage_run_id: int, wake: WakeRequest) -> bool:
        row = await self.office.db.fetchone("SELECT COUNT(*) AS n FROM runs WHERE stage_run_id = ?", (stage_run_id,))
        return bool(row and int(row["n"]) > 1)  # this run is already counted

    async def _reference_dirs(self, ticket: Ticket, project: Any) -> list[Path]:
        """Reference repositories of the ticket's team are readable in every run (callers, contracts, events)."""
        dirs = []
        for ref in await self.office.projects.list():
            if ref.kind == "reference" and ref.path and (ref.team_id in (None, ticket.team_id)) and (project is None or ref.id != project.id):
                path = Path(ref.path)
                if path.is_dir():
                    dirs.append(path.resolve())
        return dirs

    async def _context_fill(self, ticket: Any, run_id: str, tokens: int, window: int) -> bool:
        """Record how full the stage session's context of `window` tokens is (AO-35). True: past the percent or the token
        cap (AO-76 BR-1), the next turn starts a fresh session from the dossier instead of resuming one the CLI would
        have to compact, and that every later turn pays to read again."""
        office = self.office
        pct = round(100 * tokens / max(window, 1), 1)
        cap = office.settings.context_fresh_tokens
        fresh = pct >= office.settings.context_fresh_pct or (cap > 0 and tokens >= cap)
        title = f"Context {pct:g}% ({tokens // 1000}k/{window // 1000}k token)" + (
            ": lượt sau mở phiên mới từ dossier" if fresh else ""
        )
        await office.runs.event(run_id, "context", {"title": title, "tokens": tokens, "pct": pct, "fresh": fresh})
        if fresh:
            await office.tickets.add_comment(
                ticket.id, f"🧠 {title}. Ghi tiến độ vào dossier trước khi dừng lượt.", author_kind="system", author_id=None
            )
        return fresh

    async def _sync_main(self, ticket: Ticket, stage_run: Any, project: Any, ws: Any) -> str:
        """Merge new commits of main into the ticket's worktree when a run of a stage with main_synced starts (AO-110),
        so the AI does not write code on an old main. Returns the prompt line for a merge that could not be made."""
        if ws.kind != WorkspaceKind.GIT_WORKTREE:
            return ""
        office = self.office
        try:
            stage = await office.stages.stage_def(ticket)
            if "main_synced" not in stage.checks:
                return ""
            result = await check_main_synced(CheckContext(office, ticket, stage, stage_run, ws.path, project, None))
        except Exception:  # isolation boundary: stage_complete still runs main_synced, the run must not fail here
            log.exception("merge main at the start of a run of %s", ticket.key)
            return ""
        if result.status != "failed":
            return ""
        return (f"The main branch has commits this branch lacks and the office could not merge them when this turn started: "
                f"{result.summary} Do that before you change any code.")

    async def _recovery_note(self, ticket: Any, stage_run: Any, wake: WakeRequest, cwd: str) -> str:
        """For a turn after a crash or a restart (AO-35): where the last turn stopped, what the worktree holds and
        which checks passed, so the AI picks up from there instead of starting over."""
        reasons = wake.payload.get("reasons") or []
        if not (wake.payload.get("recovery") or any(r.get("recovery") for r in reasons)):
            return ""
        office = self.office
        lines = ["The last turn on this ticket was cut off (the office restarted or the process died). Pick up where it stopped:"]
        row = await office.db.fetchone(
            "SELECT id FROM runs WHERE ticket_id = ? AND stage_run_id = ? AND status != 'running' ORDER BY started_at DESC LIMIT 1",
            (ticket.id, stage_run.id),
        )
        if row:
            last = await office.db.fetchall(
                "SELECT kind, payload_json FROM run_events WHERE run_id = ? AND kind IN ('tool_use', 'text') ORDER BY seq DESC LIMIT 4", (row["id"],)
            )
            for ev in reversed(last):
                try:
                    payload = json.loads(ev["payload_json"] or "{}")
                except ValueError:
                    continue
                what = f"tool {payload.get('tool')} {json.dumps(payload.get('input') or {}, ensure_ascii=False)[:160]}" if ev["kind"] == "tool_use" else str(payload.get("text") or "")[:200]
                lines.append(f"- last: {what}")
        code, out, _ = await run_argv(["git", "status", "--short"], Path(cwd), timeout=30)
        if code == 0:
            lines.append("- uncommitted in the worktree: " + (", ".join(out.split()[1::2][:20]) or "nothing"))
        code, out, _ = await run_argv(["git", "log", "--oneline", "-3"], Path(cwd), timeout=30)
        if code == 0 and out.strip():
            lines.append("- last commits: " + " | ".join(out.strip().splitlines()))
        passed = [c["id"] for c in stage_run.checks if c.get("status") == "passed"]
        failed = [c["id"] for c in stage_run.checks if c.get("status") == "failed"]
        if passed or failed:
            lines.append(f"- checks last time: passed {', '.join(passed) or '-'}; failed {', '.join(failed) or '-'}")
        lines.append("Read the dossier's progress notes and the steps, check the worktree, then continue; do not redo finished steps.")
        return "\n".join(lines)

    async def _stage_prompt(
        self,
        ticket: Ticket,
        stage_run: Any,
        actor: Any,
        project: Any,
        cwd: str,
        wake: WakeRequest,
        resumed: bool,
        answered: list,
        new_comments: list,
        changes: list,
        *,
        guidelines: list[str],
        main_note: str = "",
    ) -> prompt_pack.StagePrompt:
        office = self.office
        template = await office.stages.template_of(ticket)
        stage = await office.stages.stage_def(ticket)
        team = await office.teams.get_team(ticket.team_id) if ticket.team_id else None
        dossier = await office.tickets.get_document(ticket.id, "dossier")
        position = await office.org.get_position(actor.position_id)
        known = await office.stages.known(ticket, actor)
        if stage.id == "understand" and stage_run.attempt == 1 and not resumed and not await self._ran_before(stage_run.id, wake):
            await office.stages.post_known(ticket, known)
        # A ticket in a pack flow: what the office already knows around its documents, and what a redo starts from.
        doc_context = await office.doccontext.context_block(ticket, stage, kb=known["kb"])
        reasons = [r for r in wake.payload.get("reasons", []) if r.get("redo")]
        redo = await office.doccontext.redo_block(ticket, stage, stage_run, reasons) if reasons else ""
        sources = await office.sources.list(ticket) + await office.sources.basis(ticket, stage, stage_run.id) if "sources_read" in stage.checks else None
        documents = await office.tickets.list_documents(ticket.id)
        conventions = context.convention_block(project)
        return prompt_pack.build(
            actor=actor,
            ticket=ticket,
            template=template,
            stage=stage,
            stage_run=stage_run,
            language=office.settings.language,
            team_name=team.name if team else None,
            project_line=context.project_line(project, cwd, conventions=conventions),
            dossier=dossier.body if dossier else "",
            guidelines=guidelines,
            memories=known["memories"],
            similar=known["similar"],
            kb=known["kb"] if not doc_context else [],  # the Context block lists them, with how far to trust each
            approved=[f"{d.key} rev {d.approved_revision}" for d in documents if d.approved_revision],
            skills=office.skills.for_actor(actor, position),
            wake=wake,
            resumed=resumed,
            answered=answered,
            new_comments=new_comments,
            changes=changes,
            office_runs_tests=bool(command_list((project.profile if project else None) or {}, "test")),
            sources=sources,
            context=doc_context,
            recovery_note="\n\n".join(n for n in (main_note, await self._recovery_note(ticket, stage_run, wake, cwd)) if n),
            redo=redo,
            directives=await office.stages.directives(ticket),
            requirements_rev=next((d.approved_revision for d in documents if d.key == "requirements"), None),
            conventions=conventions,
        )

    async def _chat_memories_to_tell(
        self, session_key: str, resume: str | None, actor: Actor, query: str, project_id: str | None
    ) -> list[Memory]:
        """The memories that bear on these messages and are not in the chat's session yet (all of them for a new one)."""
        if resume is None:
            self._chat_memories.pop(session_key, None)
        told = self._chat_memories.setdefault(session_key, set())
        found = await self.office.memory.context_for(actor, query, project_id=project_id)
        memories = [m for m in found if (m.id, m.content) not in told]
        told.update((m.id, m.content) for m in memories)
        return memories

    async def _drop_seen(self, actor_id: str, ticket_id: int, gate: OfficeGate, status: RunStatus) -> None:
        """A change or a direction delivered mid-run (gate interrupt) needs no second wake."""
        office = self.office
        wake = await office.wakes.pending_for(actor_id, ticket_id)
        reasons = wake.payload.get("reasons", []) if wake else []
        if wake is None or not reasons:
            return
        # drop_unchanged: a reason coalesced (or a claim) during the awaits below keeps the wake.
        if status != RunStatus.PARKED and all(r.get("change") for r in reasons):
            if not await office.tickets.changes_after(ticket_id, gate.seen_change_id):
                await office.wakes.drop_unchanged(wake, "change already seen by the previous run")
        # A parked run keeps the direction in its session; a failed one may not have acted on it.
        elif status != RunStatus.FAILED and all(r.get("steer") for r in reasons) and not await office.tickets.comments_after(ticket_id, "steer", gate.seen_steer_id):
            await office.wakes.drop_unchanged(wake, "steer already delivered to the previous run")

    async def run_chat(self, wake: WakeRequest, run_id: str) -> RunStatus:
        """One chat turn: read the new messages, reply once. Work goes through proposed tickets."""
        office = self.office
        assert wake.conversation_id is not None
        actor = await office.org.get_actor(wake.actor_id)
        position = await office.org.get_position(actor.position_id)
        conv = await office.chat.get(wake.conversation_id)
        await office.runs.start(Run(id=run_id, actor_id=actor.id, kind=RunKind.CHAT, conversation_id=conv.id))
        status, error, usage, cost, session_id, tainted = RunStatus.FAILED, None, Usage(), 0.0, None, False
        error_kind: str | None = None
        chat_gate: OfficeGate | None = None
        try:
            project = await office.projects.get(conv.project_id) if conv.project_id else None
            # Chat turns only have read tools, so they may look around the project folder itself.
            if project and project.path:
                cwd = Path(project.path)
            else:
                cwd = office.settings.workspaces_dir / f"chat-{conv.id}"
                cwd.mkdir(parents=True, exist_ok=True)
            model = _model_for(office, actor, position)
            try:
                await office.providers.check_tools(model)
            except ValueError as exc:
                error = str(exc)
                await office.chat.post_system(conv.id, f"{actor.name} không trả lời được: {exc}")
                return status
            session_key = f"{actor.id}:c{conv.id}" + self._runtime_suffix(model)
            resume = await office.runs.get_session(session_key, str(cwd))
            since = await office.chat.last_actor_message_id(conv.id, actor.id)
            history = await office.chat.messages(conv.id, after_id=since) if since else await office.chat.messages(conv.id, limit=30)
            names = {a.id: a for a in await office.org.list_actors()}
            positions = {p.id: p.title for p in await office.org.list_positions()}
            lines = [_chat_line(m, names, positions) for m in history if not (m.author_kind == "actor" and m.author_id == actor.id)]
            members = ["You (the user)"] + [f"{names[a].name} ({positions[names[a].position_id]})" for a in conv.actor_ids if a in names]
            ticket_key = (await office.tickets.get(conv.ticket_id)).key if conv.ticket_id else None
            recent = [
                f"- {t.key} [{t.status.value}] {t.title} → {names[t.assignee_actor_id].name if t.assignee_actor_id in names else '-'}"
                for t in await office.tickets.list(limit=8, project_id=conv.project_id)
            ]
            # the team's MCP servers serve its chat too (the office works as one team)
            team_id = await office.teams.default_team_id()
            chat_mcp = await office.mcp_servers.for_run(await office.teams.get_team(team_id) if team_id else None, office.sourcehub.scope(None))
            spec = TurnSpec(
                run_id=run_id,
                prompt=context.chat_prompt(
                    conv.title,
                    conv.kind.value,
                    members,
                    lines[-40:] or ["(no new messages)"],
                    ticket_key,
                    recent,
                    project=context.project_line(project, str(cwd), chat=True),
                    memories=await self._chat_memories_to_tell(
                        session_key, resume, actor, " ".join(m.body for m in history[-5:]), conv.project_id
                    ),
                ),
                cwd=cwd,
                system_prompt=context.chat_system_prompt(
                    position,
                    actor,
                    language=office.settings.language,
                    skills=office.skills.for_actor(actor, position),
                    sources=await office.connections.source_lines(office.sourcehub.scope(None)),
                )
                # the office AI's direct chat is the start screen of the team UI: requests become tickets there
                + (context.COPILOT_CHAT_RULES_BLOCK if conv.kind.value == "dm" and actor.name == office.settings.ai_name else ""),
                model=model,
                effort=office.settings.ai_effort,
                tools=["Read", "Glob", "Grep"],
                coding_preset=False,  # chat never needs the coding preset: about half the base tokens
                resume_session_id=resume,
                internal_tools=[
                    BoundTool(t, ToolCtx(office, actor, position, run_id, conversation_id=conv.id, workspace=cwd))
                    for t in await self._offered(CHAT_TOOLS + KNOWLEDGE_TOOLS + DOCS_TOOLS + CHAT_WORK_TOOLS + CHAT_READ_TOOLS, None)
                ],
                mcp_servers=chat_mcp.servers if chat_mcp is not None else {},
                max_turns=12,
                hook_timeout_s=office.settings.approval_wait_s + 60,
                env=self._env(),
                live_key=session_key,  # the chat keeps one AI process while people talk: no start-up, answer streamed
            )
            gate = chat_gate = OfficeGate(office, actor, position, run_id, cwd)
            if chat_mcp is not None:
                gate.mcp_allowed = chat_mcp.allowed
            replies: list[str] = []

            async def collect(kind: str, payload: dict[str, Any]) -> None:
                if kind == "text_delta":  # the answer as it is written: shown live, the message comes when it is done
                    office.bus.publish("chat.delta", conversation_id=conv.id, run_id=run_id, text=payload.get("text") or "")
                elif kind == "tool_use":
                    replies.clear()  # only text after the last tool call is the reply
                    office.bus.publish("chat.delta", conversation_id=conv.id, run_id=run_id, text="", reset=True, tool=payload.get("tool"))
                elif kind == "text" and not payload.get("subagent"):
                    replies.append(payload["text"])

            result = await self._turn(spec, gate, extra_sink=collect)
            usage, cost, session_id, tainted = result.usage, result.cost_usd, result.session_id, gate.tainted
            if session_id:
                await office.runs.save_session(session_key, actor.id, session_id, str(cwd))
            reply = "\n\n".join(r.strip() for r in replies if r.strip()) or result.text.strip()
            if result.status == TurnStatus.RATE_LIMITED:
                await office.chat.post_system(conv.id, f"{actor.name} tạm dừng: đã chạm giới hạn sử dụng {office.providers.runtime_name(model)}.")
                error = "rate limited"
            elif result.status in (TurnStatus.ERROR, TurnStatus.MAX_TURNS):
                await office.chat.post_system(conv.id, f"{actor.name} gặp lỗi khi trả lời.")
                error = result.error or result.status.value
                error_kind = result.failure_kind
            else:
                if reply and reply != context.NO_REPLY:
                    await office.chat.post_actor(conv.id, actor, reply, meta={"run_id": run_id})
                if result.status == TurnStatus.CANCELLED:  # a person pressed stop: what was written so far stays
                    await office.chat.post_system(conv.id, f"Đã dừng {actor.name} theo yêu cầu.")
                status = RunStatus.SUCCEEDED
        except Exception as exc:
            log.exception("chat run %s crashed", run_id)
            error = f"{type(exc).__name__}: {exc}"
        finally:
            await office.runs.finish(
                run_id,
                status,
                session_after=session_id,
                usage=usage,
                cost_usd=cost,
                tainted=tainted,
                error=error,
                error_kind=error_kind,
                stats=chat_gate.stats.summary() if chat_gate else None,
            )
            await office.wakes.finish(run_id)
            await office.interactions.cancel_for_run(run_id)
        return status

    async def _rewake_if_answered(self, run_id: str, actor_id: str, ticket_id: int) -> None:
        """The user may answer while the run is still finishing; that answer must still wake the actor."""
        for item in await self.office.interactions.for_run(run_id):
            parked_or_question = item.kind in (
                InteractionKind.QUESTION,
                InteractionKind.ASK_COLLEAGUE,
                InteractionKind.APPROVE_AUTOMATION,
                InteractionKind.APPROVE_ACCESS,
                InteractionKind.ENV_ACCESS,
            ) or item.payload.get("parked")
            if item.status == InteractionStatus.ANSWERED and parked_or_question:
                await self.office.wakes.enqueue(
                    actor_id, WakeSource.INTERACTION, ticket_id=ticket_id, payload={"interaction_id": item.id}
                )

    def _env(self, actor: Any = None, position: Any = None) -> dict[str, str]:
        # Ticket folders live under the data dir, which may itself sit inside a git repo (e.g. a home folder
        # under version control). Stop git from walking up past the workspaces, so a `git commit` in a
        # scratch folder can never land in some enclosing repository.
        env = {"GIT_CEILING_DIRECTORIES": str(self.office.settings.workspaces_dir.resolve()), **without_office_venv()}
        # The AI's CLI (Kiro, Claude) is a Node program: it does not read the operating system's certificate store, so
        # on a network that inspects TLS it is given the same certificate authorities the office trusts.
        node_ca = node_ca_file(self.office.settings.data_dir)
        if node_ca:
            env["NODE_EXTRA_CA_CERTS"] = node_ca
        if actor is not None:
            # Commits are attributed to the employee who made them, not to the machine's git identity.
            name = f"{actor.name} ({position.title})" if position is not None else actor.name
            email = f"{handle(actor.name) or 'actor'}@minions.local"
            env.update(GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email, GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)
        return env

    async def _turn(self, spec: TurnSpec, gate: OfficeGate, *, extra_sink: Any = None) -> TurnResult:
        progressed = False
        running: dict[str, str] = {}  # call id → shell command not finished yet (named when a cut-off turn resumes)

        async def sink(kind: str, payload: dict[str, Any]) -> None:
            nonlocal progressed
            if kind == "text_delta":  # pieces of an answer being written: live only, the full text is logged as "text"
                progressed = True
                if extra_sink is not None:
                    await extra_sink(kind, payload)
                return
            if kind in PROGRESS_EVENTS:
                progressed = True
            if kind == "tool_use" and payload.get("tool") in SHELL_TOOLS and payload.get("id"):
                running[str(payload["id"])] = str((payload.get("input") or {}).get("command") or "")
            elif kind == "tool_result":
                running.pop(str(payload.get("id")), None)
            elif kind == "compacted":
                gate.rereads.forget()  # a short answer would point at content no longer in the context
                gate.stats.compactions += 1
            activity = await self.office.runs.event(spec.run_id, kind, payload)
            if gate.watchdog is not None:
                await gate.watchdog.observe(activity)
            if kind == "rate_limit":
                self.office.scheduler.observe_rate_limit(payload)
            if extra_sink is not None:
                await extra_sink(kind, payload)

        # A turn that fails for a passing reason is run again after a growing wait, all reasons sharing the same
        # tries (SI-38 BR-6): before doing anything (CLI start-up, SI-17), or on a network/API failure or a stall
        # even after the AI has worked; the latter resumes its session with a note. Other errors are not retried.
        delays = self.office.settings.transient_retry_delays_s
        runtime = self.office.providers.runtime_name(spec.model)
        watchdog: Watchdog | None = gate.watchdog
        guard: CommandGuard | None = spec.command_guard
        retries = 0
        spent, spent_cost = Usage(), 0.0  # tries cut off before this one: their tokens and cost are part of the turn

        def counted(result: TurnResult) -> TurnResult:
            result.usage, result.cost_usd = _add(spent, spent_cost, result)
            return result

        try:
            while True:
                progressed = False
                running.clear()
                watched = _CountingGate(gate)
                stall = asyncio.Event()
                if watchdog is not None:
                    watchdog.reset()
                    watchdog.on_stall = stall.set
                mark = guard.clock.now() if guard is not None else 0.0
                result = await self._run_once(spec, watched, sink, stall)
                result.usage.model = result.usage.model or spec.model or ""
                _price_cli_turn(result, spec.model)
                if result.status == TurnStatus.ERROR and failures.rate_limited(result.error):
                    # One place for both runtimes (Kiro's throttling text too): a rate limit waits for its reset in _settle,
                    # it is not a network failure to retry at once.
                    result.status = TurnStatus.RATE_LIMITED
                await self.office.runs.event(
                    spec.run_id,
                    "turn",
                    {
                        "status": result.status.value,
                        "usage": result.usage.model_dump(),
                        "effort": spec.effort,
                        "cost_usd": result.cost_usd,
                        "error": result.error,
                    },
                )
                if result.status != TurnStatus.ERROR:
                    return counted(result)
                worked = bool(progressed or watched.calls or _tokens(result.usage))
                kind = failures.classify(
                    result.error, progressed=worked, stalled=stall.is_set(), command_killed=guard is not None and guard.stopped_since(mark)
                )
                result.failure_kind, result.retries = kind.value, retries
                result.cut_command = next(reversed(running.values()), None) or None
                if kind not in failures.RETRIED or retries >= len(delays):
                    return counted(result)
                spent, spent_cost = _add(spent, spent_cost, result)
                if worked:
                    session = result.session_id or spec.resume_session_id
                    if session:
                        spec.resume_session_id = session
                        spec.prompt = failures.resume_prompt(result.cut_command)
                delay = delays[retries]
                retries += 1
                await self.office.runs.event(
                    spec.run_id,
                    "retry",
                    {"attempt": retries, "of": len(delays), "delay_s": delay, "error": result.error, "runtime": runtime, "kind": kind.value},
                )
                if not await self._wait_retry(spec.run_id, gate.ticket_id, delay):
                    return counted(TurnResult(status=TurnStatus.CANCELLED, error="stopped while waiting to retry"))
        finally:
            self._stopped.discard(spec.run_id)
            if watchdog is not None:
                watchdog.on_stall = None

    async def _run_once(self, spec: TurnSpec, gate: Any, sink: Any, stall: asyncio.Event) -> TurnResult:
        """One try of a turn. When the watchdog finds it stalled, the runtime process is stopped (when it still
        lives) and the try ends as an error; a runtime that does not return soon after is cancelled."""
        runtime = self.office.runtime
        turn = asyncio.create_task(runtime.run_turn(spec, gate, sink))
        stalled = asyncio.create_task(stall.wait())
        try:
            await asyncio.wait({turn, stalled}, return_when=asyncio.FIRST_COMPLETED)
            if turn.done():
                return turn.result()
            pid_of = getattr(runtime, "pid", None)
            alive = proctree.alive(pid_of(spec.run_id) if pid_of is not None else None)
            state = {True: "còn sống, dừng nó", False: "đã chết", None: "không rõ, dừng nó"}[alive]
            await self.office.runs.event(
                spec.run_id, "health", {"state": "stall_abort", "title": f"Kẹt: tiến trình {self.office.providers.runtime_name(spec.model)} {state} rồi tự thử lại"}
            )
            abort = getattr(runtime, "abort", None)
            if abort is not None and alive is not False:
                await abort(spec.run_id)
            try:
                result = await asyncio.wait_for(asyncio.shield(turn), ABORT_GRACE_S)
            except TimeoutError:
                result = TurnResult(status=TurnStatus.ERROR)
            if result.status in (TurnStatus.ERROR, TurnStatus.CANCELLED):
                result.status = TurnStatus.ERROR
                process = {True: "alive, stopped", False: "gone", None: "unknown, stopped"}[alive]
                result.error = f"stalled: no event for the stall threshold (runtime process {process}); {result.error or ''}".rstrip("; ")
            return result
        finally:
            stalled.cancel()
            if not turn.done():
                turn.cancel()
                with contextlib.suppress(BaseException):
                    await turn

    def yield_run(self, run_id: str) -> None:
        """Ask a ticket run to stop at its next tool call: the office restarts on merged code (AO-83)."""
        self._yielding.add(run_id)

    def yielding(self, run_id: str) -> bool:
        return run_id in self._yielding

    def stop(self, run_id: str) -> None:
        """Stop a run between two tries of a failed turn (the runtime has no process to interrupt then)."""
        self._stopped.add(run_id)
        if run_id in self._retry_waits:
            self._retry_waits[run_id].set()

    async def _wait_retry(self, run_id: str, ticket_id: int | None, delay: float) -> bool:
        """Wait before the next try; False when the run was stopped or its ticket paused meanwhile."""
        if run_id not in self._stopped:
            woken = self._retry_waits[run_id] = asyncio.Event()
            try:
                await asyncio.wait_for(woken.wait(), delay)
            except TimeoutError:
                pass
            finally:
                self._retry_waits.pop(run_id, None)
        if run_id in self._stopped:
            return False
        # The wait was long: read the ticket again, a person may have paused or taken it meanwhile.
        if ticket_id is not None:
            ticket = await self.office.tickets.get(ticket_id)
            if ticket.paused or ticket.checkout_run_id != run_id:
                return False
        return True

    async def _needs_disposition(self, result: TurnResult, ticket_id: int, run_id: str) -> bool:
        if result.status != TurnStatus.COMPLETED or run_id in self.office.stages.finished_runs:
            return False
        ticket = await self.office.tickets.get(ticket_id)
        waiting = (InteractionKind.QUESTION, InteractionKind.ENV_ACCESS)
        if ticket.stage and any(i.kind in waiting for i in await self.office.interactions.pending(run_id=run_id)):
            return False  # waiting for an answer: the office parks the ticket
        return ticket.status == S.IN_PROGRESS and ticket.checkout_run_id == run_id

    async def _settle(
        self, result: TurnResult, ticket: Ticket, run_id: str, actor_id: str, gate: OfficeGate, runtime: str = "Claude"
    ) -> tuple[RunStatus, str | None]:
        office = self.office
        if result.error:
            result.error = office.redact(result.error)  # it goes into ticket comments, which keep no secret (AO-98)
        current = await office.tickets.get(ticket.id)
        still_mine = current.status == S.IN_PROGRESS and current.checkout_run_id == run_id
        waiting = (InteractionKind.QUESTION, InteractionKind.ASK_COLLEAGUE, InteractionKind.APPROVE_AUTOMATION, InteractionKind.ENV_ACCESS)
        questions = [i for i in await office.interactions.pending(run_id=run_id) if i.kind in waiting]

        if result.status == TurnStatus.DEFERRED or (questions and still_mine):
            if still_mine:
                waiting = "approval of a tool call" if result.status == TurnStatus.DEFERRED else "an answer"
                await office.tickets.transition(
                    ticket.id, S.IN_REVIEW, by="office", run_id=run_id, comment=f"Đang chờ bạn: {waiting}."
                )
            return RunStatus.PARKED, None

        if result.status == TurnStatus.RATE_LIMITED:
            # The reset the runtime gave, else the wait the error text names, else the setting: never "now", or the
            # ticket runs again at once and loops (a reset already past is no reset).
            now = datetime.now(UTC)
            resets = result.rate_limit.resets_at if result.rate_limit else None
            if resets and resets > now.timestamp():
                not_before = datetime.fromtimestamp(resets, UTC)
            else:
                not_before = now + timedelta(seconds=failures.rate_limit_wait(result.error) or office.settings.rate_limit_wait_s)
            if still_mine:
                await office.tickets.transition(
                    ticket.id, S.TODO, by="office", run_id=run_id, comment=f"Tạm dừng: hết hạn mức {runtime}. Sẽ tự làm tiếp khi hạn mức được làm mới."
                )
            await office.wakes.enqueue(
                actor_id, WakeSource.MANUAL, ticket_id=ticket.id, payload={"retry": "rate_limit"}, not_before=not_before.isoformat(timespec="seconds")
            )
            return RunStatus.FAILED, "rate limited"

        if gate.yielded and result.status in (TurnStatus.COMPLETED, TurnStatus.CANCELLED):
            # Stopped at a tool call for the restart after a merge (AO-83): the session is kept, so the wake, held until
            # the office runs the new code, resumes it where it stopped.
            await self._fallback(current, run_id, YIELD_NOTE)
            await office.wakes.enqueue(actor_id, WakeSource.MANUAL, ticket_id=ticket.id, payload={"restart_yield": True})
            return RunStatus.CANCELLED, "dừng ở lần gọi tool kế tiếp để office khởi động lại"

        if result.status == TurnStatus.MAX_TURNS and await self._can_continue(run_id):
            # Out of steps for one run, not stuck: the session keeps the progress, so carry on in a fresh run.
            await self._fallback(current, run_id, "Hết số bước của một lượt; tự làm tiếp từ chỗ đang dở.", to=S.TODO)
            await self._continue_later(actor_id, ticket.id, run_id)
            return RunStatus.SUCCEEDED, "hết số bước của một lượt, đang làm tiếp"

        # a CLI that calls whatever its own settings say (Codex, Gemini CLI…) has no address to probe: no network wait
        api = office.providers.api_url(runtime) or failures.api_url(runtime, office.settings.network_probe_urls, os.environ)
        network = result.failure_kind == failures.FailureKind.NETWORK and api is not None
        if result.status == TurnStatus.ERROR and network and still_mine and not current.paused:
            # Out of retries for the network (AO-36): the ticket waits for the network and runs again by itself.
            result.error = failures.run_error(result.failure_kind, runtime, result.retries, result.error)
            not_before = datetime.now(UTC) + timedelta(seconds=office.settings.network_probe_s)
            await office.tickets.transition(
                ticket.id, S.TODO, by="office", run_id=run_id, comment=f"⏳ Chờ mạng, thử lại lúc {not_before.astimezone():%H:%M}. {result.error}"
            )
            await office.wakes.wait_network(
                actor_id,
                ticket.id,
                api=api,
                command=result.cut_command,
                not_before=not_before.isoformat(timespec="seconds"),
            )
            return RunStatus.FAILED, result.error

        if result.status == TurnStatus.ERROR and result.failure_kind == failures.FailureKind.AUTH and still_mine and not current.paused:
            # Signed out mid-run (AO-49): the ticket waits for a sign-in and runs again by itself, unless this run came
            # right out of such a wait: the CLI says it is signed in while the API refuses it, a person must look.
            sign_in = office.claude_login.sign_in_hint(runtime)
            result.error = failures.run_error(result.failure_kind, runtime, result.retries, result.error, sign_in=sign_in)
            if runtime == "Claude" and office.claude_login.credential() is not None:
                # the office's own token or key was refused: runs wait for a new one, never the owner's ~/.claude (AO-98 R-5)
                office.claude_login.mark_refused()
                if office.preflight is not None:
                    office.preflight.forget()
            if await self._after_sign_in(run_id):
                note = f"Lượt chạy lỗi: {result.error}. Lỗi đăng nhập lặp lại ngay sau khi {runtime} báo đã đăng nhập; office không chờ nữa, bạn kiểm tra tài khoản rồi bấm Thử lại."
                await office.tickets.transition(ticket.id, S.IN_REVIEW, by="office", run_id=run_id, comment=note)
                return RunStatus.FAILED, result.error
            probe_s = office.settings.network_probe_s
            note = f"Lượt chạy lỗi: {result.error}. 🔑 Chờ đăng nhập: office kiểm lại mỗi {int(probe_s)} giây và tự chạy tiếp khi {runtime} đã đăng nhập."
            await office.tickets.transition(ticket.id, S.TODO, by="office", run_id=run_id, comment=note)
            not_before = datetime.now(UTC) + timedelta(seconds=probe_s)
            await office.wakes.wait_sign_in(actor_id, ticket.id, runtime=runtime, not_before=not_before.isoformat(timespec="seconds"))
            return RunStatus.FAILED, result.error

        if result.status in (TurnStatus.ERROR, TurnStatus.CANCELLED, TurnStatus.MAX_TURNS):
            if result.status == TurnStatus.ERROR:
                result.failure_kind = result.failure_kind or failures.FailureKind.AI.value
                result.error = failures.run_error(result.failure_kind, runtime, result.retries, result.error)
            note = {
                TurnStatus.ERROR: f"Lượt chạy lỗi: {result.error}",
                TurnStatus.CANCELLED: "Lượt chạy đã bị dừng.",
                TurnStatus.MAX_TURNS: "Đã hết số bước nhiều lượt liền mà chưa xong; bạn xem tiến độ rồi nhắn hướng đi tiếp.",
            }[result.status]
            await self._fallback(current, run_id, note, to=S.IN_REVIEW if result.status == TurnStatus.MAX_TURNS else S.TODO)
            status = RunStatus.CANCELLED if result.status == TurnStatus.CANCELLED else RunStatus.FAILED
            if result.status == TurnStatus.MAX_TURNS:
                return status, "hết số bước nhiều lượt liền; chờ bạn xem"
            return status, result.error

        if still_mine:
            # The actor never chose a disposition even after the reminder: surface it to the human.
            await office.tickets.transition(
                ticket.id, S.IN_REVIEW, by="office", run_id=run_id, comment="Lượt chạy kết thúc mà chưa chốt trạng thái; bạn xem giúp."
            )
        elif current.status == S.TODO and run_id not in office.stages.finished_runs and not _scheduled(current):
            await self._continue_later(actor_id, ticket.id, run_id)
        office.stages.finished_runs.discard(run_id)
        return RunStatus.SUCCEEDED, None

    async def _streak(self, run_id: str) -> int:
        wake = await self.office.db.fetchone("SELECT payload_json FROM wake_requests WHERE run_id = ?", (run_id,))
        reasons = json.loads(wake["payload_json"]).get("reasons", []) if wake else []
        return max((int(r.get("continuation", 0)) for r in reasons), default=0)

    async def _after_sign_in(self, run_id: str) -> bool:
        """The run's wake was let go by a sign-in wait (WakeService.release_sign_in)."""
        wake = await self.office.db.fetchone("SELECT payload_json FROM wake_requests WHERE run_id = ?", (run_id,))
        return bool(wake and json.loads(wake["payload_json"]).get("after_sign_in"))

    async def _can_continue(self, run_id: str) -> bool:
        return await self._streak(run_id) < MAX_CONTINUATIONS

    async def _continue_later(self, actor_id: str, ticket_id: int, run_id: str) -> None:
        """`todo` means "made progress, will continue": schedule the continuation (a few times in a row at most,
        then it waits for a human or another event)."""
        run = await self.office.runs.get(run_id)
        streak = await self._streak(run_id)
        if streak >= MAX_CONTINUATIONS or run is None:
            return
        not_before = (datetime.now(UTC) + timedelta(seconds=20)).isoformat(timespec="seconds")
        await self.office.wakes.enqueue(
            actor_id, WakeSource.CONTINUATION, ticket_id=ticket_id, payload={"continuation": streak + 1}, not_before=not_before
        )

    async def _fallback(self, ticket: Ticket, run_id: str, note: str, to: TicketStatus = S.TODO) -> None:
        try:
            current = await self.office.tickets.get(ticket.id)
            if current.status == S.IN_PROGRESS and current.checkout_run_id == run_id:
                await self.office.tickets.transition(ticket.id, to, by="office", run_id=run_id, comment=note)
            else:
                await self.office.tickets.add_comment(ticket.id, note, author_kind="system", author_id=None)
        except OfficeError:
            log.exception("could not record fallback for %s", ticket.key)

    async def _new_comments(self, actor_id: str, actor_name: str, ticket_id: int, run_id: str) -> tuple[list, bool]:
        """Comments since the actor's last run on the ticket, and whether this is its first run. The first run gets
        what people wrote before it (SI-39); system notices reach it through SI-41, not here."""
        since = await self.office.runs.previous_start(actor_id, ticket_id, run_id)
        comments = await self.office.tickets.comments(ticket_id, limit=200)
        if since is None:
            return [c for c in comments if c.author_kind == "user"], True
        fresh = [c for c in comments if c.created_at >= since and c.author_id != actor_name and c.author_kind != "system"]
        # What the office wrote about a failed turn ("Lượt chạy lỗi: … chưa đăng nhập, chạy kiro-cli login") is for
        # people. Read as a comment, the AI takes it for the present state and stops to wait for somebody.
        failed = [c for c in fresh if c.author_id == "office"]
        fresh = [c for c in fresh if c.author_id != "office"]
        if failed:
            fresh.append(Comment(id=0, ticket_id=ticket_id, author_kind="system", author_id="office", created_at=failed[-1].created_at, body=PAST_FAILURE))
        return fresh, False

    async def _answered(self, wake: WakeRequest) -> list:
        ids = [r["interaction_id"] for r in wake.payload.get("reasons", []) if r.get("interaction_id")]
        items = [await self.office.interactions.get(i) for i in ids]
        return [i for i in items if i.status == InteractionStatus.ANSWERED]


def _edit_notifier(office: Any, folder: Path, ref: str) -> Any:
    """Tells an IDE showing this workspace (web/workspace_api.py) that the AI changed a file, so an open file that has
    no unsaved edit reloads and the Changes view refreshes: people and the AI work in the same folder."""
    pending: dict[str, str] = {}  # tool call id → path relative to the workspace
    base = folder.resolve()

    async def sink(kind: str, payload: dict[str, Any]) -> None:
        if kind == "tool_use" and payload.get("tool") in EDIT_TOOLS and payload.get("id"):
            raw = (payload.get("input") or {}).get("file_path") or (payload.get("input") or {}).get("notebook_path")
            if raw:
                target = (base / str(raw)).resolve()
                if target.is_relative_to(base):
                    pending[str(payload["id"])] = target.relative_to(base).as_posix()
        elif kind == "tool_result":
            path = pending.pop(str(payload.get("id")), None)
            if path and not payload.get("error"):
                office.bus.publish("workspace.changed", ref=ref, path=path, by="ai")

    return sink


def _chat_line(m: Any, actors: dict[str, Any], positions: dict[str, str]) -> str:
    if m.author_kind == "user":
        who = "User"
    elif m.author_kind == "actor" and m.author_id in actors:
        a = actors[m.author_id]
        who = f"{a.name} ({positions.get(a.position_id, '')})"
    else:
        who = "System"
    return f"[{who}] {m.body}"


PAST_FAILURE = (
    "An earlier turn on this ticket ended with an error of the machine or the connection (sign-in, network, start-up), "
    "not of the ticket. You are running now, so that is over: do not report it, do not wait for anybody because of "
    "it, do not set the ticket to in_review for it. Continue the work of the stage."
)


class _CountingGate:
    """The run's gate, counting tool calls: a turn that reached one has started working."""

    def __init__(self, gate: OfficeGate) -> None:
        self.gate = gate
        self.calls = 0

    async def before_tool(self, tool: str, args: dict[str, Any], tool_use_id: str | None) -> Any:
        self.calls += 1
        return await self.gate.before_tool(tool, args, tool_use_id)

    async def after_tool(self, tool: str, args: dict[str, Any], result: Any) -> str | None:
        return await self.gate.after_tool(tool, args, result)


def _model_for(office: Office, actor: Actor, position: Position) -> str:
    """The office AI runs on ai_model wherever it works; other actors keep their own or their position's model."""
    if actor.name == office.settings.ai_name and office.settings.ai_model:
        return office.settings.ai_model
    return actor.model or position.model or office.settings.default_model


def _price_cli_turn(result: TurnResult, model: str) -> None:
    """A turn on a CLI other than Kiro (AO-70 BR-5) that reported no cost: its tokens priced from the table, marked
    estimated; no tokens, or a model the table does not price → the cost is not measurable, never 0."""
    profile = profile_of(model)
    if profile is None or profile == KIRO or result.cost_usd:
        return
    price = pricing.price_of(cli_model(result.usage.model))
    if result.usage.unmeasured or price is None:
        result.usage.cost_unmeasured = True
        return
    result.cost_usd = pricing.estimate(result.usage.model_copy(update={"model": cli_model(result.usage.model)}))
    result.usage.cost_estimated = True


def _scheduled(ticket: Ticket) -> bool:
    """A ticket with no workflow waits for its date (AO-92 "Đang hẹn"); with a workflow the date is a deadline."""
    return ticket.stage is None and ticket.due_at is not None and ticket.due_at > local_now().date().isoformat()


def _tokens(usage: Usage) -> int:
    return usage.total()


def _with_live(usage: Usage, cost: float, live: Usage) -> tuple[Usage, float]:
    """The run's tokens: the runtime's final count, plus what it reported while running in tries that ended with no
    count (a crash, an error: AO-48 BR-3), that part priced from the table."""
    gap = Usage(**{k: max(0, getattr(live, k) - getattr(usage, k)) for k in LIVE_KEYS}, model=usage.model or live.model)
    if not gap.total():
        return usage, cost
    total = Usage(
        **{k: getattr(usage, k) + getattr(gap, k) for k in LIVE_KEYS}, credits=usage.credits, model=gap.model,
        unmeasured=usage.unmeasured, cost_unmeasured=usage.cost_unmeasured, cost_estimated=usage.cost_estimated,
    )  # fmt: skip
    return total, cost + pricing.estimate(gap)


def _add(usage: Usage, cost: float, result: TurnResult) -> tuple[Usage, float]:
    u = result.usage
    return (
        Usage(
            input_tokens=usage.input_tokens + u.input_tokens,
            output_tokens=usage.output_tokens + u.output_tokens,
            cache_read_tokens=usage.cache_read_tokens + u.cache_read_tokens,
            cache_write_tokens=usage.cache_write_tokens + u.cache_write_tokens,
            cache_write_5m_tokens=usage.cache_write_5m_tokens + u.cache_write_5m_tokens,
            credits=round(usage.credits + u.credits, 4),
            model=u.model or usage.model,
            unmeasured=usage.unmeasured or u.unmeasured,  # one turn not measured: the run's total is not either
            cost_unmeasured=usage.cost_unmeasured or u.cost_unmeasured,
            cost_estimated=usage.cost_estimated or u.cost_estimated,
        ),
        cost + result.cost_usd,
    )

