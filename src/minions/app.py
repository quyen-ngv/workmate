"""Composition root: builds every service once and wires them together."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import threading
import time
from datetime import UTC, datetime
from importlib import resources
from typing import Any

import yaml

from minions.adapters import _http as adapter_http
from minions.config import Settings
from minions.core import http as core_http
from minions.core.events import EventBus
from minions.domain import toolchains
from minions.domain.chat import MessageKind
from minions.domain.cli_agents import KIRO, PROFILES
from minions.domain.errors import NotFound, PolicyDenied
from minions.domain.ids import new_id
from minions.domain.knowledge import SkillRef, SkillScope
from minions.domain.org import Actor, Position
from minions.domain.team import LOCAL_OWNER_ID
from minions.domain.work import Interaction, InteractionKind, Priority, ProjectAccess
from minions.engine.executor import Executor
from minions.engine.reaper import reap_orphans
from minions.engine.scheduler import Scheduler
from minions.engine.timers import run_skill_curator, run_timers
from minions.engine.workspace import WorkspaceManager
from minions.runtimes.acp import AcpRuntime
from minions.runtimes.base import AgentRuntime
from minions.runtimes.claude_sdk import ClaudeSdkRuntime
from minions.runtimes.kiro_acp import KiroAcpRuntime
from minions.runtimes.openai_compat import OpenAICompatRuntime
from minions.runtimes.router import RuntimeRouter
from minions.runtimes.session_store import DbSessionStore
from minions.security.audit import AuditLog
from minions.security.policy import FOLDER_MODE_RULE, PolicyEngine
from minions.security.redact import RedactFilter, Redactor
from minions.services import docflow
from minions.services.access import AccessService
from minions.services.approvals_recheck import ApprovalRecheck
from minions.services.automations import AutomationService
from minions.services.budget import Budget
from minions.services.chat import ChatService
from minions.services.ci_main import MainCiTickets
from minions.services.claude_login import CONFIG_DIR as CLAUDE_CONFIG_DIR
from minions.services.claude_login import ClaudeLogin
from minions.services.codeintel import CodeIntelService
from minions.services.connections import ConnectionService
from minions.services.crosscheck import CrossCheckService
from minions.services.doccontext import DocContext
from minions.services.docrepo import DocRepoService
from minions.services.docs import DocService
from minions.services.external_wait import ExternalWaitWatcher
from minions.services.infra import InfraService
from minions.services.interactions import InteractionService
from minions.services.jira import JiraMirror
from minions.services.knowledge import KnowledgeService
from minions.services.learning import LearnService
from minions.services.links import LinkService
from minions.services.local_models import LocalModels
from minions.services.logs import LogService
from minions.services.mcp_servers import McpServerService
from minions.services.mcp_tokens import McpTokenService
from minions.services.memory import MemoryService
from minions.services.merges import MergeService
from minions.services.model_catalog import ModelCatalog
from minions.services.network_wait import NetworkWaitService
from minions.services.notices import ChatNotifier
from minions.services.org import OrgService
from minions.services.preflight import Preflight
from minions.services.projects import ProjectService
from minions.services.proposals import ProposalService
from minions.services.providers import ProviderService
from minions.services.prwatch import PullRequestWatcher
from minions.services.restart import RestartService
from minions.services.review import ReviewService
from minions.services.rules import RuleService
from minions.services.runs import RunService
from minions.services.selfimprove import EXIT_REQUESTED, SelfImproveService
from minions.services.skills import SkillService, split_front_matter
from minions.services.sourcehub import SourceHub
from minions.services.sources import SourceService
from minions.services.stages import StageService
from minions.services.teams import TeamService
from minions.services.tickets import TicketService
from minions.services.ui_preview import UiPreviewService
from minions.services.wakes import WakeService
from minions.services.webhooks import WebhookService
from minions.services.workspace_care import WorkspaceCare
from minions.store import Database

log = logging.getLogger(__name__)

HARD_EXIT_DB_S = 5.0  # what the hard exit gives office.db to close before the process goes
MERGE_POLL_S = 0.5  # how often the hard exit looks whether the merge it waits for has ended


class Office:
    def __init__(self, settings: Settings, *, runtime: AgentRuntime | None = None) -> None:
        self.settings = settings
        toolchains.configure(settings.data_dir)  # <data>/toolchains/*.yaml add or replace language packs
        self.db = Database(settings.db_path)
        self.bus = EventBus()
        self.redact = Redactor()
        self._log_filter = RedactFilter(self.redact)
        self.claude_login = ClaudeLogin(settings.data_dir, self.redact)  # the office's own Claude sign-in (AO-98)
        self.claude_login.token()  # registered with the redactor before any log line could hold it
        self.claude_login.api_key()
        self.audit = AuditLog(self.db, self.redact)
        self.policy = PolicyEngine(
            protected_dirs=[
                settings.data_dir / "office.db",
                settings.config_path,
                settings.data_dir / "secrets",
                settings.data_dir / CLAUDE_CONFIG_DIR,  # the CLI may keep sign-in data there (AO-98 CD-2)
                settings.data_dir / "skills",  # edited only through skill tools (versioned), never directly
                settings.data_dir / "automations",  # changed only through automation_save (reviewed by the user)
                settings.data_dir / "rules",  # team rules: changed only through the rules service (owners approve)
            ],
            claude_config_dir=self.claude_login.config_dir,
        )
        self.org = OrgService(self.db)
        self.wakes = WakeService(self.db)
        self.tickets = TicketService(self.db, self.wakes, self.bus, key_prefix=settings.key_prefix)
        self.waits = self.tickets.waits  # stretches of time a ticket waits, with the reason (AO-47)
        self.interactions = InteractionService(self.db, self.wakes, self.bus)
        self.approvals = ApprovalRecheck(self)
        self.runs = RunService(self.db, self.bus, self.redact)
        self.chat = ChatService(self.db, self.bus, self.org, self.wakes, max_unattended=settings.max_unattended_agent_messages)
        self.projects = ProjectService(self.db, self.bus, forbidden=[settings.data_dir, *self.policy.protected])
        self.memory = MemoryService(self.db, self.bus, self.redact)
        self.skills = SkillService(
            settings.data_dir / "skills",
            self.bus,
            self.db,
            stale_days=settings.skill_stale_days,
            archive_days=settings.skill_archive_days,
        )
        self.automations = AutomationService(self, settings.data_dir / "automations")
        self.merges = MergeService(self)
        self.self_improve = SelfImproveService(self)
        self.workspaces = WorkspaceManager(settings.workspaces_dir)
        self.workspace_care = WorkspaceCare(self)
        self.budget = Budget(self)
        self.teams = TeamService(self.db, self.bus)
        self.stages = StageService(self)
        self.jira = JiraMirror(self)
        self.rules = RuleService(self, settings.data_dir / "rules")
        self.prs = PullRequestWatcher(self)
        self.external_wait = ExternalWaitWatcher(self)  # jobs external checks started, asked about until they end (AO-56)
        self.network_wait = NetworkWaitService(self)  # tickets waiting for the network run again once it is back (AO-36)
        self.review = ReviewService(self)
        self.access = AccessService(self)
        self.knowledge = KnowledgeService(self)
        self.learning = LearnService(self)  # one cheap run after a ticket is done proposes what to keep (AO-78)
        self.infra = InfraService(self)
        self.logs = LogService(self)
        self.ui = UiPreviewService(self)  # the ticket's temporary app for UI screenshots (SI-23)
        self.proposals = ProposalService(self)  # lists of proposed tickets approved in one go (SI-24)
        self.sources = SourceService(self)  # what a ticket's description points to and what the AI read of it (SI-39)
        core_http.configure(settings.ca_bundle)
        adapter_http.set_tls(core_http.ssl_context)  # adapters verify TLS with what the office trusts
        self.connections = ConnectionService(self)  # accounts on outside systems (Jira, Confluence, Bitbucket, GitHub…)
        self.providers = ProviderService(self)  # model providers over the OpenAI API: "<connection id>:<model>" (AO-69)
        self.model_catalog = ModelCatalog(settings.data_dir)  # the models' prices and context from models.dev (AO-101)
        self.local_models = LocalModels(self)  # LLM servers on this machine, offered as a connection (AO-101)
        self.codeintel = CodeIntelService(self)  # the code index, the code graph and the service map
        self.webhooks = WebhookService(self)  # events pushed by code hosts (POST /hooks/<connection>)
        self.ci_main = MainCiTickets(self)  # red CI on a project's main branch becomes a quick ticket (AO-39)
        self.projects.office = self  # a project is bound to a code-host connection and indexed after it is saved
        docflow.configure(settings.doc_pack_path)  # a pack that is not valid stops the office here, with every problem listed
        self.sourcehub = SourceHub(self)  # documents of outside systems, through whatever is connected
        self.docs = DocService(self)  # Doc Core: documents checked against the standard pack, sources pinned
        self.links = LinkService(self)  # typed links between tickets, read from the documents or added by people
        self.docrepo = DocRepoService(self)  # every document as a Markdown file in a git folder, kept in step both ways
        self.teams.pack_of = self.docs.pack_of  # a ticket's flows and gates come from the pack its layers give
        self.crosscheck = CrossCheckService(self)  # the AI comparison of documents that must agree
        self.doccontext = DocContext(self)  # what the office knows around a ticket's documents: context, impact, memory
        self.mcp_tokens = McpTokenService(self)  # personal tokens of the read-only MCP server for IDEs (web/mcp_api.py)
        self.mcp_servers = McpServerService(self)  # outside MCP servers attached to a team's AI (secrets stored apart)
        self.gates: dict[str, Any] = {}  # run id → OfficeGate of a running ticket run (tools adjust it live)
        self.runtime: AgentRuntime = runtime or RuntimeRouter(
            ClaudeSdkRuntime(cli_path=settings.claude_cli_path, session_store=DbSessionStore(self.db), login_env=self.claude_login.env),
            KiroAcpRuntime(cli_path=settings.kiro_cli_path, engine=settings.kiro_engine),
            OpenAICompatRuntime(self.providers.resolve, DbSessionStore(self.db)),
            is_provider=self.providers.is_provider,
            clis={p.prefix: AcpRuntime(p) for p in PROFILES.values() if p != KIRO},  # Codex, Gemini CLI… over ACP (AO-70)
        )
        # sign-in and API checked before each ticket run (AO-49); a runtime given by a test has no CLI to ask
        self.preflight: Preflight | None = Preflight(self) if runtime is None and settings.preflight_enabled else None
        self.executor = Executor(self)
        self.scheduler = Scheduler(self, settings.max_concurrent_runs)
        self.restart = RestartService(self)  # "Khởi động lại khi rảnh" asked by a person (AO-41)
        self.notifier = ChatNotifier(self)
        self.telegram: Any = None  # channels.telegram.TelegramBridge once a bot token is configured
        self._tasks: list[asyncio.Task[None]] = []
        # the office asks to stop (self-improvement: restart on new code); `minions serve` exits with exit_code
        self.exit_requested = asyncio.Event()
        self.exit_code = 0

    async def open(self) -> None:
        for handler in logging.getLogger().handlers:  # a secret a run printed never reaches a log file (AO-98)
            handler.addFilter(self._log_filter)
        await self.db.open()
        default = await self.projects.ensure_default()
        self.chat.default_project_id = default.id
        self.tickets.default_team = self.teams.default_team_id  # one team: a ticket that names none is its
        await self.teams.adopt_orphans()
        await self.mcp_servers.move_to_connections()  # MCP servers kept in a team's settings → Connections
        await self.providers.refresh()
        await self.docs.load_profiles()
        await self.skills.load()

    async def start(self, *, schedule: bool = True) -> None:
        """Open the store, recover orphaned runs, mirror events into chat and start scheduling."""
        await self.open()
        recovered = await reap_orphans(self)
        pruned = await DbSessionStore(self.db).prune()
        if pruned:
            log.info("dropped %d entries of transcripts no session uses", pruned)
        await self.automations.reap()
        if recovered:
            log.warning("recovered %d orphaned run(s)", recovered)
        if withdrawn := await self.interactions.cancel_for_closed_tickets():
            log.info("withdrew %d pending card(s) of closed tickets", withdrawn)
        await self.waits.end_unheld()  # the scheduler opens them again on its first tick if they still hold (AO-47)
        for project in await self.projects.list():
            if project.one_at_a_time is None:  # queued under the old default (on): "Chạy từng ticket một" is off now
                await self.tickets.release_queue(project.id)
        await self.start_notifier()
        if schedule:
            self._tasks.append(asyncio.create_task(self.scheduler.run_forever(), name="scheduler"))
            self._tasks.append(asyncio.create_task(run_timers(self), name="timers"))
            self._tasks.append(asyncio.create_task(self._self_improve_loop(), name="self-improve"))
            self._tasks.append(asyncio.create_task(self.restart.run_forever(), name="restart"))
            # the mirror asks each cycle whether a tracker is connected: one added later is mirrored without a restart
            self._tasks.append(asyncio.create_task(self.jira.run_forever(), name="jira"))
            self._tasks.append(asyncio.create_task(self.prs.run_forever(), name="pull-requests"))
            self._tasks.append(asyncio.create_task(self.external_wait.run_forever(), name="external-jobs"))
            self._tasks.append(asyncio.create_task(self.network_wait.run_forever(), name="network-wait"))
            self._tasks.append(asyncio.create_task(self.access.run_forever(), name="access-expiry"))
            self._tasks.append(asyncio.create_task(self.workspace_care.run_forever(), name="workspace-sweep"))
            self._tasks.append(asyncio.create_task(run_skill_curator(self), name="skills-curate"))
            self._tasks.append(asyncio.create_task(self.learning.run_forever(), name="learn-after-ticket"))
            if self.settings.doc_sweep_s > 0:
                self._tasks.append(asyncio.create_task(self.docs.run_forever(self.settings.doc_sweep_s), name="doc-sweep"))
            if self.settings.index_sweep_s > 0:
                self._tasks.append(asyncio.create_task(self.codeintel.run_forever(self.settings.index_sweep_s), name="index-sweep"))
            if self.docrepo.enabled:
                self._tasks.append(asyncio.create_task(self.docrepo.run_forever(), name="docs-repo"))

    def request_exit(self, code: int) -> None:
        self.exit_code = code
        self.exit_requested.set()
        # from this file on `minions supervise` gives the process a minute to exit, then kills its tree (AO-86)
        signal = {"code": code, "pid": os.getpid(), "at": datetime.now(UTC).isoformat()}
        try:
            (self.settings.data_dir / EXIT_REQUESTED).write_text(json.dumps(signal), encoding="utf-8")
        except OSError as exc:
            log.warning("could not write %s: %s", EXIT_REQUESTED, exc)

    async def _self_improve_loop(self, every_s: float = 20.0) -> None:
        try:
            await self.self_improve.after_start()
        except Exception:
            log.exception("self-improvement: reading the last restart failed")
        while not self.exit_requested.is_set():
            try:
                await self.self_improve.tick()
            except Exception:
                log.exception("self-improvement tick failed")
            await asyncio.sleep(every_s)

    async def start_notifier(self) -> None:
        ready = asyncio.Event()
        self._tasks.append(asyncio.create_task(self.notifier.run(ready), name="notifier"))
        await ready.wait()

    async def _answer_access(self, item: Interaction, response: dict[str, Any], *, by: str) -> Interaction:
        """A read-only project becomes writable (git worktree or direct edits) when the user approves. The project
        changes before the card resolves, so the actor woken by the answer already works with the new access."""
        access = str(response.get("access") or "")
        if response.get("approved") and item.status.value == "pending":
            if access not in item.payload.get("options", []):
                raise PolicyDenied("Chọn một trong các cách được đề xuất trên thẻ")
            project = await self.projects.get(item.payload["project_id"])
            await self.projects.update(
                project.id, name=project.name, path=project.path, access=ProjectAccess(access), description=project.description
            )
            await self.audit.record("project:access", "granted", actor_id=item.actor_id, target=project.name, detail={"access": access, "by": by})
        return await self.interactions.resolve(item.id, {"approved": bool(response.get("approved")), "access": access or None}, by=by)

    async def start_telegram(self, token: str) -> None:
        """Mirror the office into a Telegram forum group (see channels/telegram.py)."""
        from minions.channels.telegram import BotApi, TelegramBridge

        self.redact.register(token)
        self.telegram = TelegramBridge(self, BotApi(token))
        ready = asyncio.Event()
        self._tasks.append(asyncio.create_task(self.telegram.run(ready), name="telegram"))
        await ready.wait()

    async def stop_telegram(self) -> None:
        """Stop the Telegram bridge (to switch to another bot or turn Telegram off) without stopping the office."""
        for task in [t for t in self._tasks if t.get_name() == "telegram"]:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            self._tasks.remove(task)
        if self.telegram is not None:
            await self.telegram.api.close()
            self.telegram = None

    async def close(self, *, hard_exit_s: float | None = None) -> None:
        """Stop everything. `hard_exit_s` (`minions serve`): the process exits with `exit_code` that many seconds after
        closing began even if it hangs, never while a merge writes to git (AO-86: an index thread kept it alive 10 min)."""
        if hard_exit_s is not None:
            self._exit_after(hard_exit_s)
        self.codeintel.stop()
        await self.scheduler.shutdown()
        await self.automations.shutdown()
        await self.merges.close()
        await self.ui.close()
        for task in self._tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()
        close_runtime = getattr(self.runtime, "close", None)
        if close_runtime is not None:
            await close_runtime()  # live chat processes (runtimes/claude_sdk.py)
        if self.telegram is not None:
            await self.telegram.api.close()
        await self.connections.close()
        self.codeintel.close()
        await self.access.close()
        await self.db.close()
        for handler in logging.getLogger().handlers:
            handler.removeFilter(self._log_filter)

    def _exit_after(self, seconds: float) -> None:
        loop = asyncio.get_running_loop()

        def hard_exit() -> None:
            while self.merges.merging():  # a merge cut halfway leaves main half written (Owner, AO-86 CD-2)
                time.sleep(MERGE_POLL_S)
            log.warning("the office did not stop within %ss: exiting with code %s", seconds, self.exit_code)
            # office.db closed cleanly when the loop still turns; a write left half done is rolled back at the next open
            with contextlib.suppress(Exception):
                asyncio.run_coroutine_threadsafe(self.db.close(), loop).result(timeout=HARD_EXIT_DB_S)
            for handler in logging.getLogger().handlers:
                handler.flush()
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(self.exit_code)

        timer = threading.Timer(seconds, hard_exit)
        timer.daemon = True  # a process that exits by itself does not wait for it
        timer.start()

    async def _project_of(self, ticket_id: int | None) -> Any:
        if ticket_id is None:
            return None
        ticket = await self.tickets.get(ticket_id)
        if not ticket.project_id:
            return None
        project = await self.projects.get(ticket.project_id)
        return None if project.is_default else project

    async def permissions_recheck(self, *, project_id: str | None = None, actor_id: str | None = None) -> int:
        """Approve the pending tool cards a wider permission now allows; never fails the change itself."""
        try:
            return await self.approvals.run(project_id=project_id, actor_id=actor_id)
        except Exception:
            log.exception("could not re-check pending approvals")
            return 0

    async def answer(self, interaction_id: str, response: dict[str, Any], *, by: str = "user") -> Interaction:
        """Resolve anything waiting for the user. Ticket proposals become real tickets here, and an approval
        can be remembered as an "always allow" rule for that actor (like Claude Code's permission prompt).

        The interaction is always resolved FIRST: resolving is atomic, so a double click (or two clients)
        gets a 409 instead of creating a second ticket, rule or automation run."""
        item = await self.interactions.get(interaction_id)
        if item.kind == InteractionKind.APPROVE_TOOL and response.get("approved") and response.get("remember"):
            rule = str(response["remember"]).strip()
            offered = {s["rule"] for s in item.payload.get("suggestions", [])}
            if rule not in offered:
                raise PolicyDenied("Chỉ được ghi nhớ một trong các luật được đề xuất")
            resolved = await self.interactions.resolve(interaction_id, response, by=by)
            if rule == FOLDER_MODE_RULE:
                # "allow everything in the code folder": the project's mode, not a rule
                ticket = await self.tickets.get(item.ticket_id) if item.ticket_id else None
                if ticket and ticket.project_id:
                    await self.projects.set_permissions(ticket.project_id, mode="folder")
                    await self.audit.record("permission:project", "changed", actor_id=item.actor_id, target=ticket.project_id, detail={"by": by, "to": {"mode": "folder"}})
                    await self.permissions_recheck(project_id=ticket.project_id)
                return resolved
            project = await self._project_of(item.ticket_id)
            if project is not None:
                # Like Claude Code: "don't ask again for this command in this project".
                await self.projects.set_permissions(project.id, allow_rules=[*project.allow_rules, rule])
                await self.audit.record("permission:allow_rule", "added", actor_id=item.actor_id, target=rule, detail={"by": by, "project": project.id})
                await self.permissions_recheck(project_id=project.id)
            elif item.actor_id:
                await self.org.add_allow_rule(item.actor_id, rule)
                await self.audit.record("permission:allow_rule", "added", actor_id=item.actor_id, target=rule, detail={"by": by})
                self.bus.publish("team.changed")
                await self.permissions_recheck(actor_id=item.actor_id)
            return resolved
        if item.kind == InteractionKind.APPROVE_AUTOMATION:
            return await self._answer_automation(item, response, by=by)
        if item.kind == InteractionKind.APPROVE_ACCESS:
            return await self._answer_access(item, response, by=by)
        if item.kind == InteractionKind.APPROVE_STAGE:
            return await self.stages.answer_gate(item, response, by=by)
        if item.kind == InteractionKind.WAIVE_CHECK:
            return await self.stages.answer_waive(item, response, by=by)
        if item.kind == InteractionKind.ROUND_LIMIT:
            return await self.stages.answer_rounds(item, response, by=by)
        if item.kind == InteractionKind.CI_RED:
            return await self.stages.answer_ci(item, response, by=by)
        if item.kind == InteractionKind.EXTERNAL_TIMEOUT:
            return await self.stages.answer_external(item, response, by=by)
        if item.kind == InteractionKind.ENV_ACCESS:
            return await self.access.answer(item, response, by=by)
        if item.kind == InteractionKind.PROPOSE_TICKETS:
            return await self.proposals.answer(item, response, by=by)
        if item.kind == InteractionKind.REVIEW_LEARNED:
            return await self.learning.answer(item, response, by=by)
        if item.kind == InteractionKind.QUESTION:  # anyone may answer; who did is kept
            response = {**response, "answered_by": await self.teams.name_of(by)}
        if item.kind != InteractionKind.CONFIRM_TICKET:
            return await self.interactions.resolve(interaction_id, response, by=by)
        p = item.payload
        if not response.get("confirmed"):
            resolved = await self.interactions.resolve(interaction_id, {"confirmed": False}, by=by)
            if p.get("conversation_id"):
                await self.chat.post_system(p["conversation_id"], f"Đã bỏ đề xuất ticket: {p['title']}")
            return resolved
        await self.interactions.resolve(interaction_id, {"confirmed": True}, by=by)
        parent = await self.tickets.get(p["parent"]) if p.get("parent") else None
        ticket = await self.tickets.create(
            str(response.get("title") or p["title"]),
            description=str(response.get("description") or p.get("description", "")),
            type=str(p.get("type") or "task"),
            priority=Priority(p.get("priority", "medium")),
            assignee_actor_id=p["assignee_id"],
            parent_id=parent.id if parent else None,
            created_by=p.get("proposed_by", "user"),
            origin_conversation_id=p.get("conversation_id"),
        )
        resolved = await self.interactions.set_response(interaction_id, {"confirmed": True, "ticket_key": ticket.key})
        if p.get("conversation_id"):
            await self.chat.post_system(
                p["conversation_id"],
                f"{ticket.key} · {ticket.title} — đã tạo, giao cho {p['assignee']}",
                kind=MessageKind.TICKET,
                meta={"ticket_key": ticket.key, "status": ticket.status.value, "event": "created"},
            )
        return resolved

    async def guidelines_for(self, ticket: Any, project: Any, stage: str) -> list[str]:
        """Team guidelines in effect for a stage (rules service, P2). Empty until rules exist."""
        compiled = await self.rules.compile(ticket=ticket, project=project, stage=stage)
        return compiled.guideline_lines()

    async def ensure_ai(self) -> Actor:
        """The single AI engineer every team works with (created on first need from the engineer template)."""
        actor = await self.org.find_actor(self.settings.ai_name)
        if actor is not None:
            return actor
        position = await self.org.find_position("engineer")
        engineers = [a for a in await self.org.list_actors() if position is not None and a.position_id == position.id]
        if engineers:  # the AI of an older name ("Copilot"): renamed, with its chat, so its history stays
            old = engineers[0]
            await self.db.execute("UPDATE actors SET name = ?, config_json = ? WHERE id = ?", (self.settings.ai_name, old.model_copy(update={"name": self.settings.ai_name}).model_dump_json(), old.id))
            await self.db.execute("UPDATE conversations SET title = ? WHERE kind = 'dm' AND title = ?", (self.settings.ai_name, old.name))
            self.bus.publish("team.changed")
            return await self.org.get_actor(old.id)
        if position is None:
            folder = resources.files("minions.templates.positions")
            data = position_template((folder / "engineer.yaml").read_text(encoding="utf-8"))
            position = await self.org.create_position(Position(id=new_id("pos"), **data))
        actor = await self.org.hire(position.id, self.settings.ai_name, emoji="🤖", model=self.settings.ai_model)
        self.bus.publish("team.changed")
        return actor

    async def post_user_message(self, conversation_id: str, body: str, *, user_id: str = LOCAL_OWNER_ID) -> Any:
        """A person writes in a chat. In a ticket's own room (a ticket running through stages), the message is also
        a comment on the ticket: the AI hears it in its stage session (running: at its next wake)."""
        conv = await self.chat.get(conversation_id)
        ticket = None
        if conv.ticket_id:
            try:
                ticket = await self.tickets.get(conv.ticket_id)
            except NotFound:
                ticket = None
        if ticket is None or not ticket.stage:
            return await self.chat.post_user(conversation_id, body, user_id=user_id)
        message = await self.chat.post_user(conversation_id, body, user_id=user_id, wake=False)
        await self.tickets.add_comment(ticket.id, body, author_kind="user", author_id=await self.teams.name_of(user_id))
        self.scheduler.kick()
        return message

    async def _answer_automation(self, item: Interaction, response: dict[str, Any], *, by: str) -> Interaction:
        approved = bool(response.get("approved"))
        if approved:
            self.automations.check_review(item.payload)
        resolved = await self.interactions.resolve(item.id, {"approved": approved}, by=by)
        if approved:
            automation = await self.automations.approve(
                item.payload["automation_id"], item.payload["fingerprint"], first_at=item.payload.get("first_at"), by=by
            )
        else:
            automation = await self.automations.set_enabled(item.payload["automation_id"], False, by=by)
        conv = item.payload.get("conversation_id")
        if conv:
            text = f"Đã duyệt automation {automation.name}" if approved else f"Đã từ chối automation {automation.name}"
            await self.chat.post_system(conv, text)
        if approved and response.get("run_now", True) and automation.id not in self.automations.running_ids:
            self.automations.start(automation, "manual")
        if approved and automation.ticket_id:
            await self.stages.external_passed(automation.ticket_id, "script", by=by, note=f"automation {automation.name} đã được duyệt")
        return resolved

    async def install_default_skills(self, *, update: bool = False) -> list[str]:
        installed = []
        root = resources.files("minions.templates") / "skills"
        for folder in sorted(root.iterdir(), key=lambda f: f.name):
            if not folder.is_dir() or folder.name.startswith(("_", ".")):
                continue
            ref = SkillRef(scope=SkillScope.SHARED, name=folder.name)
            if not update and self.skills.exists(ref):
                continue
            meta, body = split_front_matter((folder / "SKILL.md").read_text(encoding="utf-8"))
            await self.skills.save(ref, str(meta.get("description", folder.name)), body, author="office", commit=False)
            for path, text in _walk_files(folder):
                await self.skills.save_file(ref, path, text, author="office", commit=False)
            installed.append(folder.name)
        if installed:
            await self.skills.commit(f"office: install standard skills ({', '.join(installed)})", "office")
        return installed


def position_template(text: str) -> dict[str, Any]:
    """A position template's YAML."""
    return yaml.safe_load(text)


def _walk_files(folder: Any, prefix: str = "") -> list[tuple[str, str]]:
    files: list[tuple[str, str]] = []
    for item in sorted(folder.iterdir(), key=lambda f: f.name):
        rel = f"{prefix}{item.name}"
        if item.is_dir():
            files += _walk_files(item, rel + "/")
        elif item.name != "SKILL.md":
            files.append((rel, item.read_text(encoding="utf-8")))
    return files
