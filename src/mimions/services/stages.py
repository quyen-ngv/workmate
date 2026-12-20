"""The stage state machine of a ticket: start → (work → checks → gate)* → done.

- A stage is worked in its own session (stage_runs row; attempt increases on retry, reject or reopen).
- `complete()` runs the stage's checks (machine-verified, never self-reported); when they pass it opens the
  stage's gate (a card anyone may answer) or moves straight on.
- Gate answers come back through `answer_gate()`: approve → next stage; reject → the same stage again with
  the reviewer's note. External gates (PR merged, automation approved) move on through `external_passed()`.
- The status people see (`status()`) is derived from runs, wakes and pending interactions, never stored.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mimions.domain import ci
from mimions.domain import directives as cd
from mimions.domain.errors import Conflict, InvalidTransition, NotFound, OfficeError
from mimions.domain.ids import utcnow
from mimions.domain.run import Usage, WakeSource
from mimions.domain.stage import (
    STAGE_STATUS_VI,
    STAGE_TITLES,
    UNWAIVABLE,
    StageDef,
    StageOutcome,
    StageRun,
    StageStatus,
    StageTemplate,
    Step,
)
from mimions.domain.work import Interaction, InteractionKind, Ticket, TicketStatus

from . import external_checks, external_wait, test_scope
from .checks import CheckResult, CheckRunner, review_acs, ui_evidence
from .docflow import same_road
from .external_checks import WAITING
from .review import gate_items
from .selfimprove import BY as SELF_IMPROVE_BY

if TYPE_CHECKING:
    from mimions.app import Office

AUTO_PR_FLOWS = ("code", "quick")  # flows whose stage pr the office does itself (AO-27)
AUTO_PR_WAIT_S = 600  # how long the office waits for the build run to let go of the ticket
log = logging.getLogger(__name__)
S = TicketStatus
WAITING_KINDS = (
    InteractionKind.QUESTION.value,
    InteractionKind.APPROVE_STAGE.value,
    InteractionKind.APPROVE_TOOL.value,
    InteractionKind.APPROVE_ACCESS.value,
    InteractionKind.APPROVE_AUTOMATION.value,
    InteractionKind.ASK_COLLEAGUE.value,
    InteractionKind.ENV_ACCESS.value,
    InteractionKind.WAIVE_CHECK.value,
    InteractionKind.ROUND_LIMIT.value,
    InteractionKind.CI_RED.value,
    InteractionKind.EXTERNAL_TIMEOUT.value,
)
# cards a new stage run withdraws: they belong to one run (its gate, its waivers, its rounds, its CI rounds, its jobs)
RUN_CARDS = (InteractionKind.APPROVE_STAGE, InteractionKind.WAIVE_CHECK, InteractionKind.ROUND_LIMIT, InteractionKind.CI_RED, InteractionKind.EXTERNAL_TIMEOUT)
ROUND_SUMMARY_MAX = 500  # what the round-limit card keeps of the summary the AI sent with each round


SPAWN_CHOICES = ("drop", "restore", "flows")  # what an approver chooses for the tasks of a breakdown


ANYONE = "mọi người"  # who a card waits for: anyone may answer it
NO_WORKFLOW_TITLE = "Không quy trình"  # the stage name of a ticket that never started a workflow (AO-92)
STEER = re.compile(r"🧭 Chỉ dẫn từ (.+?): (.*)", re.DOTALL)  # the comment `steer` writes


class StageError(OfficeError):
    code = 422


def _remarks_text(remarks: list[dict[str, Any]]) -> str:
    """Remarks on single items as lines under a note."""
    return "".join(f"\n- {r['doc']}{' · ' + r['item'] if r.get('item') else ''}: {r['text']}" for r in remarks)


def stage_title(stage_id: str | None) -> str:
    return STAGE_TITLES.get(stage_id, stage_id) if stage_id else NO_WORKFLOW_TITLE


class StageService:
    def __init__(self, office: Office) -> None:
        self.office = office
        self.checks = CheckRunner(office)
        self.finished_runs: set[str] = set()  # runs that finished (or left) their stage: no auto-continuation

    # ---- start --------------------------------------------------------------------------------------

    async def start(
        self,
        ref: int | str,
        *,
        template: str,
        by: str,
        team_id: str | None = None,
        owner_user_id: str | None = None,
        mode: str | None = None,
    ) -> Ticket:
        office = self.office
        ticket = await office.tickets.get(ref)
        if ticket.stage:
            raise Conflict(f"{ticket.key} đã ở giai đoạn {ticket.stage}")
        team_id = team_id or ticket.team_id or await office.teams.default_team_id(create=True)  # one team: its workflows and gates
        probe = ticket.model_copy(update={"stage_template": template, "team_id": team_id})
        tpl = await office.teams.template(probe)
        if tpl is None or not tpl.stages:
            raise StageError(f"Không có mẫu giai đoạn '{template}'")
        first = tpl.stages[0]
        ai = await office.ensure_ai()
        # sub-tickets never queue: they are part of the work of their root ticket (SI-31)
        project_id = ticket.project_id if ticket.parent_id is None else None
        queued = (await office.projects.get(project_id)).runs_one_at_a_time if project_id else False
        async with office.db.tx() as tx:  # one write lock: two starts in one project cannot both find it free
            await tx.execute(
                "UPDATE tickets SET stage = ?, stage_template = ?, team_id = ?, owner_user_id = COALESCE(?, owner_user_id), "
                "mode = COALESCE(?, mode), paused = 0, updated_at = ? WHERE id = ?",
                (first.id, tpl.name, team_id, owner_user_id, mode, utcnow(), ticket.id),
            )
            if queued and project_id:
                await office.tickets.queue_behind(tx, ticket.id, project_id)
        await self._open_run(ticket.id, first.id)
        await self.conversation_of(await office.tickets.get(ticket.id))
        await office.tickets.add_comment(ticket.id, f"Bắt đầu quy trình '{tpl.name}': {self._route(tpl)}", author_kind="system", author_id=None)
        if ticket.assignee_actor_id != ai.id:
            ticket = await office.tickets.assign(ticket.id, ai.id, by=by)
        else:
            await office.wakes.enqueue(ai.id, WakeSource.ASSIGNMENT, ticket_id=ticket.id, payload={"stage": first.id})
        await office.audit.record("stage:start", "started", ticket_id=ticket.id, target=tpl.name, detail={"by": by})
        return await self._publish(ticket.id)

    async def conversation_of(self, ticket: Ticket) -> str:
        """The ticket's own room (group chat linked to the ticket = one Telegram topic). Created on first need and
        used as the ticket's origin conversation, so every notice, question and gate card lands there."""
        office = self.office
        ai = await office.ensure_ai()
        room = await office.chat.ticket_room(ticket, [ai.id], by="office", create=True, title=f"{ticket.key} · {ticket.title}")
        assert room is not None
        if not ticket.origin_conversation_id:
            await office.db.execute("UPDATE tickets SET origin_conversation_id = ? WHERE id = ?", (room.id, ticket.id))
        return room.id

    async def known(self, ticket: Ticket, actor: Any) -> dict[str, Any]:
        """What the team already knows that bears on this ticket: memories and similar earlier tickets."""
        office = self.office
        query = f"{ticket.title} {ticket.description[:400]}"
        memories = await office.memory.context_for(actor, query, project_id=ticket.project_id)
        kb = await office.knowledge.for_ticket(ticket)
        similar: list[dict[str, Any]] = []
        seen: set[str] = {ticket.key}
        hits = await office.memory.history(actor, query, limit=20)
        extra = await office.sources.search_text(ticket)  # titles of the ticket's sources (SI-39)
        if extra:
            hits += await office.memory.history(actor, extra, limit=10)
        for hit in hits:
            key = hit.get("ticket_key")
            if not key or key in seen:
                continue
            seen.add(key)
            with contextlib.suppress(NotFound):
                other = await office.tickets.get(key)
                similar.append({"key": other.key, "title": other.title, "status": other.status.value, "snip": hit.get("snip", "")})
            if len(similar) >= 3:
                break
        return {"memories": memories, "similar": similar, "kb": kb}

    async def post_known(self, ticket: Ticket, known: dict[str, Any]) -> None:
        """Show people what the AI starts from, so a wrong assumption is corrected before any question is asked."""
        memories, similar, kb = known["memories"], known["similar"], known.get("kb") or []
        if not memories and not similar and not kb:
            return
        lines = ["📚 Mình đã biết (sai thì sửa giúp mình ngay ở đây):"]
        lines += [f"- [{i.kind}{'' if i.status == 'verified' else ', ' + i.status}] {i.title}: {i.content[:200]}" for i in kb[:8]]
        lines += [f"- {m.content}" for m in memories[:8]]
        if similar:
            lines.append("Việc tương tự trước đây:")
            lines += [f"- {s['key']} · {s['title']} ({s['status']})" for s in similar]
        conv = ticket.origin_conversation_id or await self.conversation_of(ticket)
        await self.office.chat.post_system(conv, "\n".join(lines))

    def _route(self, tpl: StageTemplate) -> str:
        return " → ".join(stage_title(s.id) + (" ✋" if s.gate else "") for s in tpl.stages)

    # ---- stage runs -----------------------------------------------------------------------------------

    async def _open_run(self, ticket_id: int, stage: str) -> StageRun:
        # A new stage run (next stage, redo, retry, reopen, switch, new attempt) makes every open gate card stale,
        # every request to waive a check (a waiver holds for one run only) and the round-limit card (rounds start at 0).
        for item in await self.office.interactions.pending(ticket_id=ticket_id):
            if item.kind in RUN_CARDS:
                await self.office.interactions.cancel(item.id)
        row = await self.office.db.fetchone(
            "SELECT COALESCE(MAX(attempt), 0) AS n FROM stage_runs WHERE ticket_id = ? AND stage = ?", (ticket_id, stage)
        )
        attempt = int(row["n"] if row else 0) + 1
        cur = await self.office.db.execute(
            "INSERT INTO stage_runs(ticket_id, stage, attempt, started_at) VALUES (?, ?, ?, ?)", (ticket_id, stage, attempt, utcnow())
        )
        return await self.get_run(int(cur.lastrowid or 0))

    async def get_run(self, stage_run_id: int) -> StageRun:
        row = await self.office.db.fetchone("SELECT * FROM stage_runs WHERE id = ?", (stage_run_id,))
        if not row:
            raise NotFound(f"stage run {stage_run_id} not found")
        return _stage_run(row)

    async def current_run(self, ticket: Ticket) -> StageRun | None:
        if not ticket.stage:
            return None
        row = await self.office.db.fetchone(
            "SELECT * FROM stage_runs WHERE ticket_id = ? AND stage = ? ORDER BY id DESC LIMIT 1", (ticket.id, ticket.stage)
        )
        return _stage_run(row) if row else None

    async def ensure_run(self, ticket: Ticket) -> StageRun:
        """The open stage run for the ticket's current stage (a new attempt when the last one finished)."""
        current = await self.current_run(ticket)
        if current is not None and current.finished_at is None:
            return current
        if current is not None and current.outcome == StageOutcome.COMPLETED.value and await self._waits_outside(ticket):
            # Done and waiting for an outside gate (PR review/merge, automation approval): follow-up work such as
            # review fixes continues in the same attempt and session.
            return current
        assert ticket.stage
        return await self._open_run(ticket.id, ticket.stage)

    async def _waits_outside(self, ticket: Ticket) -> bool:
        try:
            stage = await self.stage_def(ticket)
        except OfficeError:
            return False
        if not stage.gate:
            return False
        return (await self.office.teams.gate_policy(ticket, stage.gate)).external

    async def waits_for_card(self, ticket: Ticket) -> bool:
        """Done and waiting for a gate card (the stage's gate or gate rules): comments wait for the answer."""
        current = await self.current_run(ticket)
        if current is None or current.outcome != StageOutcome.COMPLETED.value or await self._waits_outside(ticket):
            return False
        return any(
            i.kind == InteractionKind.APPROVE_STAGE and i.payload.get("stage") == ticket.stage
            for i in await self.office.interactions.pending(ticket_id=ticket.id)
        )

    async def runs(self, ticket_id: int) -> list[StageRun]:
        rows = await self.office.db.fetchall("SELECT * FROM stage_runs WHERE ticket_id = ? ORDER BY id", (ticket_id,))
        return [_stage_run(r) for r in rows]

    async def add_usage(self, stage_run_id: int, usage: Usage, cost: float, session_id: str | None) -> None:
        run = await self.get_run(stage_run_id)
        total: dict[str, Any] = {k: int(run.usage.get(k) or 0) + int(getattr(usage, k)) for k in Usage.model_fields if k not in ("model", "credits")}
        total["credits"] = round(float(run.usage.get("credits") or 0) + usage.credits, 4)
        total["model"] = usage.model or run.usage.get("model") or ""
        await self.office.db.execute(
            "UPDATE stage_runs SET usage_json = ?, cost_usd = cost_usd + ?, session_id = COALESCE(?, session_id) WHERE id = ?",
            (json.dumps(total), cost, session_id, stage_run_id),
        )

    async def set_rules(self, stage_run_id: int, rule_refs: list[str]) -> None:
        await self.office.db.execute("UPDATE stage_runs SET rules_json = ? WHERE id = ?", (json.dumps(rule_refs), stage_run_id))

    # ---- steps ---------------------------------------------------------------------------------------

    async def set_steps(self, stage_run_id: int, texts: list[str]) -> list[Step]:
        run = await self.get_run(stage_run_id)
        done = {s.text: s for s in run.steps if s.done}
        steps = [done.get(t.strip(), Step(text=t.strip())) for t in texts if t.strip()]
        if not steps:
            raise StageError("Cần ít nhất một bước")
        await self._save_steps(stage_run_id, steps, run.ticket_id)
        return steps

    async def step_done(self, stage_run_id: int, index: int, note: str = "") -> list[Step]:
        run = await self.get_run(stage_run_id)
        if not 1 <= index <= len(run.steps):
            raise StageError(f"Không có bước {index} (có {len(run.steps)} bước)")
        run.steps[index - 1] = Step(text=run.steps[index - 1].text, done=True, note=note.strip())
        await self._save_steps(stage_run_id, run.steps, run.ticket_id)
        return run.steps

    async def _save_steps(self, stage_run_id: int, steps: list[Step], ticket_id: int) -> None:
        await self.office.db.execute(
            "UPDATE stage_runs SET steps_json = ? WHERE id = ?", (json.dumps([s.model_dump() for s in steps], ensure_ascii=False), stage_run_id)
        )
        self.office.bus.publish("ticket.steps", ticket_id=ticket_id, stage_run_id=stage_run_id, steps=[s.model_dump() for s in steps])

    async def last_review(self, ticket_id: int) -> list[dict[str, Any]]:
        """Medium/high findings of the last finished stage run that was reviewed (the build stage, read at pr)."""
        for run in reversed(await self.runs(ticket_id)):
            check = next((c for c in run.checks if c.get("id") == "review_clean"), None)
            if run.stage == "build" and run.finished_at and run.outcome == StageOutcome.COMPLETED.value and check is not None:
                return gate_items(check.get("data"))
        return []

    async def review_acs(self, ticket_id: int) -> list[dict[str, str]]:
        """AC [review] items from the latest requirements and handoff, for the gate card and the pr pane."""
        requirements = await self.office.tickets.get_document(ticket_id, "requirements")
        if requirements is None:
            return []
        handoff = await self.office.tickets.get_document(ticket_id, "handoff")
        return review_acs(requirements.body, handoff.body if handoff else "")

    async def ui_evidence(self, ticket_id: int) -> list[dict[str, Any]]:
        """AC [ui] items with their screenshots and the reasons none could be taken (SI-23): for the check, the pr
        pane, the gate card and the PR description. ACs come from the requirements, or the plan (quick workflow)."""
        office = self.office
        doc = await office.tickets.get_document(ticket_id, "requirements") or await office.tickets.get_document(ticket_id, "plan")
        if doc is None:
            return []
        handoff = await office.tickets.get_document(ticket_id, "handoff")
        return ui_evidence(doc.body, handoff.body if handoff else "", await office.tickets.work_products(ticket_id))

    async def save_review(self, stage_run_id: int, review: dict[str, Any]) -> None:
        await self.office.db.execute("UPDATE stage_runs SET review_json = ? WHERE id = ?", (json.dumps(review, ensure_ascii=False), stage_run_id))

    # ---- complete → checks → gate ----------------------------------------------------------------------

    async def template_of(self, ticket: Ticket) -> StageTemplate:
        tpl = await self.office.teams.template(ticket)
        if tpl is None:
            raise StageError(f"{ticket.key} không chạy theo quy trình giai đoạn")
        return tpl

    async def stage_def(self, ticket: Ticket) -> StageDef:
        tpl = await self.template_of(ticket)
        stage = tpl.stage(ticket.stage)
        if stage is None:
            raise StageError(f"{ticket.key}: giai đoạn '{ticket.stage}' không có trong mẫu {tpl.name}")
        return stage

    async def complete(
        self, ticket_id: int, *, run_id: str, summary: str, workspace: Path | None, waive: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """Called by the AI (stage_complete). Returns what happened: failed checks, a gate opened, or the next stage.

        `waive`: failing checks the AI asks to skip, each with a reason. Each becomes a card a person answers; the AI
        never waives a check itself."""
        office = self.office
        ticket = await office.tickets.get(ticket_id)
        stage = await self.stage_def(ticket)
        if await self._round_cards(ticket.id):
            raise StageError("Đã hết vòng sửa check: đang chờ người trả lời thẻ hết vòng, check không chạy. Kết thúc lượt.")
        srun = await self.ensure_run(ticket)
        check_ids = await self._check_ids(ticket, stage)
        results = await self.checks.run(ticket, stage, srun, workspace=workspace, run_id=run_id, only=check_ids, summary=summary)
        results = _apply_waivers(results, srun.waivers)
        await office.db.execute(
            "UPDATE stage_runs SET checks_json = ? WHERE id = ?", (json.dumps([r.model_dump() for r in results], ensure_ascii=False), srun.id)
        )
        failed = [r for r in results if r.failed]
        waiting = [r for r in results if r.status == WAITING]
        # one event per call, not per check: the eval counts the rounds a stage took (AO-32)
        if run_id:
            await office.runs.event(run_id, "stage_complete", {"stage": stage.id, "failed": [r.id for r in failed]})
        if not failed and waiting:
            return await self._wait(ticket, waiting, results, run_id=run_id)
        if failed:
            # the client's tool did not answer: nothing for the AI to fix, the office asks a person on a card (AO-37)
            tool_failed = {r.id: r for r in failed if r.data.get(external_checks.TOOL_ERROR)}
            out: dict[str, Any] = {
                "ok": False, "failed": [r.model_dump() for r in failed if r.id not in tool_failed], "checks": [r.model_dump() for r in results],
            }  # fmt: skip
            asks = [w for w in waive or [] if w.get("check") not in tool_failed] + [_tool_card(r) for r in tool_failed.values()]
            asked, refused = await self._request_waivers(ticket, stage, srun, asks, failed, run_id=run_id)
            if tool_failed:
                out["tool_failed"] = list(tool_failed)
            if asked:
                out["waive_requested"] = asked
                await self._set_status(ticket.id, S.IN_REVIEW, run_id=run_id, comment=f"Chờ người duyệt xin miễn check: {', '.join(asked)}.")
                await self._publish(ticket.id)
            if refused:
                out["waive_refused"] = refused
            if asked:  # a round asking a person to waive is not counted: a person is called already (R-2)
                out["round"] = {"n": len(srun.rounds), "limit": self.round_limit(ticket)}
            else:
                out["round"] = await self._add_round(ticket, stage, srun, failed, summary, run_id=run_id)
            return out
        return await self.finish(ticket, stage, srun, summary, results, run_id=run_id, workspace=workspace)

    async def finish(
        self, ticket: Ticket, stage: StageDef, srun: StageRun, summary: str, results: list[CheckResult], *, run_id: str | None, workspace: Path | None
    ) -> dict[str, Any]:
        """Every check passed: close the stage run, then open its gate or move to the next stage. Called by `complete`, and
        by the external-check watcher when the last job it waited for passed (no AI run then: run_id None)."""
        office = self.office
        await office.db.execute(
            "UPDATE stage_runs SET finished_at = ?, outcome = ?, summary = ? WHERE id = ?",
            (utcnow(), StageOutcome.COMPLETED.value, summary.strip()[:4000], srun.id),
        )
        if run_id:
            self.finished_runs.add(run_id)
        project = await office.projects.get(ticket.project_id) if ticket.project_id else None
        compiled = await office.rules.compile(ticket=ticket, project=project, stage=stage.id)
        await office.tickets.add_comment(
            ticket.id, f"✅ Xong giai đoạn {stage_title(stage.id)}: {summary.strip()[:1500]}", author_kind="actor", author_id=office.settings.ai_name
        )
        extra = await self._gate_rules(compiled.gates, workspace, project)
        if extra and not stage.gate:
            item = await self._open_gate(ticket, stage, "rules", summary, results, run_id=run_id, extra=extra)
            await self._set_status(ticket.id, S.IN_REVIEW, run_id=run_id, comment=None)
            await self._publish(ticket.id)
            return {"ok": True, "gate": "rules", "interaction_id": item.id, "checks": [r.model_dump() for r in results]}
        if stage.gate:
            policy = await office.teams.gate_policy(ticket, stage.gate)
            if policy.external:
                await self._set_status(ticket.id, S.IN_REVIEW, run_id=run_id, comment=self._external_note(stage.gate))
                await self._publish(ticket.id)
                return {"ok": True, "gate": stage.gate, "external": True, "checks": [r.model_dump() for r in results]}
            item = await self._open_gate(ticket, stage, stage.gate, summary, results, run_id=run_id)
            await self._set_status(ticket.id, S.IN_REVIEW, run_id=run_id, comment=None)
            await self._publish(ticket.id)
            return {"ok": True, "gate": stage.gate, "interaction_id": item.id, "checks": [r.model_dump() for r in results]}
        nxt = await self.advance(ticket.id, by=office.settings.ai_name, run_id=run_id)
        return {"ok": True, "advanced_to": nxt.stage, "done": nxt.status == S.DONE, "checks": [r.model_dump() for r in results]}

    # ---- jobs started by external checks (AO-56) ----------------------------------------------------------------------

    async def _wait(self, ticket: Ticket, waiting: list[CheckResult], results: list[CheckResult], *, run_id: str | None) -> dict[str, Any]:
        """The other checks passed and the client's tool runs the jobs of `waiting`: the AI's turn ends here, the ticket
        stays in progress without a run, and the watcher (services/external_wait.py) carries the stage on."""
        office = self.office
        if run_id:
            self.finished_runs.add(run_id)
            await office.tickets.release(ticket.id, run_id)
        for result in waiting:
            await office.tickets.add_comment(ticket.id, external_wait.waiting_line(result.id, result.data), author_kind="system", author_id=None)
        await self._publish(ticket.id)
        return {"ok": True, "waiting": [r.id for r in waiting], "checks": [r.model_dump() for r in results]}

    async def finish_waited(self, ticket_id: int, stage_run_id: int) -> dict[str, Any] | None:
        """Finish the stage once none of its checks is failed or waiting any more (a job passed, a person waived the
        check). None while something is left."""
        office = self.office
        ticket = await office.tickets.get(ticket_id)
        srun = await self.get_run(stage_run_id)
        if srun.finished_at or ticket.stage != srun.stage:
            return None
        results = _apply_waivers([CheckResult.model_validate(c) for c in srun.checks], srun.waivers)
        if any(r.failed or r.status == WAITING for r in results):
            return None
        await office.db.execute("UPDATE stage_runs SET checks_json = ? WHERE id = ?", (json.dumps([r.model_dump() for r in results], ensure_ascii=False), srun.id))
        root = await office.tickets.root_of(ticket.id)
        workspace = office.settings.workspaces_dir / root.key
        summary = next((str(e.get("summary") or "") for e in srun.waiting.values()), "")
        stage = await self.stage_def(ticket)
        return await self.finish(ticket, stage, srun, summary, results, run_id=None, workspace=workspace if workspace.exists() else None)

    async def external_red(self, ticket_id: int, stage_run_id: int, result: CheckResult, summary: str) -> dict[str, Any]:
        """A job the office waited for failed: one round like a failed stage_complete (AO-23), and the AI is woken with
        the issues, unless that round reached the limit (a person is called on a card then)."""
        office = self.office
        ticket = await office.tickets.get(ticket_id)
        stage = await self.stage_def(ticket)
        srun = await self.get_run(stage_run_id)
        await office.tickets.add_comment(ticket.id, f"🔴 {result.id}: {result.summary}", author_kind="system", author_id=None)
        round_info = await self._add_round(ticket, stage, srun, [result], summary, run_id=None)
        if not round_info.get("card") and ticket.assignee_actor_id:
            payload = {"stage": ticket.stage, "external": result.id, "summary": result.summary, "issues": result.detail or "", "round": round_info["n"], "limit": round_info["limit"]}
            await office.wakes.enqueue(ticket.assignee_actor_id, WakeSource.COMMENT, ticket_id=ticket.id, payload=payload)
            office.scheduler.kick()
        await self._publish(ticket.id)
        return round_info

    async def external_card(self, ticket_id: int, stage_run_id: int, result: CheckResult) -> Interaction:
        """The job ran past its deadline, or the tool could not answer about it: a person chooses to wait one more
        deadline, waive the check or start the job again. The AI is not woken."""
        office = self.office
        ticket = await office.tickets.get(ticket_id)
        payload = {
            "ticket": ticket.key,
            "title": ticket.title,
            "stage": ticket.stage,
            "stage_title": stage_title(ticket.stage or ""),
            "stage_run_id": stage_run_id,
            "check": result.id,
            "reason": result.summary,
        }
        item = await office.interactions.create(InteractionKind.EXTERNAL_TIMEOUT, payload, ticket_id=ticket.id)
        note = f"⛔ {result.id}: {result.summary}. Cần người chọn: chờ thêm một hạn, miễn check hoặc kích lại."
        await self._set_status(ticket.id, S.IN_REVIEW, run_id=None, comment=note)
        await self._publish(ticket.id)
        return item

    async def answer_external(self, item: Interaction, response: dict[str, Any], *, by: str) -> Interaction:
        """A person answers the card of a job past its deadline: `choice` wait (one more deadline, same job), waive (the
        check counts as passed) or again (a new job for the same commit)."""
        office = self.office
        if item.kind != InteractionKind.EXTERNAL_TIMEOUT or item.ticket_id is None:
            raise StageError("Không phải thẻ chờ công cụ ngoài")
        ticket = await office.tickets.get(item.ticket_id)
        srun = await self.current_run(ticket)
        if ticket.stage != item.payload.get("stage") or srun is None or srun.id != item.payload.get("stage_run_id"):
            await office.interactions.cancel(item.id)
            raise Conflict(f"{ticket.key} đã sang lượt khác của giai đoạn: thẻ chờ công cụ ngoài hết hiệu lực")
        choice = str(response.get("choice") or "")
        if choice not in external_wait.CHOICES:
            raise StageError("Chọn một trong: wait (chờ thêm một hạn), waive (miễn check), again (kích lại)")
        note = str(response.get("note") or "").strip()
        name = await office.teams.name_of(by)
        resolved = await office.interactions.resolve(item.id, {"choice": choice, "note": note, "by_name": name, "at": utcnow()}, by=by)
        check_id = str(item.payload["check"])
        await office.audit.record("stage:external", choice, ticket_id=ticket.id, target=f"{ticket.key}:{check_id}", detail={"by": by, "by_name": name, "note": note})
        if choice == external_wait.WAIVE:
            await self.waive(ticket.id, check_id, str(item.payload.get("reason") or "") + (f" (ghi chú: {note})" if note else ""), by=by, via="card")
            await self.finish_waited(ticket.id, srun.id)
            return resolved
        result = await office.external_wait.again(ticket, srun.id, check_id) if choice == external_wait.AGAIN else await office.external_wait.extend(srun.id, check_id)
        if result.status == WAITING:
            await self._set_status(ticket.id, S.IN_PROGRESS, run_id=None, comment=external_wait.waiting_line(check_id, result.data))
        else:
            await self.external_card(ticket.id, srun.id, result)
        await self._publish(ticket.id)
        return resolved

    async def directives(self, ticket: Ticket) -> list[cd.Directive]:
        """The ticket's binding directives (AO-18), read from what is already kept and never changes: the note of
        every answered gate card (not the remarks on single items) and every steer, in the order they were given.
        Not a directive: the note of a gate the office passed by itself (self-improve) and of the knowledge gate,
        where the note picks the items to keep."""
        db = self.office.db
        found: list[tuple[str, int, int, tuple[str, str, str]]] = []
        rows = await db.fetchall(
            "SELECT rowid AS seq, payload_json, response_json, resolved_at FROM interactions "
            "WHERE ticket_id = ? AND kind = ? AND status = 'answered' AND COALESCE(resolved_by, '') != ?",
            (ticket.id, InteractionKind.APPROVE_STAGE.value, SELF_IMPROVE_BY),
        )
        for r in rows:
            response = json.loads(r["response_json"] or "{}")
            gate = json.loads(r["payload_json"] or "{}").get("gate") or ""
            if gate == "knowledge":
                continue
            verb = "duyệt" if response.get("approved") else "trả lại"
            item = (str(response.get("by_name") or "?"), f"{verb} cổng {gate}", str(response.get("note") or ""))
            found.append((r["resolved_at"] or "", 0, int(r["seq"]), item))
        runs = await self.runs(ticket.id)
        given = {}  # comment id → the stage of the steer (an older steer has none: the last stage run started before it)
        for a in await db.fetchall("SELECT detail_json FROM audit_log WHERE ticket_id = ? AND action = 'stage:steer'", (ticket.id,)):
            detail = json.loads(a["detail_json"] or "{}")
            given[detail.get("comment_id")] = detail.get("stage")
        for c in await db.fetchall("SELECT id, body, created_at FROM comments WHERE ticket_id = ? AND author_kind = 'steer'", (ticket.id,)):
            m = STEER.match(c["body"])
            if m is None:
                continue
            stage = given.get(c["id"]) or next((sr.stage for sr in reversed(runs) if sr.started_at <= c["created_at"]), ticket.stage or "?")
            found.append((c["created_at"], 1, int(c["id"]), (m.group(1), f"steer ở bước {stage}", m.group(2))))
        return cd.number([item for *_, item in sorted(found, key=lambda f: f[:3])])

    def _external_note(self, gate: str) -> str:
        return {
            "merge": "Chờ review và merge PR. Khi PR được merge, quy trình tự sang bước tiếp theo.",
            "script": "Chờ người duyệt automation (thẻ duyệt script). Khi được duyệt, quy trình tự sang bước tiếp theo.",
        }.get(gate, f"Chờ cổng '{gate}' bên ngoài.")

    async def _gate_rules(self, gates: list[Any], workspace: Path | None, project: Any) -> list[Any]:
        """Gate rules whose paths were changed in this ticket's workspace."""
        if not gates or workspace is None or not (workspace / ".git").exists():
            return []
        from .checks import changed_files
        from .rules import gate_rules_hit

        return gate_rules_hit(gates, await changed_files(workspace, project.main_branch if project else "main"))

    async def _open_gate(
        self,
        ticket: Ticket,
        stage: StageDef,
        gate: str,
        summary: str,
        results: list[CheckResult],
        *,
        run_id: str | None,
        extra: list[Any] | None = None,
    ) -> Interaction:
        """The card of a gate. Anyone may answer it, the requester included; one approval passes it."""
        office = self.office
        docs = []
        keys = [o for out in stage.outputs for o in out.split("|")]
        if "breakdown" in keys and "doc_rules" in stage.checks:  # the spec of every task is approved with the breakdown
            keys += sorted(d.key for d in await office.tickets.list_documents(ticket.id) if d.key.startswith("spec."))
        for key in keys:
            doc = await office.tickets.get_document(ticket.id, key)
            if doc is not None:
                docs.append({"key": doc.key, "revision": doc.revision})
        payload = {
            "ticket": ticket.key,
            "title": ticket.title,
            "stage": stage.id,
            "stage_title": stage_title(stage.id),
            "gate": gate,
            "summary": summary.strip()[:3000],
            "docs": docs,
            "checks": [{"id": r.id, "status": r.status, "summary": r.summary} for r in results],
            "access": [
                f"{i.payload.get('resource')} ({i.payload.get('level_label')}, {i.payload.get('ttl_h')}h)"
                for i in await office.interactions.pending(ticket_id=ticket.id)
                if i.kind == InteractionKind.ENV_ACCESS
            ],
            "approvals": [],
            "rules": [{"id": r.id, "title": r.title} for r in extra or []],
            "review": gate_items(next((r.data for r in results if r.id == "review_clean"), None)),
            "review_acs": await self.review_acs(ticket.id) if stage.id in ("build", "pr") else [],
            "ui_evidence": await self.ui_evidence(ticket.id) if stage.id in ("build", "pr") else [],
        }
        rejection = await self._last_rejection(ticket, stage.id)
        if rejection is not None:
            payload["last_rejection"] = rejection
        if "doc_rules" in stage.checks:
            payload["doc_core"] = await office.docs.approval_view(ticket, stage)
            spawn = office.docs.spawn_of(ticket, stage.id)
            if spawn is not None:
                payload["spawn"] = {"flows": list(spawn.flows)}
        if gate == "knowledge":
            drafts = [i for i in await office.knowledge.list(ticket_id=ticket.id) if i.status == "draft"]
            payload["kb"] = [f"{n}. [{i.kind}] {i.title}: {i.content[:240]}" for n, i in enumerate(drafts, 1)]
        return await office.interactions.create(InteractionKind.APPROVE_STAGE, payload, ticket_id=ticket.id, run_id=run_id)

    async def answer_gate(self, item: Interaction, response: dict[str, Any], *, by: str) -> Interaction:
        """Anyone approves or rejects a stage gate (the requester included); one approval passes it. Who answered,
        when and with what note stays on the card (`approvals`) and in the ticket's comments."""
        office = self.office
        if item.kind != InteractionKind.APPROVE_STAGE or item.ticket_id is None:
            raise StageError("Không phải thẻ duyệt giai đoạn")
        ticket = await office.tickets.get(item.ticket_id)
        if ticket.stage != item.payload.get("stage"):
            await office.interactions.cancel(item.id)
            raise Conflict(f"{ticket.key} đã sang giai đoạn khác")
        approved = bool(response.get("approved"))
        note = str(response.get("note") or "").strip()
        name = await office.teams.name_of(by)
        doc_gate = "doc_core" in item.payload
        if doc_gate and not approved and not note:
            raise StageError("Cần ghi chú khi trả lại")
        if doc_gate and approved:
            # The approver decides on what the card showed: a document saved after the card was opened was seen by
            # nobody, so the card is withdrawn and the stage is finished again for a new one.
            moved = []
            for doc in item.payload.get("docs", []):
                current = await office.tickets.get_document(ticket.id, doc["key"])
                if current is None or current.revision != doc["revision"]:
                    moved.append(f"`{doc['key']}` (thẻ: bản {doc['revision']}, hiện: {current.revision if current else 'đã xoá'})")
            if moved:
                reason = f"tài liệu đã đổi sau khi thẻ được mở: {', '.join(moved)} — thẻ bị rút, AI phải hoàn tất lại giai đoạn"
                await office.tickets.add_comment(ticket.id, f"⚠️ Chưa duyệt được {stage_title(ticket.stage)}: {reason}.", author_kind="system", author_id=None)
                await self._redo(ticket, reason=reason, by=by)
                raise StageError(f"Chưa duyệt: {reason}.")
        if item.payload.get("gate") == "knowledge":
            # Knowledge is confirmed, not redone: "bỏ 2, 5" keeps the rest; a plain rejection drops everything.
            partial = not approved and bool(re.search(r"\d", note))
            resolved = await office.interactions.resolve(item.id, {"approved": approved or partial, "note": note, "by_name": name, "at": utcnow()}, by=by)
            result = await office.knowledge.review_close(ticket.id, approved=approved or partial, note=note if partial or approved else "", by=by)
            await office.tickets.add_comment(
                ticket.id, f"📚 {name}: xác nhận {len(result['verified'])} mục kiến thức, bỏ {len(result['rejected'])}", author_kind="system", author_id=None
            )
            await self.advance(ticket.id, by=by)
            from .knowledge import safe_publish

            asyncio.get_running_loop().create_task(safe_publish(office, ticket.id))
            return resolved
        if approved and doc_gate:
            # A difference between documents is fixed or owned by an approver: accept (with a reason) or send back.
            for finding_id, reason in (response.get("accept") or {}).items():
                await office.docs.accept(ticket, str(finding_id), by=by, reason=str(reason))
            left = await office.docs.blocking(ticket, await self.stage_def(ticket))
            if left:
                listed = "; ".join(f"[{f.id[:8]}] {f.rule} {f.item or f.doc}" for f in left[:6])
                raise StageError(f"Còn {len(left)} điểm lệch chưa xử lý ({listed}). Chấp nhận từng điểm kèm lý do, hoặc từ chối để làm lại.")
            # everything the approver chose for the tasks is checked before the card is resolved or anything is created
            revision = next((d["revision"] for d in item.payload.get("docs", []) if d["key"] == "breakdown"), None)
            await office.docs.spawn_plan(ticket, response, revision=revision)
        if approved:
            choices = {k: response[k] for k in SPAWN_CHOICES if response.get(k)}
            await self._add_approval(item, {"by": by, "name": name, "at": utcnow(), "note": note, **({"choices": choices} if choices else {})})
        resolved = await office.interactions.resolve(item.id, {"approved": approved, "note": note, "by_name": name, "at": utcnow()}, by=by)
        await office.audit.record(
            "stage:gate", "approved" if approved else "rejected", ticket_id=ticket.id, target=f"{ticket.key}:{item.payload.get('gate')}", detail={"by": by, "note": note}
        )
        remarks = await office.docs.add_comments(ticket, response.get("comments"), by=by, interaction_id=item.id) if doc_gate else []
        if approved:
            if doc_gate:
                await office.docs.resolve_comments(ticket)  # remarks made with an approval are kept, and ask for nothing
            for doc in item.payload.get("docs", []):
                await office.db.execute(
                    "UPDATE documents SET approved_revision = ? WHERE ticket_id = ? AND key = ?", (doc["revision"], ticket.id, doc["key"])
                )
            comment = f"👍 {name} duyệt giai đoạn {stage_title(ticket.stage)}" + (f": {note}" if note else "") + _remarks_text(remarks)
            await office.tickets.add_comment(ticket.id, comment, author_kind="system", author_id=None)
            if item.payload.get("gate") == "requirement" and ticket.jira_key:
                await office.jira.requirements_approved(ticket.id, name)
            created: list[Ticket] = []
            if doc_gate:
                await office.docs.on_approved(ticket, item)
                hook = getattr(getattr(office, "doccontext", None), "on_approved", None)
                if hook is not None:  # approved decisions and terms go to the team's knowledge; never in the way of an approval
                    try:
                        await hook(ticket, item)
                    except Exception:
                        log.exception("doccontext.on_approved failed for %s", ticket.key)
                try:
                    created = await office.docs.spawn(ticket, response, by=by)
                except OfficeError as exc:
                    # Checked beforehand, so this is not expected. What was created is linked and is picked up at the
                    # next approval: the stage is finished again for a new card instead of leaving the epic stuck.
                    reason = f"đã duyệt nhưng tạo task con bị lỗi ({exc}); duyệt lại để tạo tiếp các task còn thiếu"
                    await office.tickets.add_comment(ticket.id, f"⚠️ {stage_title(ticket.stage)}: {reason}.", author_kind="system", author_id=None)
                    await self._redo(ticket, reason=reason, by=by)
                    raise
            if item.payload.get("gate") == "plan":
                granted = await office.access.approve_with_plan(ticket.id, by=by)
                if granted:
                    await office.tickets.add_comment(ticket.id, f"🔑 Cấp quyền cùng plan: {', '.join(granted)}", author_kind="system", author_id=None)
            await self.advance(ticket.id, by=by)
            if "doc_core" in item.payload:  # documents written from the ones just approved may no longer match
                await office.docs.sweep(around=await office.tickets.get(ticket.id))
            if created:  # the epic waits for its tasks; closing the last one wakes it
                await self._set_status(ticket.id, S.BLOCKED, run_id=None, comment=f"Chờ {len(created)} task con: {', '.join(c.key for c in created)}.")
                await self._publish(ticket.id)
        else:
            comment = f"👎 {name} chưa duyệt {stage_title(ticket.stage)}" + (f": {note}" if note else "") + _remarks_text(remarks)
            await office.tickets.add_comment(ticket.id, comment, author_kind="system", author_id=None)
            open_remarks = await office.docs.comments(ticket) if doc_gate else []
            await self._redo(ticket, reason=(note or "người duyệt yêu cầu làm lại") + _remarks_text(open_remarks), by=by, comments=open_remarks)
        return resolved

    async def _add_approval(self, item: Interaction, entry: dict[str, Any]) -> list[dict[str, Any]]:
        """Record who approved, when and with what note on the card (its history), in one transaction: a card
        answered a moment earlier by someone else is refused."""
        async with self.office.db.tx() as tx:
            row = await tx.fetchone("SELECT payload_json FROM interactions WHERE id = ? AND status = 'pending'", (item.id,))
            if row is None:
                raise Conflict("Thẻ này đã được trả lời")
            payload = json.loads(row["payload_json"])
            approvals = [a for a in payload.get("approvals", []) if a.get("by") != entry["by"]] + [entry]
            payload["approvals"] = approvals
            await tx.execute("UPDATE interactions SET payload_json = ? WHERE id = ?", (json.dumps(payload, ensure_ascii=False), item.id))
        return approvals

    async def _last_rejection(self, ticket: Ticket, stage_id: str) -> dict[str, Any] | None:
        """What the approvers sent back the last time they answered this stage's card (None when they approved it, or
        never answered): who, the note, the revisions that were rejected and the remarks on items still open."""
        rows = await self.office.db.fetchall(
            "SELECT payload_json, response_json, resolved_by, resolved_at FROM interactions WHERE ticket_id = ? AND kind = ? AND status = 'answered' "
            "ORDER BY resolved_at DESC, created_at DESC",
            (ticket.id, InteractionKind.APPROVE_STAGE.value),
        )
        for row in rows:
            payload, response = json.loads(row["payload_json"]), json.loads(row["response_json"] or "{}")
            if payload.get("stage") != stage_id:
                continue
            if response.get("approved"):
                return None
            return {
                "by": row["resolved_by"], "by_name": response.get("by_name") or await self.office.teams.name_of(str(row["resolved_by"])), "note": response.get("note") or "",
                "at": row["resolved_at"], "revision_by_doc": {d["key"]: d["revision"] for d in payload.get("docs", [])},
                "comments": await self.office.docs.comments(ticket),
            }  # fmt: skip
        return None

    async def external_passed(self, ref: int | str, gate: str, *, by: str, note: str = "") -> Ticket:
        """An external gate passed (PR merged, automation approved): move to the next stage."""
        office = self.office
        ticket = await office.tickets.get(ref)
        if not ticket.stage:
            return ticket
        stage = await self.stage_def(ticket)
        if stage.gate != gate:
            return ticket
        srun = await self.current_run(ticket)
        if srun is None or srun.outcome != StageOutcome.COMPLETED.value:
            return ticket  # the AI has not finished the stage yet; it will see the event when it does
        await office.tickets.add_comment(ticket.id, f"🔓 {gate}: {note or 'đã qua'} ({await self.office.teams.name_of(by)})", author_kind="system", author_id=None)
        if gate == "merge":
            await self._stale_after_merge(ticket)
        return await self.advance(ticket.id, by=by)

    async def _stale_after_merge(self, ticket: Ticket) -> None:
        """Code notes and flows anchored to files this ticket changed must be re-checked before they are trusted."""
        from .checks import changed_files

        office = self.office
        root = await office.tickets.root_of(ticket.id)
        workspace = office.settings.workspaces_dir / root.key
        if not (workspace / ".git").exists():
            return
        project = await office.projects.get(ticket.project_id) if ticket.project_id else None
        base = await self.merged_base(root) or (project.main_branch if project else "main")
        files = await changed_files(workspace, base)
        stale = await office.knowledge.mark_stale(team_id=ticket.team_id, changed_files=files)
        if stale:
            await office.tickets.add_comment(ticket.id, f"⚠️ {len(stale)} ghi chú kiến thức có thể đã cũ sau thay đổi này: #{', #'.join(map(str, stale))}", author_kind="system", author_id=None)

    async def merged_base(self, root: Ticket) -> str | None:
        """Main as it was before the office merged the root's branch (`<merge sha>^1`), or None when it did not."""
        merges = [p for p in await self.office.tickets.work_products(root.id) if p["kind"] == "merge" and p["metadata"].get("sha")]
        # Merged by the office: main already holds the branch, so diff against main as it was before the merge.
        return f"{merges[-1]['metadata']['sha']}^1" if merges else None

    async def advance(self, ticket_id: int, *, by: str, run_id: str | None = None) -> Ticket:
        office = self.office
        ticket = await office.tickets.get(ticket_id)
        tpl = await self.template_of(ticket)
        assert ticket.stage
        nxt = tpl.next_after(ticket.stage)
        if nxt is None:
            await self._set_status(ticket.id, S.DONE, run_id=run_id, comment=f"Hoàn tất quy trình {tpl.name}.")
            from mimions.engine.workspace import cleanup_ticket

            root = await office.tickets.root_of(ticket.id)
            asyncio.get_running_loop().create_task(cleanup_ticket(ticket, office.settings.workspaces_dir / root.key))
            await office.audit.record("stage:done", "done", ticket_id=ticket.id, target=ticket.key, detail={"by": by})
            return await self._publish(ticket.id)
        await office.db.execute("UPDATE tickets SET stage = ?, updated_at = ? WHERE id = ?", (nxt.id, utcnow(), ticket.id))
        await self._open_run(ticket.id, nxt.id)
        await office.tickets.add_comment(ticket.id, f"➡️ Sang giai đoạn {stage_title(nxt.id)}", author_kind="system", author_id=None)
        await self._set_status(ticket.id, S.TODO, run_id=run_id, comment=None)
        if nxt.id == "pr" and tpl.name in AUTO_PR_FLOWS and office.settings.auto_pr:
            # the office pushes and opens the pull request itself once the build run has let go of the ticket (AO-27)
            asyncio.get_running_loop().create_task(self._auto_pr(ticket.id))
        elif ticket.assignee_actor_id:
            await office.wakes.enqueue(ticket.assignee_actor_id, WakeSource.MANUAL, ticket_id=ticket.id, payload={"stage": nxt.id})
        office.scheduler.kick()
        return await self._publish(ticket.id)

    async def _auto_pr(self, ticket_id: int) -> None:
        """Stage pr without the AI (AO-27): every fact is known when build is done. The office pushes the branch and
        opens the pull request with the `pr-description` the build stage wrote (a repository with no code host is
        reviewed on this machine: nothing to push), then runs the stage's checks. The AI is woken only when there is
        something to judge: no description, uncommitted changes, a push or a check that failed."""
        office = self.office
        try:
            for _ in range(AUTO_PR_WAIT_S // 2):  # the build run is still ending (stage_complete returns first)
                ticket = await office.tickets.get(ticket_id)
                if ticket.checkout_run_id is None:
                    break
                await asyncio.sleep(2)
            if ticket.stage != "pr" or ticket.status in (S.DONE, S.CANCELLED) or ticket.checkout_run_id is not None:
                return
            problem = await self._open_pr_now(ticket)
        except Exception as exc:  # noqa: BLE001 - whatever goes wrong, the AI takes over the stage
            log.exception("auto pr of ticket %s failed", ticket_id)
            problem = f"{type(exc).__name__}: {exc}"
        if problem is None:
            return
        ticket = await office.tickets.get(ticket_id)
        if ticket.stage != "pr":
            return
        await office.tickets.add_comment(ticket.id, f"🤖 Office chưa tự mở PR được: {problem[:1500]}. AI làm tiếp bước này.", author_kind="system", author_id=None)
        if ticket.assignee_actor_id:
            await office.wakes.enqueue(ticket.assignee_actor_id, WakeSource.MANUAL, ticket_id=ticket.id, payload={"stage": "pr", "auto_pr": problem[:1500]})
            office.scheduler.kick()

    async def _open_pr_now(self, ticket: Ticket) -> str | None:
        """None when stage pr is done (waiting for the merge), else why the AI has to do it."""
        from mimions.services.atlassian import code_hosts
        from mimions.tools.atlassian_tools import open_pull_request
        from mimions.tools.registry import ToolError

        from .checks import run_argv

        office = self.office
        root = await office.tickets.root_of(ticket.id)
        workspace = office.settings.workspaces_dir / root.key
        if not (workspace / ".git").exists():
            return "không thấy worktree của ticket"
        doc = await office.tickets.get_document(ticket.id, "pr-description")
        text = (doc.body if doc else "").strip()
        if not text:
            return "bước Làm chưa viết tài liệu `pr-description`"
        _code, dirty, _ = await run_argv(["git", "status", "--porcelain"], workspace, timeout=60)
        if dirty.strip():
            return "worktree còn thay đổi chưa commit:\n" + dirty.strip()[:600]
        title, _, body = text.partition("\n")
        title = title.lstrip("# ").strip()[:120]
        hosts = await code_hosts(office, office.sourcehub.scope(ticket), write=True)
        if hosts:
            try:
                note = await open_pull_request(office, ticket.id, workspace, hosts, title=title, description=body.strip(), author="office")
            except ToolError as exc:
                return f"mở PR lỗi: {exc}"
        else:
            note = "không có code host được ghi: nhánh được review và merge trên máy này"
        await office.tickets.add_comment(ticket.id, f"🤖 Office tự làm bước PR (AI không chạy): {note}", author_kind="system", author_id=None)
        result = await self.complete(ticket.id, run_id=None, summary=f"{title}\n\n{note}", workspace=workspace)
        if not result.get("ok") and not result.get("failed"):
            return None  # only the client's tool did not answer: a person decides on its card, nothing for the AI (AO-37)
        if not result.get("ok"):
            failed = "; ".join(f"{f['id']}: {f.get('summary') or ''}"[:300] for f in result.get("failed") or [])
            return f"check của bước PR không qua: {failed}"
        return None

    async def send_back(self, ref: int | str, *, reason: str, by: str) -> None:
        """Give the ticket's current stage back to its AI with `reason` (a merge the merge gate refused, AO-50)."""
        await self._redo(await self.office.tickets.get(ref), reason=reason, by=by)

    async def _redo(self, ticket: Ticket, *, reason: str, by: str, comments: list[dict[str, Any]] | None = None) -> None:
        """`comments`: the approvers' open remarks on single items, for the prompt of the redo."""
        office = self.office
        current = await self.current_run(ticket)
        if current is not None and current.finished_at and current.outcome == StageOutcome.COMPLETED.value:
            await office.db.execute("UPDATE stage_runs SET outcome = ? WHERE id = ?", (StageOutcome.REJECTED.value, current.id))
        assert ticket.stage
        await self._open_run(ticket.id, ticket.stage)
        await self._set_status(ticket.id, S.TODO, run_id=None, comment=None)
        if ticket.assignee_actor_id:
            await office.wakes.enqueue(
                ticket.assignee_actor_id, WakeSource.MANUAL, ticket_id=ticket.id,
                payload={"stage": ticket.stage, "redo": reason, "by": by, **({"comments": comments} if comments else {})},
            )  # fmt: skip
        office.scheduler.kick()
        await self._publish(ticket.id)

    async def switch_template(self, ref: int | str, template: str, *, reason: str, by: str, run_id: str | None = None) -> Ticket:
        """Move a ticket between the full and the quick workflow (before its build is done); it restarts at the new
        workflow's first stage. Documents already written stay."""
        from mimions.domain.stage import SWITCHABLE, TEMPLATE_TITLES

        office = self.office
        ticket = await office.tickets.get(ref)
        if same_road(office.docs.pack_of(ticket), ticket.stage_template or "", template):
            return await self._switch_road(ticket, template, reason=reason, by=by)
        if SWITCHABLE.get(ticket.stage_template or "") != template:
            raise StageError(f"Chỉ chuyển được giữa quy trình code và quick (đang là {ticket.stage_template})")
        if ticket.stage in ("pr", "close"):
            raise StageError("Đã tới pull request: không đổi quy trình nữa")
        tpl = await office.teams.template(ticket.model_copy(update={"stage_template": template}))
        if tpl is None or not tpl.stages:
            raise StageError(f"Không có mẫu giai đoạn '{template}'")
        current = await self.current_run(ticket)
        if current is not None and current.finished_at is None:
            await office.db.execute(
                "UPDATE stage_runs SET finished_at = ?, outcome = ?, summary = ? WHERE id = ?",
                (utcnow(), StageOutcome.SWITCHED.value, reason[:2000], current.id),
            )
        if run_id:
            self.finished_runs.add(run_id)
        first = tpl.stages[0]
        await office.db.execute(
            "UPDATE tickets SET stage = ?, stage_template = ?, updated_at = ? WHERE id = ?", (first.id, tpl.name, utcnow(), ticket.id)
        )
        await self._open_run(ticket.id, first.id)
        await office.tickets.add_comment(
            ticket.id,
            f"🔀 Chuyển sang quy trình {TEMPLATE_TITLES.get(tpl.name, tpl.name)} ({await self.office.teams.name_of(by)}): {reason}. {self._route(tpl)}",
            author_kind="system",
            author_id=None,
        )
        await self._set_status(ticket.id, S.TODO, run_id=run_id, comment=None)
        if ticket.assignee_actor_id:
            await office.wakes.enqueue(
                ticket.assignee_actor_id, WakeSource.MANUAL, ticket_id=ticket.id, payload={"stage": first.id, "switched": reason, "from": ticket.stage_template}
            )
        office.scheduler.kick()
        await office.audit.record("stage:switch", "switched", ticket_id=ticket.id, target=tpl.name, detail={"by": by, "reason": reason})
        return await self._publish(ticket.id)

    async def _switch_road(self, ticket: Ticket, template: str, *, reason: str, by: str) -> Ticket:
        """Between two flows of the pack where one is the beginning of the other (a task that stopped at its design
        goes on to code, or a task that was going to be coded stops at its design). The ticket keeps its place and
        nothing is redone; a ticket that was already done under the shorter flow continues at the next stage."""
        from mimions.domain.stage import TEMPLATE_TITLES

        office = self.office
        tpl = await office.teams.template(ticket.model_copy(update={"stage_template": template}))
        if tpl is None or not tpl.stages:
            raise StageError(f"Không có mẫu giai đoạn '{template}'")
        if ticket.status == S.CANCELLED:
            raise StageError(f"{ticket.key} đã huỷ: không đổi quy trình")
        if ticket.stage not in [s.id for s in tpl.stages]:
            raise StageError(f"{ticket.key} đang ở {stage_title(ticket.stage)}, quy trình '{template}' không có giai đoạn đó: không đổi được nữa")
        await office.db.execute("UPDATE tickets SET stage_template = ?, updated_at = ? WHERE id = ?", (tpl.name, utcnow(), ticket.id))
        await office.tickets.add_comment(
            ticket.id,
            f"🔀 Chuyển sang quy trình {TEMPLATE_TITLES.get(tpl.name, tpl.name)} ({await self.office.teams.name_of(by)}): {reason}. {self._route(tpl)}",
            author_kind="system",
            author_id=None,
        )
        await office.audit.record("stage:switch", "switched", ticket_id=ticket.id, target=tpl.name, detail={"by": by, "reason": reason, "from": ticket.stage_template})
        if ticket.status == S.DONE and tpl.next_after(ticket.stage or "") is not None:
            return await self.advance(ticket.id, by=by)  # done under the shorter flow: go on from where it stopped
        return await self._publish(ticket.id)

    async def reopen(self, ref: int | str, target: str, *, reason: str, by: str, run_id: str | None = None) -> Ticket:
        """Go back to an earlier stage (e.g. a missing requirement found while building)."""
        office = self.office
        ticket = await office.tickets.get(ref)
        tpl = await self.template_of(ticket)
        ids = [s.id for s in tpl.stages]
        if target not in ids:
            raise StageError(f"Không có giai đoạn '{target}' (có: {', '.join(ids)})")
        if ticket.stage in ids and ids.index(target) > ids.index(ticket.stage):
            raise StageError("Chỉ quay lại được giai đoạn trước")
        current = await self.current_run(ticket)
        if current is not None and current.finished_at is None:
            await office.db.execute(
                "UPDATE stage_runs SET finished_at = ?, outcome = ?, summary = ? WHERE id = ?",
                (utcnow(), StageOutcome.REOPENED.value, reason[:2000], current.id),
            )
        if run_id:
            self.finished_runs.add(run_id)
        await office.db.execute("UPDATE tickets SET stage = ?, updated_at = ? WHERE id = ?", (target, utcnow(), ticket.id))
        if ticket.status in (S.DONE, S.CANCELLED):
            # a closed ticket may still carry ⏹ Stop's pause: the scheduler would skip it after reopening
            await office.db.execute("UPDATE tickets SET paused = 0 WHERE id = ?", (ticket.id,))
        await self._open_run(ticket.id, target)
        await office.tickets.add_comment(
            ticket.id, f"↩️ Quay lại giai đoạn {stage_title(target)} ({await self.office.teams.name_of(by)}): {reason}", author_kind="system", author_id=None
        )
        await self._set_status(ticket.id, S.TODO, run_id=run_id, comment=None)
        if ticket.assignee_actor_id:
            await office.wakes.enqueue(ticket.assignee_actor_id, WakeSource.MANUAL, ticket_id=ticket.id, payload={"stage": target, "reopened": reason})
        office.scheduler.kick()
        return await self._publish(ticket.id)

    # ---- bypass: waive a check, force a status ---------------------------------------------------------------
    # People only (anyone may, like a gate; who did it is recorded): the AI asks through a card, never decides.

    async def waive(self, ref: int | str, check_id: str, reason: str, *, by: str, via: str = "direct") -> StageRun:
        """Count one check of the ticket's current stage run as passed. Always with a reason; ends with that run."""
        office = self.office
        ticket = await office.tickets.get(ref)
        check_id, reason = check_id.strip(), reason.strip()
        if check_id in UNWAIVABLE:
            raise StageError(f"Check {check_id} không được miễn")
        if not reason:
            raise StageError("Cần nêu lý do miễn check")
        if not ticket.stage:
            raise StageError(f"{ticket.key} không chạy theo quy trình giai đoạn")
        stage = await self.stage_def(ticket)
        known = await self._check_ids(ticket, stage)
        if check_id not in known:
            raise StageError(f"Giai đoạn {stage_title(stage.id)} không có check '{check_id}' (có: {', '.join(known)})")
        srun = await self.ensure_run(ticket)
        name = await office.teams.name_of(by)
        entry = {"check": check_id, "by": by, "by_name": name, "reason": reason, "at": utcnow(), "via": via}
        waivers = [w for w in srun.waivers if w.get("check") != check_id] + [entry]
        # a person stepped in: the rounds of this run start again at 0 (R-3)
        await office.db.execute(
            "UPDATE stage_runs SET waivers_json = ?, rounds_json = '[]' WHERE id = ?", (json.dumps(waivers, ensure_ascii=False), srun.id)
        )
        await office.audit.record(
            "stage:waive", "waived", ticket_id=ticket.id, target=f"{ticket.key}:{check_id}",
            detail={"by": by, "by_name": name, "reason": reason, "via": via, "stage": stage.id, "stage_run_id": srun.id},
        )  # fmt: skip
        await office.tickets.add_comment(
            ticket.id, f"⚠️ {name} miễn check {check_id} ở giai đoạn {stage_title(stage.id)}: {reason}", author_kind="system", author_id=None
        )
        await self._publish(ticket.id)
        return await self.get_run(srun.id)

    async def _check_ids(self, ticket: Ticket, stage: StageDef) -> list[str]:
        """The checks `complete` runs for this stage: the stage's own, the team's rule checks and the project's external
        checks of this stage (AO-37)."""
        project = await self.office.projects.get(ticket.project_id) if ticket.project_id else None
        compiled = await self.office.rules.compile(ticket=ticket, project=project, stage=stage.id)
        external = external_checks.stage_ids(project.profile if project else {}, stage.id)
        return list(stage.checks) + [f"rule:{r.id}" for r in compiled.checks] + external

    # ---- rounds: failed stage_complete calls of one stage run, up to a limit (AO-23) -------------------------------------

    def round_limit(self, ticket: Ticket) -> int:
        """Failed rounds allowed in one stage run: the ticket's own limit, then the office's; 0 = no limit."""
        return test_scope.round_limit(self.office.settings, ticket)

    async def _round_cards(self, ticket_id: int) -> list[Interaction]:
        return [i for i in await self.office.interactions.pending(ticket_id=ticket_id) if i.kind == InteractionKind.ROUND_LIMIT]

    async def _add_round(
        self, ticket: Ticket, stage: StageDef, srun: StageRun, failed: list[CheckResult], summary: str, *, run_id: str | None
    ) -> dict[str, Any]:
        """Count one failed round. The round that reaches the limit stops the AI: a card for the team, the ticket in review.
        Returns {n, limit} and, when the limit is reached, the card's id."""
        office = self.office
        limit = self.round_limit(ticket)
        entry = {
            "n": len(srun.rounds) + 1,
            "failed": [r.id for r in failed],
            "summary": summary.strip()[:ROUND_SUMMARY_MAX],
            "limit": limit,
            "at": utcnow(),
        }
        rounds = [*srun.rounds, entry]
        await office.db.execute("UPDATE stage_runs SET rounds_json = ? WHERE id = ?", (json.dumps(rounds, ensure_ascii=False), srun.id))
        out: dict[str, Any] = {"n": entry["n"], "limit": limit}
        if not limit or entry["n"] < limit:
            return out
        payload = {
            "ticket": ticket.key,
            "title": ticket.title,
            "stage": stage.id,
            "stage_title": stage_title(stage.id),
            "stage_run_id": srun.id,
            "limit": limit,
            "rounds": rounds,
            "failed": [{"id": r.id, "summary": r.summary} for r in failed],
        }
        item = await office.interactions.create(InteractionKind.ROUND_LIMIT, payload, ticket_id=ticket.id, run_id=run_id)
        await office.audit.record(
            "stage:rounds", "limit", ticket_id=ticket.id, target=ticket.key, detail={"stage": stage.id, "stage_run_id": srun.id, "limit": limit}
        )
        note = f"⛔ AI đã sửa check {entry['n']}/{limit} vòng ở giai đoạn {stage_title(stage.id)} mà vẫn fail ({', '.join(entry['failed'])}): cần người xem."
        await self._set_status(ticket.id, S.IN_REVIEW, run_id=run_id, comment=note)
        await self._publish(ticket.id)
        return {**out, "card": item.id}

    async def answer_rounds(self, item: Interaction, response: dict[str, Any], *, by: str) -> Interaction:
        """A person answers the round-limit card: "Cho thêm vòng" (approved: rounds start again at 0, the AI is woken with
        the note) or "Tôi tự xử lý" (the card closes, the ticket stays in review, the AI is not woken)."""
        office = self.office
        if item.kind != InteractionKind.ROUND_LIMIT or item.ticket_id is None:
            raise StageError("Không phải thẻ hết vòng sửa check")
        ticket = await office.tickets.get(item.ticket_id)
        srun = await self.current_run(ticket)
        if ticket.stage != item.payload.get("stage") or srun is None or srun.id != item.payload.get("stage_run_id"):
            await office.interactions.cancel(item.id)
            raise Conflict(f"{ticket.key} đã sang lượt khác của giai đoạn: thẻ hết vòng hết hiệu lực")
        approved = bool(response.get("approved"))
        note = str(response.get("note") or "").strip()
        name = await office.teams.name_of(by)
        resolved = await office.interactions.resolve(item.id, {"approved": approved, "note": note, "by_name": name, "at": utcnow()}, by=by)
        await office.audit.record(
            "stage:rounds", "more" if approved else "taken", ticket_id=ticket.id, target=ticket.key, detail={"by": by, "by_name": name, "note": note}
        )
        suffix = f": {note}" if note else ""
        if approved:
            await office.db.execute("UPDATE stage_runs SET rounds_json = '[]' WHERE id = ?", (srun.id,))
            await office.tickets.add_comment(
                ticket.id, f"🔁 {name} cho AI thêm vòng sửa check ở giai đoạn {stage_title(ticket.stage)}{suffix}", author_kind="system", author_id=None
            )
            if ticket.assignee_actor_id:
                await office.wakes.enqueue(
                    ticket.assignee_actor_id, WakeSource.MANUAL, ticket_id=ticket.id, payload={"stage": ticket.stage, "more_rounds": True, "note": note}
                )
                office.scheduler.kick()
        else:
            await office.tickets.add_comment(
                ticket.id, f"✋ {name} tự xử lý check còn fail ở giai đoạn {stage_title(ticket.stage)}{suffix}", author_kind="system", author_id=None
            )
        await self._publish(ticket.id)
        return resolved

    async def answer_ci(self, item: Interaction, response: dict[str, Any], *, by: str) -> Interaction:
        """A person answers the red-CI card of stage pr (AO-26): "Cho AI thêm 1 vòng" (approved: the AI is woken once with the
        errors of that commit) or "Người tự xử lý" (red CI wakes nobody and makes no card for the rest of this run)."""
        office = self.office
        if item.kind != InteractionKind.CI_RED or item.ticket_id is None:
            raise StageError("Không phải thẻ CI đỏ")
        ticket = await office.tickets.get(item.ticket_id)
        srun = await self.current_run(ticket)
        if ticket.stage != "pr" or srun is None or srun.id != item.payload.get("stage_run_id"):
            await office.interactions.cancel(item.id)
            raise Conflict(f"{ticket.key} đã sang lượt khác của giai đoạn: thẻ CI đỏ hết hiệu lực")
        approved = bool(response.get("approved"))
        note = str(response.get("note") or "").strip()
        name = await office.teams.name_of(by)
        resolved = await office.interactions.resolve(item.id, {"approved": approved, "note": note, "by_name": name, "at": utcnow()}, by=by)
        commit = str(item.payload.get("commit") or "")
        # read again right before the write: a poll may have kept a newer head commit since current_run
        row = await office.db.fetchone("SELECT ci_json FROM stage_runs WHERE id = ?", (srun.id,))
        latest = json.loads(row["ci_json"] or "{}") if row else {}
        state = ci.give_round(latest, commit, at=utcnow()) if approved else ci.take_over(latest)
        await office.db.execute("UPDATE stage_runs SET ci_json = ? WHERE id = ?", (json.dumps(state, ensure_ascii=False), srun.id))
        await office.audit.record(
            "stage:ci", "more" if approved else "taken", ticket_id=ticket.id, target=ticket.key, detail={"by": by, "by_name": name, "commit": commit, "note": note}
        )
        suffix = f": {note}" if note else ""
        if approved:
            await office.tickets.add_comment(ticket.id, f"🔁 {name} cho AI thêm 1 vòng sửa CI đỏ{suffix}", author_kind="system", author_id=None)
            if ticket.assignee_actor_id:
                payload = {"ci": item.payload.get("errors") or "", "commit": commit, "round": len(state["rounds"]), "limit": ci.MAX_ROUNDS, "note": note}
                await office.wakes.enqueue(ticket.assignee_actor_id, WakeSource.COMMENT, ticket_id=ticket.id, payload=payload)
                office.scheduler.kick()
        else:
            await office.tickets.add_comment(ticket.id, f"✋ {name} tự xử lý CI đỏ của PR{suffix}", author_kind="system", author_id=None)
        await self._publish(ticket.id)
        return resolved

    async def _request_waivers(
        self, ticket: Ticket, stage: StageDef, srun: StageRun, asks: list[dict[str, Any]], failed: list[CheckResult], *, run_id: str | None
    ) -> tuple[list[str], list[str]]:
        """A card for each failing check the AI asks to skip. Returns (checks waiting for a person, refusals with why)."""
        office = self.office
        asked: list[str] = []
        refused: list[str] = []
        failed_ids = {r.id for r in failed}
        pending = [i for i in await office.interactions.pending(ticket_id=ticket.id) if i.kind == InteractionKind.WAIVE_CHECK]
        for ask in asks:
            check_id = str(ask.get("check") or "").strip()
            reason = str(ask.get("reason") or "").strip()
            if check_id in UNWAIVABLE:
                refused.append(f"{check_id}: không bao giờ được miễn")
            elif check_id not in failed_ids:
                refused.append(f"{check_id}: không phải check đang fail")
            elif not reason:
                refused.append(f"{check_id}: thiếu lý do")
            elif any(i.payload.get("check") == check_id for i in pending):
                asked.append(check_id)  # already waiting for a person
            else:
                payload = {
                    "ticket": ticket.key,
                    "title": ticket.title,
                    "stage": stage.id,
                    "stage_title": stage_title(stage.id),
                    "stage_run_id": srun.id,
                    "check": check_id,
                    "reason": reason[:2000],
                    "failed": [{"id": r.id, "summary": r.summary} for r in failed],
                }
                await office.interactions.create(InteractionKind.WAIVE_CHECK, payload, ticket_id=ticket.id, run_id=run_id)
                asked.append(check_id)
        return asked, refused

    async def answer_waive(self, item: Interaction, response: dict[str, Any], *, by: str) -> Interaction:
        """A person approves or refuses the AI's request to skip a check; the AI is woken with the answer either way."""
        office = self.office
        if item.kind != InteractionKind.WAIVE_CHECK or item.ticket_id is None:
            raise StageError("Không phải thẻ xin miễn check")
        ticket = await office.tickets.get(item.ticket_id)
        srun = await self.current_run(ticket)
        if ticket.stage != item.payload.get("stage") or srun is None or srun.id != item.payload.get("stage_run_id"):
            await office.interactions.cancel(item.id)
            raise Conflict(f"{ticket.key} đã sang lượt khác của giai đoạn: thẻ xin miễn hết hiệu lực")
        approved = bool(response.get("approved"))
        note = str(response.get("note") or "").strip()
        check_id = str(item.payload["check"])
        name = await office.teams.name_of(by)
        resolved = await office.interactions.resolve(item.id, {"approved": approved, "note": note, "by_name": name, "at": utcnow()}, by=by)
        if approved:
            reason = str(item.payload["reason"]) + (f" (ghi chú duyệt: {note})" if note else "")
            await self.waive(ticket.id, check_id, reason, by=by, via="card")
            wake: dict[str, Any] = {"stage": ticket.stage, "waived": check_id}
        else:
            await office.audit.record(
                "stage:waive", "rejected", ticket_id=ticket.id, target=f"{ticket.key}:{check_id}", detail={"by": by, "by_name": name, "note": note}
            )
            await office.tickets.add_comment(
                ticket.id, f"👎 {name} không đồng ý miễn check {check_id}" + (f": {note}" if note else ""), author_kind="system", author_id=None
            )
            wake = {"stage": ticket.stage, "waive_rejected": check_id, "note": note}
        if ticket.assignee_actor_id:
            await office.wakes.enqueue(ticket.assignee_actor_id, WakeSource.MANUAL, ticket_id=ticket.id, payload=wake)
            office.scheduler.kick()
        await self._publish(ticket.id)
        return resolved

    async def force_status(self, ref: int | str, to: TicketStatus, reason: str, *, by: str) -> Ticket:
        """Set any status, whatever TRANSITIONS allow. A running AI run is stopped first, so it never goes on with a
        ticket a person just moved. `done` skips the stages that are left; done and cancelled close the ticket and
        clean its workspace."""
        office = self.office
        ticket = await office.tickets.get(ref)
        reason = reason.strip()
        if not reason:
            raise StageError("Cần nêu lý do ép trạng thái")
        name = await office.teams.name_of(by)
        await self._stop_running(ticket.id)
        if to == S.DONE and ticket.stage and ticket.status != S.DONE:
            await self._skip_rest(ticket, reason=reason)
        updated = await office.tickets.force_status(ticket.id, to, by_name=name, reason=reason)
        await office.audit.record(
            "ticket:force_status", to.value, ticket_id=ticket.id, target=ticket.key,
            detail={"by": by, "by_name": name, "from": ticket.status.value, "to": to.value, "reason": reason},
        )  # fmt: skip
        if ticket.status == S.BACKLOG and to in (S.TODO, S.IN_PROGRESS) and updated.assignee_actor_id:
            # its wakes were dropped when it went to the backlog: taking it out must wake the AI again (AO-99)
            await office.wakes.enqueue(updated.assignee_actor_id, WakeSource.MANUAL, ticket_id=ticket.id, payload={"resumed_by": name})
        if to in (S.DONE, S.CANCELLED) and ticket.status != to:
            from mimions.engine.workspace import cleanup_ticket

            root = await office.tickets.root_of(ticket.id)
            asyncio.get_running_loop().create_task(cleanup_ticket(updated, office.settings.workspaces_dir / root.key))
        office.scheduler.kick()
        return await self._publish(updated.id)

    async def front(self, ref: int | str, reason: str, *, by: str) -> int:
        """Move a ticket waiting in line to #1 of its chain (AO-15). The head keeps running; nobody leaves the line.
        Returns its old #N."""
        office = self.office
        ticket = await office.tickets.get(ref)
        reason = reason.strip()
        old, _head = await office.tickets.move_to_front(ticket.id)
        name = await office.teams.name_of(by)
        await office.tickets.add_comment(
            ticket.id, f"⏫ {name} đưa lên đầu hàng: #{old} → #1" + (f": {reason}" if reason else ""), author_kind="system", author_id=None
        )
        await office.audit.record(
            "queue:front", "moved", ticket_id=ticket.id, target=ticket.key, detail={"by": by, "by_name": name, "from": old, "reason": reason}
        )
        await self._publish(ticket.id)
        return old

    async def _stop_running(self, ticket_id: int) -> None:
        for run in await self.office.runs.for_ticket(ticket_id, limit=5):
            if run.status.value == "running":
                await self.office.scheduler.stop_run(run.id)
                self.finished_runs.add(run.id)

    async def _skip_rest(self, ticket: Ticket, *, reason: str) -> None:
        """Mark the open run and every stage still ahead as skipped, cancel the ticket's open cards."""
        office = self.office
        skipped = (utcnow(), StageOutcome.SKIPPED.value, reason[:2000])
        current = await self.current_run(ticket)
        if current is not None and current.finished_at is None:
            await office.db.execute("UPDATE stage_runs SET finished_at = ?, outcome = ?, summary = ? WHERE id = ?", (*skipped, current.id))
        tpl = await self.template_of(ticket)
        ids = [s.id for s in tpl.stages]
        for stage_id in ids[ids.index(ticket.stage) + 1 :] if ticket.stage in ids else []:
            run = await self._open_run(ticket.id, stage_id)
            await office.db.execute("UPDATE stage_runs SET finished_at = ?, outcome = ?, summary = ? WHERE id = ?", (*skipped, run.id))
        for item in await office.interactions.pending(ticket_id=ticket.id):
            await office.interactions.cancel(item.id)

    # ---- controls -------------------------------------------------------------------------------------

    async def pause(self, ref: int | str, *, by: str) -> Ticket:
        office = self.office
        ticket = await office.tickets.get(ref)
        await office.db.execute("UPDATE tickets SET paused = 1, updated_at = ? WHERE id = ?", (utcnow(), ticket.id))
        await office.wakes.drop_network(ticket.id, "paused")  # resume runs it at once, not after the next probe
        await office.wakes.drop_sign_in(ticket.id, "paused")
        for run in await office.runs.for_ticket(ticket.id, limit=5):
            if run.status.value == "running":
                await office.scheduler.stop_run(run.id)
        await office.tickets.add_comment(ticket.id, f"⏸ Tạm dừng bởi {await self.office.teams.name_of(by)}", author_kind="system", author_id=None)
        return await self._publish(ticket.id)

    async def resume(self, ref: int | str, *, by: str) -> Ticket:
        office = self.office
        ticket = await office.tickets.get(ref)
        await office.db.execute("UPDATE tickets SET paused = 0, updated_at = ? WHERE id = ?", (utcnow(), ticket.id))
        await office.tickets.add_comment(ticket.id, f"▶️ Tiếp tục ({await self.office.teams.name_of(by)})", author_kind="system", author_id=None)
        if ticket.assignee_actor_id and ticket.status not in (S.DONE, S.CANCELLED):
            if ticket.status == S.IN_PROGRESS and ticket.checkout_run_id is None:
                await self._set_status(ticket.id, S.TODO, run_id=None, comment=None)
            await office.wakes.enqueue(ticket.assignee_actor_id, WakeSource.MANUAL, ticket_id=ticket.id, payload={"resumed": True})
        office.scheduler.kick()
        return await self._publish(ticket.id)

    async def steer(self, ref: int | str, text: str, *, by: str) -> Ticket:
        """Extra direction for the AI: a running run hears it at its next tool call; otherwise the next wake."""
        office = self.office
        ticket = await office.tickets.get(ref)
        text = text.strip()
        if not text:
            raise StageError("Chỉ dẫn trống")
        name = await self.office.teams.name_of(by)
        comment = await office.tickets.add_comment(ticket.id, f"🧭 Chỉ dẫn từ {name}: {text}", author_kind="steer", author_id=by)
        # the stage it was given in, for the binding directive it becomes (AO-18)
        await office.audit.record("stage:steer", "given", ticket_id=ticket.id, target=ticket.key, detail={"comment_id": comment.id, "stage": ticket.stage, "by": by})
        if ticket.assignee_actor_id and ticket.status not in (S.DONE, S.CANCELLED):
            await office.wakes.enqueue(ticket.assignee_actor_id, WakeSource.COMMENT, ticket_id=ticket.id, payload={"steer": text, "by": name})
            office.scheduler.kick()
        return await self._publish(ticket.id)

    async def retry(self, ref: int | str, *, by: str) -> Ticket:
        office = self.office
        ticket = await office.tickets.get(ref)
        if not ticket.stage:
            raise StageError(f"{ticket.key} không chạy theo quy trình giai đoạn")
        current = await self.current_run(ticket)
        if current is not None and current.finished_at is None:
            await office.db.execute(
                "UPDATE stage_runs SET finished_at = ?, outcome = ?, summary = ? WHERE id = ?", (utcnow(), StageOutcome.STOPPED.value, "retry", current.id)
            )
        await self._open_run(ticket.id, ticket.stage)
        await office.db.execute("UPDATE tickets SET paused = 0 WHERE id = ?", (ticket.id,))
        await self._set_status(ticket.id, S.TODO, run_id=None, comment=f"🔁 Làm lại giai đoạn {stage_title(ticket.stage)} ({await self.office.teams.name_of(by)})")
        await office.wakes.drop_network(ticket.id, "retried by a person")  # a held wake would hold the new one too
        await office.wakes.drop_sign_in(ticket.id, "retried by a person")
        if office.preflight is not None:
            office.preflight.forget()
        if ticket.assignee_actor_id:
            await office.wakes.enqueue(ticket.assignee_actor_id, WakeSource.MANUAL, ticket_id=ticket.id, payload={"retry": True})
        office.scheduler.kick()
        return await self._publish(ticket.id)

    async def stop(self, ref: int | str, *, by: str, reason: str = "", keep_run: str | None = None) -> Ticket:
        """`keep_run`: the run asking for the stop from one of its tools; cancelling it would cut its own tool off."""
        office = self.office
        ticket = await office.tickets.get(ref)
        for run in await office.runs.for_ticket(ticket.id, limit=5):
            if run.status.value == "running" and run.id != keep_run:
                await office.scheduler.stop_run(run.id)
        current = await self.current_run(ticket)
        if current is not None and current.finished_at is None:
            await office.db.execute(
                "UPDATE stage_runs SET finished_at = ?, outcome = ?, summary = ? WHERE id = ?",
                (utcnow(), StageOutcome.STOPPED.value, reason[:2000], current.id),
            )
        await office.db.execute("UPDATE tickets SET paused = 1 WHERE id = ?", (ticket.id,))
        await office.tickets.add_comment(ticket.id, f"⏹ Dừng giai đoạn bởi {await self.office.teams.name_of(by)}" + (f": {reason}" if reason else ""), author_kind="system", author_id=None)
        return await self._publish(ticket.id)

    # ---- status (derived) --------------------------------------------------------------------------------

    async def status(
        self, ref: int | str | Ticket, *, viewer: str | None = None, queue: dict[int, tuple[int, int]] | None = None
    ) -> dict[str, Any]:
        """`queue`: TicketService.queue_positions() read once by a caller that asks for many tickets (the board)."""
        office = self.office
        ticket = ref if isinstance(ref, Ticket) else await office.tickets.get(ref)
        srun = await self.current_run(ticket)
        cards = await office.interactions.pending(ticket_id=ticket.id)
        pending = [i for i in cards if i.kind.value in WAITING_KINDS]
        running = [r for r in await office.runs.for_ticket(ticket.id, limit=5) if r.status.value == "running"]
        who: list[str] = []
        needs_viewer = False
        status = StageStatus.IDLE
        label: str | None = None
        waiting = await office.tickets.queue_blockers(ticket.id) if ticket.stage and ticket.status == S.BLOCKED else []
        place = None
        if waiting:
            where = (queue if queue is not None else await office.tickets.queue_positions()).get(ticket.id)
            place = where[1] if where else None
        if ticket.status == S.DONE:
            status = StageStatus.DONE
            # what the run after the ticket proposes to keep waits for a person on the done ticket (AO-78)
            needs_viewer = viewer is not None and any(i.kind == InteractionKind.REVIEW_LEARNED for i in cards)
        elif not ticket.stage and not await self._without_workflow_active(ticket, pending=bool(pending), running=bool(running)):
            status = StageStatus.NOT_STARTED
        elif ticket.paused:
            status = StageStatus.PAUSED
        elif waiting:  # waits its turn in the project's queue: its held wake must not read as "queued" (SI-31)
            deps = [k for k in await office.tickets.open_blockers(ticket.id) if k not in waiting]
            if deps:  # a real dependency as well: red, whatever its place in line (AO-15)
                status = StageStatus.BLOCKED
                label = f"bị chặn bởi {', '.join(deps)}"
            else:
                status = StageStatus.IN_LINE
                label = f"#{place} trong hàng" if place else f"đang chờ {', '.join(waiting)} xong"
        elif pending:
            status = StageStatus.NEEDS_YOU
            who = [ANYONE]  # anyone may answer a card
            needs_viewer = viewer is not None
        elif running:
            status = StageStatus.WORKING
        elif ticket.assignee_actor_id and (wake := await office.wakes.pending_for(ticket.assignee_actor_id, ticket.id)):
            status = StageStatus.QUEUED
            if wake.payload.get("network") and wake.not_before:
                status = StageStatus.WAITING_NETWORK
                label = f"chờ mạng, thử lại lúc {datetime.fromisoformat(wake.not_before).astimezone():%H:%M}"  # the office machine's time
            elif office.waits.reason(ticket.id) == "quota" and (hold := office.scheduler.quota_hold()):
                status = StageStatus.WAITING_QUOTA
                if hold["until"] is not None:
                    label = f"chờ hạn mức AI · chạy lại ~{datetime.fromtimestamp(hold['until']).astimezone():%H:%M}"
            elif same := office.scheduler.waiting.get(ticket.id):  # another build touches the same files
                waiting, label = [same[0]], same[1]
        elif ticket.status == S.BLOCKED or await office.tickets.open_blockers(ticket.id):
            status = StageStatus.BLOCKED
        elif srun is not None and srun.outcome == StageOutcome.COMPLETED.value and ticket.status == S.IN_REVIEW:
            status = StageStatus.WAITING_EXTERNAL
        elif ticket.status == S.IN_REVIEW:
            # the AI stopped for a person without a question card (its last comment says what for)
            status = StageStatus.NEEDS_YOU
            who = [ANYONE]
            needs_viewer = viewer is not None
        else:
            last = await office.runs.for_ticket(ticket.id, limit=1)
            if last and last[0].status.value == "failed":
                status = StageStatus.FAILED
        if not ticket.stage and status not in (StageStatus.NOT_STARTED, StageStatus.DONE) and ticket.status != S.CANCELLED:
            if running:
                label = "đang chạy"
            elif pending or ticket.status == S.IN_REVIEW:
                label = "chờ người"
        steps = srun.steps if srun else []
        usage = dict(srun.usage) if srun else {}
        if running:  # the tokens of the turn going now, before its end adds them to the stage (AO-16)
            for key, n in (await office.runs.live_usage(ticket.id)).items():
                usage[key] = int(usage.get(key) or 0) + n
        # every run of the ticket, review runs too: the same runs whose cost_usd the budget chip adds up (AO-46)
        ticket_usage = await office.runs.usage_summary(ticket_ids=[ticket.id])
        return {
            "ticket": ticket.key,
            "title": ticket.title,
            "stage": ticket.stage,
            "stage_title": stage_title(ticket.stage),
            "template": ticket.stage_template,
            "status": status.value,
            "status_label": label or STAGE_STATUS_VI[status],
            "waiting_for": waiting[0] if waiting else None,
            "queue_position": place,
            "who": who,
            "needs_viewer": needs_viewer,
            "run_id": running[0].id if running else None,
            "attempt": srun.attempt if srun else 0,
            "steps": [s.model_dump() for s in steps],
            "steps_done": sum(1 for s in steps if s.done),
            "usage": usage,
            "ticket_usage": ticket_usage,
            "paused": ticket.paused,
            "jira_key": ticket.jira_key,
            "pr_url": ticket.pr_url,
            "waivers": srun.waivers if srun else [],
            "rounds": srun.rounds if srun else [],
            "round_limit": self.round_limit(ticket),
        }

    # ---- helpers ----------------------------------------------------------------------------------------

    async def _without_workflow_active(self, ticket: Ticket, *, pending: bool, running: bool) -> bool:
        """A ticket without a workflow still shows on VIỆC while it runs, waits to run or waits for a person (AO-92
        BR-1); the same rule as BOARD_WITHOUT_WORKFLOW in the board's query."""
        if pending or running or ticket.status in (S.IN_PROGRESS, S.IN_REVIEW):
            return True
        return bool(ticket.assignee_actor_id and await self.office.wakes.pending_for(ticket.assignee_actor_id, ticket.id))

    async def _set_status(self, ticket_id: int, to: TicketStatus, *, run_id: str | None, comment: str | None) -> None:
        office = self.office
        ticket = await office.tickets.get(ticket_id)
        if ticket.status == to:
            if comment:
                await office.tickets.add_comment(ticket.id, comment, author_kind="system", author_id=None)
            return
        if ticket.checkout_run_id and ticket.checkout_run_id != run_id:
            # Another run owns the ticket right now (e.g. a comment woke the AI). Leave the status to that run;
            # the stage change and the queued wake are already recorded.
            if comment:
                await office.tickets.add_comment(ticket.id, comment, author_kind="system", author_id=None)
            return
        try:
            await office.tickets.transition(ticket.id, to, by="office", run_id=run_id, comment=comment)
        except InvalidTransition:
            # e.g. blocked → done is not a manual transition; stages own the ticket status, so set it directly.
            await office.db.execute(
                "UPDATE tickets SET status = ?, checkout_run_id = NULL, updated_at = ? WHERE id = ?", (to.value, utcnow(), ticket.id)
            )
            if comment:
                await office.tickets.add_comment(ticket.id, comment, author_kind="system", author_id=None)

    async def _publish(self, ticket_id: int) -> Ticket:
        ticket = await self.office.tickets.get(ticket_id)
        self.office.bus.publish("ticket.updated", ticket=ticket.model_dump())
        self.office.bus.publish("ticket.stage", ticket_id=ticket.id, stage=ticket.stage)
        return ticket


def _stage_run(row: dict[str, Any]) -> StageRun:
    return StageRun(
        id=row["id"],
        ticket_id=row["ticket_id"],
        stage=row["stage"],
        attempt=row["attempt"],
        session_id=row["session_id"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        outcome=row["outcome"],
        summary=row["summary"],
        usage=json.loads(row["usage_json"] or "{}"),
        cost_usd=row["cost_usd"] or 0.0,
        rules=json.loads(row["rules_json"] or "[]"),
        checks=json.loads(row["checks_json"] or "[]"),
        steps=[Step.model_validate(s) for s in json.loads(row["steps_json"] or "[]")],
        review=json.loads(row["review_json"] or "{}"),
        waivers=json.loads(row["waivers_json"] or "[]"),
        rounds=json.loads(row["rounds_json"] or "[]"),
        ci=json.loads(row["ci_json"] or "{}"),
        waiting=json.loads(row["waiting_json"] or "{}"),
    )


def _tool_card(result: CheckResult) -> dict[str, str]:
    """The waiver the office asks for itself when an external check's tool did not answer (AO-37)."""
    reason = (
        f"Office tạo thẻ, AI không được giao sửa: {result.summary}. "
        "Duyệt để miễn check này; từ chối để chạy lại check khi công cụ đã trả lời được."
    )
    return {"check": result.id, "reason": reason}


def _apply_waivers(results: list[CheckResult], waivers: list[dict[str, Any]]) -> list[CheckResult]:
    """A failed check the run has a waiver for counts as passed, marked so nobody takes it for a real pass. A check
    that passes on its own stays unmarked; no_secrets is never waived, whatever was saved."""
    by_check = {w["check"]: w for w in waivers}
    out: list[CheckResult] = []
    for r in results:
        w = by_check.get(r.id)
        if r.failed and w is not None and r.id not in UNWAIVABLE:
            mark = {k: w.get(k) for k in ("by", "by_name", "reason", "at", "via")}
            r = r.model_copy(update={"status": "passed", "summary": f"⚠️ đã miễn ({r.summary})", "data": {**r.data, "waived": mark}})
        out.append(r)
    return out
