"""What the office learns after a ticket (AO-78): one cheap run proposes skills, memories and KB items as drafts.

- A ticket that becomes done gets exactly one run (`purpose='learn'`, model `settings.learn_model`). The run has no
  tool at all: it reads the dossier and a digest of the ticket's runs in its prompt and answers one JSON object. The
  office writes the drafts itself, so nothing the run says reaches a file, the database or a secret on its own.
- Drafts stay out of every prompt until a person confirms them on one `review_learned` card (ticket chat and Inbox):
  a skill in `.drafts`, a memory with `draft = 1`, a KB item with status `proposed`.
- A ticket whose workflow has a close stage already distils its KB there: its run proposes skills and memories only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import TYPE_CHECKING, Any

from mimions.domain.errors import OfficeError
from mimions.domain.ids import new_id
from mimions.domain.knowledge import MemoryKind, SkillRef, SkillScope
from mimions.domain.run import Run, RunKind, RunStatus, TurnStatus
from mimions.domain.work import Interaction, InteractionKind, Ticket, TicketStatus
from mimions.runtimes.base import GateDecision, GateResult, TurnSpec
from mimions.services.knowledge import KINDS
from mimions.services.review import STRUCTURED_TOOL
from mimions.services.skills import SkillError, slug

if TYPE_CHECKING:
    from mimions.app import Office

log = logging.getLogger(__name__)

PURPOSE = "learn"
INPUT_LIMIT = 40_000  # characters of the run's prompt: the dossier and the digest of the ticket's runs (AO-78 Q3)
MAX_ITEMS = 5  # of each kind: a ticket teaches a few things, not a list to wade through
DIGEST_LINES = 15

SYSTEM = """\
You read what happened on one finished ticket of a software team and propose what the team should keep for next time.
- skills: a reusable procedure the AI followed or should have followed (steps, checklist). Only when it will recur.
- memories: one short sentence each (at most 300 characters): a lesson from a mistake, a project fact, a preference.
- kb: business facts, decisions, code notes the team should know (only when asked for below).
Propose nothing rather than something vague; never restate the ticket. Never include secrets, tokens or personal data.
Answer with the JSON object only."""


def schema(with_kb: bool) -> dict[str, Any]:
    """The answer of the run; `kb` only for a ticket whose workflow has no close stage."""
    text = {"type": "string"}
    properties: dict[str, Any] = {
        "skills": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": text, "description": text, "body": text},
                "required": ["name", "description", "body"],
            },
        },
        "memories": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"content": text, "kind": {"type": "string", "enum": ["lesson", "fact", "preference", "decision"]}},
                "required": ["content"],
            },
        },
    }
    if with_kb:
        properties["kb"] = {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"kind": {"type": "string", "enum": list(KINDS)}, "title": text, "content": text},
                "required": ["kind", "title", "content"],
            },
        }
    return {"type": "object", "properties": properties, "required": list(properties)}


class _AnswerOnlyGate:
    """The run may only hand back its answer: every other tool is refused."""

    async def before_tool(self, tool: str, args: dict[str, Any], tool_use_id: str | None) -> GateResult:
        if tool == STRUCTURED_TOOL:
            return GateResult(GateDecision.ALLOW)
        return GateResult(GateDecision.DENY, "This run has no tools: answer with the JSON object only.")

    async def after_tool(self, tool: str, args: dict[str, Any], result: Any) -> str | None:
        return None


class LearnService:
    def __init__(self, office: Office) -> None:
        self.office = office

    async def run_forever(self, ready: asyncio.Event | None = None) -> None:
        async with self.office.bus.subscribe() as queue:
            if ready:
                ready.set()
            while True:
                event = await queue.get()
                try:
                    await self.handle(event.kind, event.data)
                except Exception:  # one ticket's run must never stop the next one
                    log.exception("learning after a ticket failed")

    async def handle(self, kind: str, data: dict[str, Any]) -> Interaction | None:
        """A ticket that has just become done gets its run."""
        if kind != "ticket.updated" or data.get("previous") == TicketStatus.DONE.value:
            return None
        if data["ticket"]["status"] != TicketStatus.DONE.value:
            return None
        return await self.learn(int(data["ticket"]["id"]))

    async def learn(self, ticket_id: int) -> Interaction | None:
        """Run once for the ticket (R-1) and put its drafts on a card. None when it ran before or proposed nothing."""
        office = self.office
        if await office.db.fetchone("SELECT 1 FROM runs WHERE ticket_id = ? AND purpose = ?", (ticket_id, PURPOSE)):
            return None
        ticket = await office.tickets.get(ticket_id)
        template = await office.teams.template(ticket)
        with_kb = template is None or template.stage("close") is None
        ai = await office.ensure_ai()
        run_id = new_id("run")
        await office.runs.start(Run(id=run_id, actor_id=ai.id, kind=RunKind.SYSTEM, ticket_id=ticket.id))
        await office.db.execute("UPDATE runs SET purpose = ? WHERE id = ?", (PURPOSE, run_id))
        cwd = office.settings.workspaces_dir / "_learn"  # empty: the run reads nothing from a folder
        cwd.mkdir(parents=True, exist_ok=True)
        spec = TurnSpec(
            run_id=run_id,
            prompt=await self.brief(ticket),
            cwd=cwd,
            system_prompt=SYSTEM + f"\nWrite in {office.settings.language}." + ("" if with_kb else "\nDo not propose kb items."),
            model=office.settings.learn_model,
            tools=[],
            max_turns=3,
            show_thinking=False,
            output_schema=schema(with_kb),
        )

        async def sink(kind: str, payload: dict[str, Any]) -> None:
            await office.runs.event(run_id, kind, payload)

        result = None
        try:
            result = await office.runtime.run_turn(spec, _AnswerOnlyGate(), sink)
            result.usage.model = result.usage.model or spec.model or ""
        finally:
            ok = result is not None and result.status == TurnStatus.COMPLETED
            await office.runs.finish(
                run_id,
                RunStatus.SUCCEEDED if ok else RunStatus.FAILED,
                usage=result.usage if result is not None else None,
                cost_usd=result.cost_usd if result is not None else 0.0,
                error=None if ok or result is None else (result.error or "")[:300] or None,
            )
        if result is None or result.status != TurnStatus.COMPLETED:
            return None
        items = await self._save(ticket, ai, parse_answer(result.text, result.structured), with_kb)
        if not items:
            return None
        return await office.interactions.create(
            InteractionKind.REVIEW_LEARNED,
            {"ticket": ticket.key, "items": items, "team_id": ticket.team_id},
            actor_id=ai.id,
            ticket_id=ticket.id,
            run_id=run_id,
        )

    async def brief(self, ticket: Ticket) -> str:
        """The run's prompt: the ticket, its dossier and what went wrong or was asked in its runs, at most INPUT_LIMIT."""
        office = self.office
        dossier = await office.tickets.get_document(ticket.id, "dossier")
        parts = [
            f"# Ticket {ticket.key}: {ticket.title}",
            "# Dossier",
            dossier.body if dossier else "(none)",
            "# What happened in its runs",
            await self.digest(ticket.id) or "(nothing went wrong, nothing was asked)",
        ]
        return "\n\n".join(parts)[:INPUT_LIMIT]

    async def digest(self, ticket_id: int) -> str:
        """Tools that failed, checks that did not pass, and the questions asked with their answers."""
        db = self.office.db
        events = await db.fetchall(
            "SELECT e.kind, e.payload_json FROM run_events e JOIN runs r ON r.id = e.run_id WHERE r.ticket_id = ? "
            "AND e.kind IN ('tool_use', 'tool_result', 'check') ORDER BY e.id",
            (ticket_id,),
        )
        tool_of: dict[str, str] = {}
        tool_errors, checks = [], []
        for event in events:
            try:
                payload = json.loads(event["payload_json"] or "{}")
            except ValueError:
                continue
            if event["kind"] == "tool_use":
                tool_of[str(payload.get("id"))] = str(payload.get("tool") or "?")
            elif event["kind"] == "tool_result" and payload.get("error"):
                tool = tool_of.get(str(payload.get("id")), "?")
                tool_errors.append(f"- {tool}: {_line(payload.get('text'), 300)}")
            elif event["kind"] == "check" and payload.get("status") == "failed":
                checks.append(f"- {payload.get('id')}: {_line(payload.get('summary'), 300)}")
        questions = []
        for row in await db.fetchall(
            "SELECT payload_json, response_json FROM interactions WHERE ticket_id = ? AND kind = 'question' ORDER BY created_at",
            (ticket_id,),
        ):
            card, answer = json.loads(row["payload_json"] or "{}"), json.loads(row["response_json"] or "{}")
            questions.append(f"- {_line(card.get('question'), 400)} → {_line(answer.get('answer'), 400) or '(chưa trả lời)'}")
        groups = (("## Tool errors", tool_errors), ("## Checks that failed", checks), ("## Questions and answers", questions))
        return "\n\n".join(f"{title}\n" + "\n".join(lines[-DIGEST_LINES:]) for title, lines in groups if lines)

    async def _save(self, ticket: Ticket, ai: Any, answer: dict[str, Any], with_kb: bool) -> list[dict[str, Any]]:
        """Write each proposal as a draft; the card lists what was written, numbered from 1. One that cannot be written
        (a name already taken, too long) is left out."""
        office = self.office
        items: list[dict[str, Any]] = []
        for raw in _dicts(answer.get("skills"))[:MAX_ITEMS]:
            name = slug(str(raw.get("name") or ""))
            try:
                skill = await office.skills.save_draft(
                    SkillRef(scope=SkillScope.ACTOR, owner=ai.name, name=name), str(raw.get("description") or ""), str(raw.get("body") or ""), author=PURPOSE
                )
            except OfficeError as exc:
                log.info("learn %s: skill %r left out: %s", ticket.key, name, exc)
                continue
            items.append({"type": "skill", "ref": skill.ref.name, "owner": ai.name, "title": skill.ref.name, "text": skill.description})
        for raw in _dicts(answer.get("memories"))[:MAX_ITEMS]:
            try:
                memory = await office.memory.add(
                    ai, str(raw.get("content") or ""), kind=_memory_kind(raw.get("kind")), created_by=PURPOSE,
                    source_ticket_id=ticket.id, project_id=ticket.project_id, draft=True,
                )  # fmt: skip
            except ValueError as exc:
                log.info("learn %s: memory left out: %s", ticket.key, exc)
                continue
            if memory.created_by != PURPOSE or memory.source_ticket_id != ticket.id:
                continue  # the team already remembers it
            items.append({"type": "memory", "ref": memory.id, "title": memory.kind.value, "text": memory.content})
        for raw in _dicts(answer.get("kb"))[:MAX_ITEMS] if with_kb else []:
            try:
                item = await office.knowledge.note(
                    kind=str(raw.get("kind") or "fact"), title=str(raw.get("title") or ""), content=str(raw.get("content") or ""),
                    by=PURPOSE, team_id=ticket.team_id, project_id=ticket.project_id, ticket_id=ticket.id, status="proposed",
                )  # fmt: skip
            except OfficeError as exc:
                log.info("learn %s: KB item left out: %s", ticket.key, exc)
                continue
            items.append({"type": "kb", "ref": item.id, "title": item.title, "text": item.content})
        return [{"n": n, **item} for n, item in enumerate(items, 1)]

    async def answer(self, item: Interaction, response: dict[str, Any], *, by: str) -> Interaction:
        """Keep or drop each draft: `approved` false drops them all; `items` [{n, keep}] says it per item (kept when
        not named). A skill whose name is taken in the meantime refuses (422) before the card is resolved."""
        office = self.office
        keep_all = bool(response.get("approved", True))
        choices = {int(c["n"]): bool(c.get("keep")) for c in _dicts(response.get("items")) if str(c.get("n", "")).isdigit()}
        drafts = item.payload.get("items") or []
        kept = [d for d in drafts if keep_all and choices.get(int(d["n"]), True)]
        for draft in kept:
            if draft["type"] == "skill" and office.skills.exists(_skill_ref(draft)):
                raise SkillError(f"Mục {draft['n']}: đã có skill '{draft['ref']}'. Bỏ mục này hoặc đổi tên skill cũ trước")
        resolved = await office.interactions.resolve(item.id, {**response, "kept": [d["n"] for d in kept]}, by=by)
        for draft in drafts:
            try:
                await self._settle(draft, keep=draft in kept, by=by)
            except OfficeError as exc:
                log.warning("learn card %s: item %s: %s", item.id, draft.get("n"), exc)
        return resolved

    async def _settle(self, draft: dict[str, Any], *, keep: bool, by: str) -> None:
        office = self.office
        if draft["type"] == "skill":
            if keep:
                await office.skills.confirm_draft(_skill_ref(draft), author=by)
            else:
                await office.skills.drop_draft(_skill_ref(draft))
        elif draft["type"] == "memory":
            if keep:
                await office.memory.confirm(int(draft["ref"]))
            else:
                await office.memory.delete(int(draft["ref"]))
        elif draft["type"] == "kb":
            await office.knowledge.set_status(int(draft["ref"]), "verified" if keep else "rejected", by=by)


def parse_answer(text: str, structured: Any = None) -> dict[str, Any]:
    """The run's JSON object: the structured output, else the last object in its text (runtimes without structured
    output); {} when there is none."""
    if isinstance(structured, dict):
        return structured
    decoder = json.JSONDecoder()
    found: dict[str, Any] = {}
    for match in re.finditer(r"\{", text or ""):
        try:
            data, _ = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and {"skills", "memories"} & set(data):
            found = data
    return found


def _skill_ref(draft: dict[str, Any]) -> SkillRef:
    return SkillRef(scope=SkillScope.ACTOR, owner=str(draft["owner"]), name=str(draft["ref"]))


def _memory_kind(value: Any) -> MemoryKind:
    try:
        return MemoryKind(str(value or "lesson"))
    except ValueError:
        return MemoryKind.LESSON


def _dicts(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, dict)]


def _line(text: Any, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]
