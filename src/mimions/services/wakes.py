"""Wake requests: the durable queue that says "actor X should look at Y"."""

from __future__ import annotations

import json
from typing import Any

from mimions.domain.ids import utcnow
from mimions.domain.run import WakeRequest, WakeSource
from mimions.store import Database, Tx

HOLD = "UPDATE wake_requests SET not_before = ?, payload_json = json_set(payload_json, ?, json(?)) WHERE id = ? AND status = 'pending'"
PRIORITY_RANK = "CASE t.priority WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'low' THEN 3 ELSE 2 END"

class WakeService:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def enqueue(
        self,
        actor_id: str,
        source: WakeSource,
        *,
        ticket_id: int | None = None,
        conversation_id: str | None = None,
        payload: dict[str, Any] | None = None,
        not_before: str | None = None,
        tx: Tx | None = None,
    ) -> int:
        args = (actor_id, source, ticket_id, conversation_id, payload or {}, not_before)
        if tx is None:
            async with self.db.tx() as own:
                return await self._enqueue(own, *args)
        return await self._enqueue(tx, *args)

    async def _enqueue(
        self,
        tx: Tx,
        actor_id: str,
        source: WakeSource,
        ticket_id: int | None,
        conversation_id: str | None,
        payload: dict[str, Any],
        not_before: str | None,
    ) -> int:
        # Coalesce: one pending wake per (actor, ticket, conversation); keep every reason.
        existing = await tx.fetchone(
            "SELECT id, payload_json FROM wake_requests WHERE status = 'pending' AND actor_id = ? "
            "AND ticket_id IS ? AND conversation_id IS ?",
            (actor_id, ticket_id, conversation_id),
        )
        if existing:
            merged = json.loads(existing["payload_json"])
            merged.setdefault("reasons", []).append({"source": source.value, **payload})
            await tx.execute(
                "UPDATE wake_requests SET coalesced = coalesced + 1, payload_json = ? WHERE id = ?",
                (json.dumps(merged, ensure_ascii=False), existing["id"]),
            )
            return int(existing["id"])
        body = {"reasons": [{"source": source.value, **payload}]}
        cur = await tx.execute(
            "INSERT INTO wake_requests(actor_id, ticket_id, conversation_id, source, payload_json, status, not_before, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
            (actor_id, ticket_id, conversation_id, source.value, json.dumps(body, ensure_ascii=False), not_before, utcnow()),
        )
        return int(cur.lastrowid or 0)

    async def wait_network(self, actor_id: str, ticket_id: int, *, api: str, command: str | None, not_before: str) -> int:
        """Hold the ticket's wake until the network is back (AO-36): only NetworkWaitService lets it go, `not_before`
        is the time of the next probe. A wake already pending for the ticket is held with it."""
        async with self.db.tx() as tx:
            wake_id = await self._enqueue(tx, actor_id, WakeSource.MANUAL, ticket_id, None, {"retry": "network", "command": command}, not_before)
            await tx.execute(
                "UPDATE wake_requests SET not_before = ?, payload_json = json_set(payload_json, '$.network', json(?)) WHERE id = ?",
                (not_before, json.dumps({"api": api, "since": utcnow()}), wake_id),
            )
        return wake_id

    async def network_waits(self) -> list[WakeRequest]:
        """The pending wakes held until the network is back, oldest first."""
        rows = await self.db.fetchall(
            "SELECT * FROM wake_requests WHERE status = 'pending' AND json_extract(payload_json, '$.network') IS NOT NULL ORDER BY id"
        )
        return [_wake(r) for r in rows]

    async def release_network(self, wake_ids: list[int]) -> None:
        """The network is back: the wakes are due now."""
        for wake_id in wake_ids:
            await self.db.execute(
                "UPDATE wake_requests SET not_before = NULL, payload_json = json_remove(payload_json, '$.network') WHERE id = ? AND status = 'pending'",
                (wake_id,),
            )

    async def delay_network(self, wake_ids: list[int], not_before: str) -> None:
        """Still no network: the next probe is at `not_before`."""
        for wake_id in wake_ids:
            await self.db.execute("UPDATE wake_requests SET not_before = ? WHERE id = ? AND status = 'pending'", (not_before, wake_id))

    async def drop_network(self, ticket_id: int, reason: str) -> None:
        """A person took the ticket over (paused it, asked to redo the stage): it no longer waits for the network."""
        await self.db.execute(
            "UPDATE wake_requests SET status = 'dropped', payload_json = json_set(payload_json, '$.dropped', ?) "
            "WHERE ticket_id = ? AND status = 'pending' AND json_extract(payload_json, '$.network') IS NOT NULL",
            (reason, ticket_id),
        )

    async def hold(self, wake_id: int, key: str, body: dict[str, Any], not_before: str) -> None:
        """Hold a pending wake under `key` ("network" or "sign_in") until NetworkWaitService lets it go (AO-49: the
        check before a run failed); `not_before` is the time of the next check."""
        await self.db.execute(HOLD, (not_before, f"$.{key}", json.dumps(body), wake_id))

    async def wait_sign_in(self, actor_id: str, ticket_id: int, *, runtime: str, not_before: str) -> int:
        """Hold the ticket's wake until `runtime` is signed in again (AO-49), like wait_network."""
        async with self.db.tx() as tx:
            wake_id = await self._enqueue(tx, actor_id, WakeSource.MANUAL, ticket_id, None, {"retry": "sign_in"}, not_before)
            await tx.execute(HOLD, (not_before, "$.sign_in", json.dumps({"runtime": runtime, "since": utcnow()}), wake_id))
        return wake_id

    async def sign_in_waits(self) -> list[WakeRequest]:
        """The pending wakes held until their runtime is signed in, oldest first."""
        rows = await self.db.fetchall(
            "SELECT * FROM wake_requests WHERE status = 'pending' AND json_extract(payload_json, '$.sign_in') IS NOT NULL ORDER BY id"
        )
        return [_wake(r) for r in rows]

    async def release_sign_in(self, wake_ids: list[int]) -> None:
        """Signed in: the wakes are due now, marked so a run that fails to sign in again goes to a person (AO-49 BR-3)."""
        for wake_id in wake_ids:
            await self.db.execute(
                "UPDATE wake_requests SET not_before = NULL, payload_json = json_set(json_remove(payload_json, '$.sign_in'), '$.after_sign_in', json('true')) "
                "WHERE id = ? AND status = 'pending'",
                (wake_id,),
            )

    async def drop_sign_in(self, ticket_id: int, reason: str) -> None:
        """A person took the ticket over: it no longer waits for a sign-in."""
        await self.db.execute(
            "UPDATE wake_requests SET status = 'dropped', payload_json = json_set(payload_json, '$.dropped', ?) "
            "WHERE ticket_id = ? AND status = 'pending' AND json_extract(payload_json, '$.sign_in') IS NOT NULL",
            (reason, ticket_id),
        )

    async def pending(self, limit: int = 100, *, due_only: bool = False) -> list[WakeRequest]:
        sql = "SELECT w.* FROM wake_requests w LEFT JOIN tickets t ON t.id = w.ticket_id WHERE w.status = 'pending'"
        params: list[Any] = []
        if due_only:
            # a wake held for the network or a sign-in is due only once NetworkWaitService lets it go
            sql += (
                " AND (w.not_before IS NULL OR w.not_before <= ?) AND json_extract(w.payload_json, '$.network') IS NULL"
                " AND json_extract(w.payload_json, '$.sign_in') IS NULL"
            )
            params.append(utcnow())
        # a ticket of higher priority goes first when a slot frees; a chat counts as medium; same level: first come (AO-47)
        rows = await self.db.fetchall(sql + f" ORDER BY {PRIORITY_RANK}, w.id LIMIT ?", (*params, limit))
        return [_wake(r) for r in rows]

    async def pending_for(self, actor_id: str, ticket_id: int) -> WakeRequest | None:
        row = await self.db.fetchone(
            "SELECT * FROM wake_requests WHERE status = 'pending' AND actor_id = ? AND ticket_id = ?", (actor_id, ticket_id)
        )
        return _wake(row) if row else None

    async def claim(self, wake_id: int, run_id: str, tx: Tx) -> bool:
        cur = await tx.execute(
            "UPDATE wake_requests SET status = 'claimed', run_id = ? WHERE id = ? AND status = 'pending'",
            (run_id, wake_id),
        )
        return cur.rowcount == 1

    async def finish(self, run_id: str) -> None:
        await self.db.execute("UPDATE wake_requests SET status = 'done' WHERE run_id = ?", (run_id,))

    async def drop(self, wake_id: int, reason: str) -> None:
        await self.db.execute(
            "UPDATE wake_requests SET status = 'dropped', payload_json = json_set(payload_json, '$.dropped', ?) "
            "WHERE id = ?",
            (reason, wake_id),
        )

    async def drop_for_ticket(self, ticket_id: int, reason: str, tx: Tx) -> None:
        """Drop every pending wake of a ticket (it was closed: nothing is left to wake for)."""
        await tx.execute(
            "UPDATE wake_requests SET status = 'dropped', payload_json = json_set(payload_json, '$.dropped', ?) "
            "WHERE ticket_id = ? AND status = 'pending'",
            (reason, ticket_id),
        )

    async def drop_unchanged(self, wake: WakeRequest, reason: str) -> bool:
        """Drop `wake` only if it is still pending with the reasons it was read with (nothing coalesced or claimed since)."""
        cur = await self.db.execute(
            "UPDATE wake_requests SET status = 'dropped', payload_json = json_set(payload_json, '$.dropped', ?) "
            "WHERE id = ? AND status = 'pending' AND coalesced = ?",
            (reason, wake.id, wake.coalesced),
        )
        return cur.rowcount == 1


def only_comments(reasons: list[dict[str, Any]]) -> bool:
    """The wake only carries comments or directions from people (no change, answer, stage move or continuation)."""
    return bool(reasons) and all(r.get("steer") or r.get("comment_id") for r in reasons) and not any(r.get("change") for r in reasons)


def _wake(row: dict[str, Any]) -> WakeRequest:
    return WakeRequest(
        id=row["id"],
        actor_id=row["actor_id"],
        ticket_id=row["ticket_id"],
        conversation_id=row["conversation_id"],
        source=WakeSource(row["source"]),
        payload=json.loads(row["payload_json"]),
        status=row["status"],
        coalesced=row["coalesced"],
        not_before=row["not_before"],
        created_at=row["created_at"],
    )
