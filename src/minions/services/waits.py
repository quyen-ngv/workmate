"""Stretches of time a ticket waits, with the reason, written where the office decides to hold it (AO-47).

The scheduler writes the reasons tied to a pending wake (queue, overlap, capacity, quota, budget, paused, restart), the
ticket service writes `blocker` (a blocked ticket has no wake). A row is written only when the reason or the ticket
waited for changes, not on every tick. Waits for a person are not written: they are the cards in `interactions`.
"""

from __future__ import annotations

from minions.domain.ids import utcnow
from minions.store import Database, Tx

REASONS = ("queue", "overlap", "blocker", "capacity", "quota", "budget", "paused", "restart", "human")
HELD_BY_TICKETS = "blocker"  # the one reason the scheduler does not write; it survives a restart of the office


class WaitService:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._open: dict[int, tuple[str, str | None]] = {}  # ticket_id → (reason, cause_key) of its open wait

    async def track(self, ticket_id: int, reason: str, cause_key: str | None = None, tx: Tx | None = None) -> None:
        """The ticket waits for `reason` (and `cause_key`) from now on, unless it already does."""
        if reason not in REASONS:
            raise ValueError(f"unknown wait reason: {reason}")
        if self._open.get(ticket_id) == (reason, cause_key):
            return
        if tx is None:
            async with self.db.tx() as own:
                await self._start(own, ticket_id, reason, cause_key)
        else:
            await self._start(tx, ticket_id, reason, cause_key)
        self._open[ticket_id] = (reason, cause_key)

    def reason(self, ticket_id: int) -> str | None:
        """The reason of the ticket's open wait written by the scheduler since the office started, or None."""
        found = self._open.get(ticket_id)
        return found[0] if found else None

    async def end(self, ticket_id: int, tx: Tx | None = None) -> None:
        """The ticket waits no more: its open wait ends now."""
        self._open.pop(ticket_id, None)
        sql, params = "UPDATE ticket_waits SET ended_at = ? WHERE ticket_id = ? AND ended_at IS NULL", (utcnow(), ticket_id)
        if tx is None:
            await self.db.execute(sql, params)
        else:
            await tx.execute(sql, params)

    async def end_unheld(self) -> int:
        """At start: the waits the scheduler opened end now (it opens them again on its first tick if they still
        hold); `blocker` waits go on. Returns how many ended."""
        cur = await self.db.execute(
            "UPDATE ticket_waits SET ended_at = ? WHERE ended_at IS NULL AND reason <> ?", (utcnow(), HELD_BY_TICKETS)
        )
        return int(cur.rowcount or 0)

    async def _start(self, tx: Tx, ticket_id: int, reason: str, cause_key: str | None) -> None:
        now = utcnow()
        await tx.execute("UPDATE ticket_waits SET ended_at = ? WHERE ticket_id = ? AND ended_at IS NULL", (now, ticket_id))
        await tx.execute(
            "INSERT INTO ticket_waits(ticket_id, reason, cause_key, started_at) VALUES (?, ?, ?, ?)", (ticket_id, reason, cause_key, now)
        )
