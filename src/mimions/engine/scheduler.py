"""Turns pending wake requests into runs, within the concurrency and quota limits.

Limits: one run per ticket (here, and enforced again by checkout), one chat run per actor, at most `max_runs`
in total: an actor works several tickets at once, each in its own worktree. A rate-limit warning drops the cap to 1; a rejection pauses until the reset.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from mimions.domain.errors import OfficeError
from mimions.domain.ids import new_id
from mimions.domain.org import ActorStatus
from mimions.domain.run import RunStatus, WakeRequest
from mimions.domain.work import ProjectAccess, Ticket, TicketStatus
from mimions.engine import overlap
from mimions.engine.executor import runtime_name
from mimions.services.wakes import only_comments

if TYPE_CHECKING:
    from mimions.app import Office

FINISH_STAGES = ("pr", "close")
FINISH_SLOTS = 2  # runs of finishing stages allowed beyond max_concurrent_runs
log = logging.getLogger(__name__)
CLOSED = {TicketStatus.DONE, TicketStatus.CANCELLED}
FOOTPRINT_TTL_S = 30.0
QUOTA_HOLD = 0.95  # share of the quota used from which no new ticket run starts until the reset (AO-49 BR-4)


def _quota_hold(info: dict[str, Any]) -> float:
    """Until when a quota report holds new ticket runs: its reset when it says QUOTA_HOLD or more is used, else 0."""
    utilization, resets = info.get("utilization"), info.get("resets_at")
    if utilization is None or not resets or float(utilization) < QUOTA_HOLD:
        return 0.0
    return float(resets)


def _slot(wake: WakeRequest) -> str:
    return "chat" if wake.ticket_id is None else f"ticket:{wake.ticket_id}"


class Scheduler:
    def __init__(self, office: Office, max_runs: int) -> None:
        self.office = office
        self.max_runs = max_runs
        self._running: dict[str, asyncio.Task[RunStatus]] = {}
        # (actor_id, "ticket" | "chat") → run_id. Chat turns are read-only, so an actor may answer a chat
        # while working on a ticket; each kind still runs one at a time per actor.
        self._busy: dict[tuple[str, str], str] = {}  # (actor_id, slot) → run_id; slot is "ticket:<id>" or "chat"
        self._direct_busy: dict[str, str] = {}  # run_id → project_id, for projects edited in place
        self.waiting: dict[int, tuple[str, str]] = {}  # ticket_id → (ticket key it waits for, why): same files
        self._prints: dict[int, tuple[float, tuple[dict[str, overlap.Ranges], dict[str, int]]]] = {}  # ticket_id → (read at, (parts of files it touches, their sizes))
        self._paused_until = 0.0
        self._tickets_held_until = 0.0  # the quota is almost used up: no new ticket run before this (AO-49 BR-4)
        self.hold: str | None = None  # why no new ticket run starts now (a restart waits for the runs in progress)
        self._quota_file = office.settings.data_dir / "quota.json"
        self.last_rate_limit: dict[str, Any] | None = self._load_quota()
        self._throttled = False
        self._kick = asyncio.Event()
        self._stopping = False

    # ---- quota awareness -------------------------------------------------------------------

    def observe_rate_limit(self, info: dict[str, Any]) -> None:
        if info.get("utilization") is not None:
            # only a report that says how much is used moves the hold: a plain "allowed" after a warning says nothing
            self._tickets_held_until = _quota_hold(info)
            if self._tickets_held_until > time.time():
                log.warning("usage at %s of the limit; no new ticket run until %s", info["utilization"], info.get("resets_at"))
        self.last_rate_limit = {**info, "seen_at": time.time(), "tickets_held_until": self._tickets_held_until}
        try:  # kept across restarts so the quota line is never blank
            self._quota_file.write_text(json.dumps(self.last_rate_limit), encoding="utf-8")
        except OSError:
            log.warning("could not save the last rate limit")
        status = info.get("status")
        if status == "rejected" and info.get("resets_at"):
            self._paused_until = float(info["resets_at"])
            log.warning("usage limit reached; pausing new runs until %s", info["resets_at"])
        self._throttled = status in ("allowed_warning", "rejected")

    def _load_quota(self) -> dict[str, Any] | None:
        try:
            info = json.loads(self._quota_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        resets = info.get("resets_at")
        if info.get("status") == "rejected" and resets and float(resets) > time.time():
            self._paused_until = float(resets)  # still over the limit: do not start runs that would fail
        held = info.get("tickets_held_until")
        self._tickets_held_until = float(held) if isinstance(held, int | float) else _quota_hold(info)
        return info

    @property
    def capacity(self) -> int:
        if time.time() < self._paused_until:
            return 0
        return 1 if self._throttled else self.max_runs

    @property
    def running(self) -> dict[str, str]:
        """actor_id → run_id of one of its ticket runs (or its chat run when it has no ticket run)."""
        out: dict[str, str] = {}
        for (actor_id, slot), run_id in self._busy.items():
            if slot != "chat" or actor_id not in out:
                out[actor_id] = run_id
        return out

    def busy(self) -> list[dict[str, Any]]:
        """The runs in progress: actor_id, kind ("ticket" | "chat"), run_id, ticket_id (None for a chat)."""
        return [
            {"actor_id": a, "kind": "chat" if s == "chat" else "ticket", "run_id": r, "ticket_id": None if s == "chat" else int(s.split(":", 1)[1])}
            for (a, s), r in self._busy.items()
        ]

    # ---- loop -----------------------------------------------------------------------------

    def kick(self) -> None:
        self._kick.set()

    async def run_forever(self, poll_s: float = 2.0) -> None:
        while not self._stopping:
            try:
                await self.tick()
            except Exception:
                log.exception("scheduler tick failed")
            self._kick.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._kick.wait(), poll_s)

    async def _finishing(self, wake: WakeRequest) -> bool:
        """A ticket at stage pr or close: a short turn that edits no code (the dossier, the pr-description), so it does
        not wait behind new tickets for a slot; up to FINISH_SLOTS of them run beyond the cap."""
        if wake.ticket_id is None:
            return False
        with contextlib.suppress(OfficeError):
            return (await self.office.tickets.get(wake.ticket_id)).stage in FINISH_STAGES
        return False

    async def tick(self) -> list[str]:
        started: list[str] = []
        for wake in await self.office.wakes.pending(due_only=True):
            kind = "chat" if wake.ticket_id is None else "ticket"
            if self.hold and kind == "ticket":
                continue  # stays in the store: it runs after the restart; a chat is still answered (AO-41)
            if kind == "ticket" and time.time() < self._tickets_held_until:
                continue  # a run started now would be rejected midway; runs in progress and chats go on (AO-49 BR-4)
            # One extra slot is reserved for chat so the user always gets an answer.
            limit = self.capacity + (1 if kind == "chat" and self.capacity > 0 else 0)
            if len(self._running) >= limit and not (self.capacity > 0 and len(self._running) < self.capacity + FINISH_SLOTS and await self._finishing(wake)):
                continue
            if (wake.actor_id, _slot(wake)) in self._busy:
                continue  # that ticket (or the actor's chat) already has a run: never two on the same work
            if not await self._eligible(wake):
                continue
            direct_project = await self._direct_project(wake)
            if direct_project and direct_project in self._direct_busy.values():
                continue  # someone is already editing that folder directly
            if kind == "ticket" and not await self._ready(wake):
                continue  # held until the runtime is signed in / its API answers (AO-49)
            run_id = new_id("run")
            async with self.office.db.tx() as tx:
                if not await self.office.wakes.claim(wake.id, run_id, tx):
                    continue
            self._busy[(wake.actor_id, _slot(wake))] = run_id
            if direct_project:
                self._direct_busy[run_id] = direct_project
            self._running[run_id] = asyncio.create_task(self._execute(wake, run_id, kind), name=run_id)
            started.append(run_id)
        return started

    async def _direct_project(self, wake: WakeRequest) -> str | None:
        if wake.ticket_id is None:
            return None
        ticket = await self.office.tickets.get(wake.ticket_id)
        if not ticket.project_id:
            return None
        project = await self.office.projects.get(ticket.project_id)
        return project.id if project.access == ProjectAccess.DIRECT and project.path else None

    async def _ready(self, wake: WakeRequest) -> bool:
        """The check before a ticket run (AO-49): a runtime that is not signed in or cannot reach its API starts no
        run, the wake is held instead. No check when the office runs without one (a runtime given by a test)."""
        office = self.office
        if office.preflight is None or wake.ticket_id is None:
            return True
        ticket = await office.tickets.get(wake.ticket_id)
        actor = await office.org.get_actor(wake.actor_id)
        model, _ = await office.executor.ticket_model(ticket, actor, await office.org.get_position(actor.position_id))
        readiness = await office.preflight.check(runtime_name(model))
        if readiness.problem is None:
            return True
        await office.preflight.hold(wake, ticket, readiness)
        return False

    async def _eligible(self, wake: WakeRequest) -> bool:
        office = self.office
        actor = await office.org.get_actor(wake.actor_id)
        if actor.status != ActorStatus.ACTIVE:
            return False  # stays pending until the actor is resumed
        if wake.ticket_id is None:
            if wake.conversation_id is None:
                await office.wakes.drop(wake.id, "nothing to work on")
                return False
            conv = await office.chat.get(wake.conversation_id)
            if conv.archived or wake.actor_id not in conv.actor_ids:
                await office.wakes.drop(wake.id, "conversation archived / actor left")
                return False
            return True
        ticket = await office.tickets.get(wake.ticket_id)
        if ticket.status in CLOSED or ticket.assignee_actor_id != wake.actor_id:
            await office.wakes.drop(wake.id, f"ticket is {ticket.status.value} / reassigned")
            return False
        if ticket.paused:
            return False  # stays pending until someone resumes the ticket
        if await office.budget.over(ticket):
            return False  # a cost cap is reached (AO-24): paused again until a person raises the cap
        if ticket.status == TicketStatus.BLOCKED and await office.tickets.queue_blockers(ticket.id):
            # waits its turn in the project's queue (SI-31): no run may make its worktree before the ticket in front
            # is closed; the wake runs when BLOCKERS_RESOLVED is coalesced into it
            return False
        # The stage is done and its gate card is open: the comments reach the AI after the answer.
        if ticket.stage and only_comments(wake.payload.get("reasons", [])) and await office.stages.waits_for_card(ticket):
            return False
        return not await self._collides(ticket)

    async def _collides(self, ticket: Ticket) -> bool:
        """A code stage waits while another ticket's code stage that touches one of the same files is running."""
        why = await self._collision(ticket)
        before = self.waiting.get(ticket.id)
        # set or cleared in one step, after the answer is known: the status page reads it between two ticks
        if why is None:
            self.waiting.pop(ticket.id, None)
        else:
            self.waiting[ticket.id] = why
            if before is None or before[0] != why[0]:  # said once on the ticket, when the wait begins
                await self.office.tickets.add_comment(
                    ticket.id, f"⏸ Tạm {why[1]}. Mimions tự chạy tiếp khi {why[0]} xong lượt đang chạy, bạn không cần làm gì.", author_kind="system", author_id=None
                )
        return why is not None

    async def _collision(self, ticket: Ticket) -> tuple[str, str] | None:
        office = self.office
        if not ticket.stage or not await self._edits_code(ticket):
            return None
        others = [int(slot.split(":", 1)[1]) for (_, slot) in self._busy if slot.startswith("ticket:")]
        for other_id in others:
            if other_id == ticket.id:
                continue
            other = await office.tickets.get(other_id)
            if not other.stage or not await self._edits_code(other):
                continue
            mine, size = await self._footprint(ticket)
            theirs, size2 = await self._footprint(other)
            files = overlap.clashing(mine, theirs, {**size2, **size})
            if files:
                shown = ", ".join(files[:3]) + (f" (+{len(files) - 3})" if len(files) > 3 else "")
                if self.waiting.get(ticket.id, ("", ""))[0] != other.key:
                    log.warning("%s waits for %s: both edit %s", ticket.key, other.key, shown)
                return other.key, f"chờ {other.key} vì cùng sửa một đoạn code trong {shown}"
        return None

    async def _footprint(self, ticket: Ticket) -> tuple[dict[str, overlap.Ranges], dict[str, int]]:
        """The parts of files a ticket touches and their sizes, read again at most every FOOTPRINT_TTL_S (it asks
        git: not on every tick)."""
        at, found = self._prints.get(ticket.id, (0.0, ({}, {})))
        if time.monotonic() - at > FOOTPRINT_TTL_S:
            found = await overlap.footprint_lines(self.office, ticket)
            self._prints[ticket.id] = (time.monotonic(), found)
        return found

    async def _edits_code(self, ticket: Ticket) -> bool:
        tpl = await self.office.teams.template(ticket)
        return tpl is not None and overlap.edits_code(tpl, ticket.stage)

    async def _execute(self, wake: WakeRequest, run_id: str, kind: str) -> RunStatus:
        try:
            if kind == "chat":
                return await self.office.executor.run_chat(wake, run_id)
            return await self.office.executor.run_ticket(wake, run_id)
        finally:
            self._running.pop(run_id, None)
            self._direct_busy.pop(run_id, None)
            if self._busy.get((wake.actor_id, _slot(wake))) == run_id:
                del self._busy[(wake.actor_id, _slot(wake))]
            self.kick()

    async def wait_idle(self, timeout: float | None = None) -> None:
        """Wait until no run is active and nothing is due (tests and one-shot CLI runs)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if self._running:
                await asyncio.wait(list(self._running.values()), timeout=1.0)
            else:
                if not await self.tick():
                    return
            if deadline is not None and time.monotonic() > deadline:
                raise TimeoutError("scheduler did not become idle")

    async def stop_run(self, run_id: str) -> None:
        self.office.executor.stop(run_id)
        await self.office.runtime.cancel(run_id)

    async def shutdown(self) -> None:
        self._stopping = True
        self.kick()
        for run_id in list(self._running):
            self.office.executor.stop(run_id)
            await self.office.runtime.cancel(run_id)
        if self._running:
            await asyncio.wait(list(self._running.values()), timeout=30)
