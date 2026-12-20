"""Cost caps (AO-24): how much a ticket, and one attempt of a stage, may spend in USD. 0 = no cap.

The office setting gives the caps (`cost_cap_ticket_usd`, `cost_cap_stage_usd`); a ticket may carry its own ticket cap
(`cost_cap_usd` among its options). After each run the office compares what was spent with the caps: at 50% and 80% it
says so in the ticket and in its chat (Telegram follows the chat); at 100% it pauses the ticket and asks a person to
raise the cap or stop. A paused ticket that is resumed without a higher cap is paused again before any run starts.
The cost of a run is known when it ends, so a single run can go past the cap; the next one does not start."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from minions.domain.ids import utcnow
from minions.domain.work import S

from .test_scope import ticket_options

if TYPE_CHECKING:
    from minions.app import Office

log = logging.getLogger(__name__)

STEPS = (50, 80)  # percent of a cap at which people are told
MARK = "💰"
STOP = "⛔"


class Budget:
    def __init__(self, office: Office) -> None:
        self.office = office

    def caps(self, ticket: Any) -> tuple[float, float]:
        """(cap of the ticket, cap of one stage attempt) in USD; 0 = none."""
        settings = self.office.settings
        own = ticket_options(ticket).get("cost_cap_usd")
        return float(own if own is not None else settings.cost_cap_ticket_usd), float(settings.cost_cap_stage_usd)

    async def state(self, ticket: Any) -> dict[str, Any]:
        """What the ticket spent against its caps: the ticket header and the checks below read this."""
        db = self.office.db
        row = await db.fetchone("SELECT COALESCE(SUM(cost_usd), 0) AS c FROM runs WHERE ticket_id = ?", (ticket.id,))
        spent = float(row["c"] if row else 0)
        stage_spent = 0.0
        if ticket.stage:
            srow = await db.fetchone(
                "SELECT cost_usd FROM stage_runs WHERE ticket_id = ? AND stage = ? ORDER BY attempt DESC LIMIT 1", (ticket.id, ticket.stage)
            )
            stage_spent = float(srow["cost_usd"] or 0) if srow else 0.0
        cap, stage_cap = self.caps(ticket)
        percent = max(spent / cap * 100 if cap > 0 else 0.0, stage_spent / stage_cap * 100 if stage_cap > 0 else 0.0)
        return {
            "spent_usd": round(spent, 4), "cap_usd": cap, "stage_spent_usd": round(stage_spent, 4), "stage_cap_usd": stage_cap,
            "percent": round(percent, 1), "own_cap": ticket_options(ticket).get("cost_cap_usd"),
        }  # fmt: skip

    async def over(self, ticket: Any) -> bool:
        """Before a run starts: True when a cap is reached. The ticket is paused (once) with the reason."""
        cap, stage_cap = self.caps(ticket)
        if cap <= 0 and stage_cap <= 0:
            return False
        state = await self.state(ticket)
        if state["percent"] < 100:
            return False
        await self._stop(ticket, state)
        return True

    async def after_run(self, ticket_id: int) -> None:
        """After a run of the ticket ended: the 50% / 80% notes, or the stop at 100%."""
        ticket = await self.office.tickets.get(ticket_id)
        cap, stage_cap = self.caps(ticket)
        if (cap <= 0 and stage_cap <= 0) or ticket.status in (S.DONE, S.CANCELLED):
            return
        state = await self.state(ticket)
        if state["percent"] >= 100:
            await self._stop(ticket, state)
            return
        reached = [step for step in STEPS if state["percent"] >= step]
        if not reached:
            return
        text = f"{MARK} Chi phí đã tới {reached[-1]}% trần: {_words(state)}."
        await self._say_once(ticket, text)

    async def _stop(self, ticket: Any, state: dict[str, Any]) -> None:
        office = self.office
        text = (
            f"{STOP} Chi phí đã chạm trần: {_words(state)}. Ticket tạm dừng. "
            "Cho thêm: nâng trần ở nút “Kiểm tra” của ticket (hoặc Cài đặt › Kiểm tra) rồi bấm ▶ Tiếp. Dừng hẳn: Ép trạng thái → cancelled."
        )
        if ticket.paused:
            return  # already stopped and told
        await office.db.execute("UPDATE tickets SET paused = 1, updated_at = ? WHERE id = ?", (utcnow(), ticket.id))
        for run in await office.runs.for_ticket(ticket.id, limit=5):
            if run.status.value == "running":
                await office.scheduler.stop_run(run.id)
        updated = await office.tickets.get(ticket.id)
        office.bus.publish("ticket.updated", ticket=updated.model_dump())
        await office.audit.record("ticket:cost_cap", "paused", ticket_id=ticket.id, target=ticket.key, detail=state)
        await self._say_once(ticket, text, repeat=True)

    async def _say_once(self, ticket: Any, text: str, *, repeat: bool = False) -> None:
        """A note in the ticket and in its chat; the same words (same percent, same cap) reach the chat once.
        `repeat`: the ticket gets the note again (a person resumed it without raising the cap)."""
        office = self.office
        seen = await office.db.fetchone("SELECT 1 FROM comments WHERE ticket_id = ? AND body = ? LIMIT 1", (ticket.id, text))
        if seen and not repeat:
            return
        await office.tickets.add_comment(ticket.id, text, author_kind="system", author_id=None)
        if seen:
            return
        try:
            conv = await office.notifier._ticket_conv(ticket.model_dump())
            if conv:
                await office.chat.post_system(conv, f"{ticket.key} · {text}", meta={"ticket_key": ticket.key, "event": "cost_cap"})
        except Exception:
            log.exception("cost cap note of %s did not reach the chat", ticket.key)


def _words(state: dict[str, Any]) -> str:
    parts = []
    if state["cap_usd"] > 0:
        parts.append(f"ticket {state['spent_usd']:.2f}/{state['cap_usd']:.2f} USD")
    if state["stage_cap_usd"] > 0:
        parts.append(f"lượt stage {state['stage_spent_usd']:.2f}/{state['stage_cap_usd']:.2f} USD")
    return ", ".join(parts)
