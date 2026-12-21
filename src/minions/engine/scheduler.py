"""Turns pending wake requests into runs, within the concurrency and quota limits.

Limits: one run per ticket (here, and enforced again by checkout), one chat run per actor, at most `max_runs`
in total: an actor works several tickets at once, each in its own worktree. A rate-limit warning lowers the cap by its kind and usage (see _warning_cap); a rejection pauses until the reset.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from minions.domain.errors import OfficeError
from minions.domain.ids import new_id
from minions.domain.org import ActorStatus
from minions.domain.run import RunStatus, WakeRequest
from minions.domain.work import ProjectAccess, Ticket, TicketStatus
from minions.engine import overlap
from minions.services.wakes import only_comments

if TYPE_CHECKING:
    from minions.app import Office

FINISH_STAGES = ("pr", "close")
FINISH_SLOTS = 2  # runs of finishing stages allowed beyond max_concurrent_runs
log = logging.getLogger(__name__)
CLOSED = {TicketStatus.DONE, TicketStatus.CANCELLED}
NOT_RUN = {*CLOSED, TicketStatus.BACKLOG}  # a wake never runs these: closed, or put aside by a person (AO-99)
FOOTPRINT_TTL_S = 30.0
# A seven-day warning comes early and lasts until the reset (AO-82): the cap stays whole below the first share, halves
# below the second and drops to 1 from there. Any other warning (five_hour, unknown kind or usage) drops it to 1.
WEEKLY_HALF_CAP = 0.85
WEEKLY_ONE_RUN = 0.90


def _warning_cap(info: dict[str, Any], max_runs: int) -> int:
    """How many runs a rate-limit warning of one kind leaves."""
    utilization = info.get("utilization")
    if not str(info.get("kind") or "").startswith("seven_day") or utilization is None:
        return 1
    if float(utilization) < WEEKLY_HALF_CAP:
        return max_runs
    if float(utilization) < WEEKLY_ONE_RUN:
        return max(1, max_runs // 2)
    return 1


def _quota_hold(info: dict[str, Any], share: float) -> float:
    """Until when a quota report holds new ticket runs: its reset when it says `share` or more is used, else 0."""
    utilization, resets = info.get("utilization"), info.get("resets_at")
    if utilization is None or not resets or float(utilization) < share:
        return 0.0
    return float(resets)


def _came_first(mine: str | None, theirs: str | None) -> bool:
    """This ticket started its code stage before the other one (or the other never did): it does not wait for it."""
    return mine is not None and (theirs is None or mine < theirs)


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
        # (ticket_id, reader) → (read at, (parts of files it touches, their sizes))
        self._prints: dict[tuple[int, str], tuple[float, tuple[dict[str, overlap.Ranges], dict[str, int]]]] = {}
        self._paused_until = 0.0
        self._tickets_held_until = 0.0  # the quota is almost used up: no new ticket run before this (AO-49 BR-4)
        self.hold: str | None = None  # why no new ticket run starts now (a restart waits for the runs in progress)
        self._quota_file = office.settings.data_dir / "quota.json"
        self._warnings: dict[str, dict[str, Any]] = {}  # kind → its last report while it warns or rejects
        self.last_rate_limit: dict[str, Any] | None = self._load_quota()
        self._kick = asyncio.Event()
        self._stopping = False

    # ---- quota awareness -------------------------------------------------------------------

    def observe_rate_limit(self, info: dict[str, Any]) -> None:
        if info.get("utilization") is not None:
            # only a report that says how much is used moves the hold: a plain "allowed" after a warning says nothing
            self._tickets_held_until = _quota_hold(info, self.office.settings.quota_hold)
            if self._tickets_held_until > time.time():
                log.warning("usage at %s of the limit; no new ticket run until %s", info["utilization"], info.get("resets_at"))
        self.last_rate_limit = {**info, "seen_at": time.time(), "tickets_held_until": self._tickets_held_until}
        status = info.get("status")
        if status == "rejected" and info.get("resets_at"):
            self._paused_until = float(info["resets_at"])
            log.warning("usage limit reached; pausing new runs until %s", info["resets_at"])
        kind = str(info.get("kind") or "")
        if status in ("allowed_warning", "rejected"):
            self._warnings[kind] = info
        else:
            self._warnings.pop(kind, None)
        try:  # kept across restarts so the quota line is never blank and the cap of every warning holds (AO-100)
            self._quota_file.write_text(json.dumps({**self.last_rate_limit, "warnings": self._warnings}), encoding="utf-8")
        except OSError:
            log.warning("could not save the last rate limit")

    def _load_quota(self) -> dict[str, Any] | None:
        try:
            info = json.loads(self._quota_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        resets = info.get("resets_at")
        if info.get("status") == "rejected" and resets and float(resets) > time.time():
            self._paused_until = float(resets)  # still over the limit: do not start runs that would fail
        held = info.get("tickets_held_until")
        if info.get("utilization") is not None or not isinstance(held, int | float):
            # the share may have changed since the report was saved: judge the saved report again
            self._tickets_held_until = _quota_hold(info, self.office.settings.quota_hold)
        else:  # the last report gave no usage: the hold an earlier report set still stands
            self._tickets_held_until = float(held)
        # a file saved before AO-100 has no map of warnings: its last report is the only one known
        saved = info.pop("warnings", None)
        reports = saved.values() if isinstance(saved, dict) else [info]
        now = time.time()
        for report in reports:
            resets = report.get("resets_at")
            if report.get("status") in ("allowed_warning", "rejected") and resets and float(resets) > now:
                self._warnings[str(report.get("kind") or "")] = report
        return info

    @property
    def capacity(self) -> int:
        if time.time() < self._paused_until:
            return 0
        limiting = self._limiting_warning()
        return self.max_runs if limiting is None else _warning_cap(limiting, self.max_runs)

    def _limiting_warning(self) -> dict[str, Any] | None:
        """The warning still in force that leaves the fewest runs, or None when none lowers the cap."""
        now = time.time()
        live = [info for info in self._warnings.values() if not info.get("resets_at") or float(info["resets_at"]) > now]
        limiting = min(live, key=lambda info: _warning_cap(info, self.max_runs), default=None)
        if limiting is None or _warning_cap(limiting, self.max_runs) >= self.max_runs:
            return None
        return limiting

    def quota_hold(self) -> dict[str, Any] | None:
        """{until, utilization, kind} while the quota holds new ticket runs: used up to settings.quota_hold, rejected, or a
        warning that lowers the cap (`until` is a Unix time, None when the report gave no reset in the future; `kind`
        is the limit that holds, e.g. five_hour or seven_day); else None."""
        now = time.time()
        info = self.last_rate_limit or {}
        if now < self._paused_until:
            until: float | None = self._paused_until
        elif now < self._tickets_held_until:
            until = self._tickets_held_until
        elif (limiting := self._limiting_warning()) is not None:
            info = limiting
            resets = info.get("resets_at")
            until = float(resets) if resets and float(resets) > now else None
        else:
            return None
        return {"until": until, "utilization": info.get("utilization"), "kind": info.get("kind")}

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
                await self._wait(wake, "restart")
                continue  # stays in the store: it runs after the restart; a chat is still answered (AO-41)
            if kind == "ticket" and time.time() < self._tickets_held_until:
                await self._wait(wake, "quota")
                continue  # a run started now would be rejected midway; runs in progress and chats go on (AO-49 BR-4)
            if (wake.actor_id, _slot(wake)) in self._busy:
                continue  # that ticket (or the actor's chat) already has a run: never two on the same work, and no wait
            # One extra slot is reserved for chat so the user always gets an answer.
            limit = self.capacity + (1 if kind == "chat" and self.capacity > 0 else 0)
            if len(self._running) >= limit and not (self.capacity > 0 and len(self._running) < self.capacity + FINISH_SLOTS and await self._finishing(wake)):
                # fewer runs than max_runs: the slot is missing only because the quota lowered the cap
                await self._wait(wake, "quota" if len(self._running) < self.max_runs else "capacity")
                continue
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
            if wake.ticket_id is not None:
                await self.office.waits.end(wake.ticket_id)
            self._busy[(wake.actor_id, _slot(wake))] = run_id
            if direct_project:
                self._direct_busy[run_id] = direct_project
            self._running[run_id] = asyncio.create_task(self._execute(wake, run_id, kind), name=run_id)
            started.append(run_id)
        return started

    async def _wait(self, wake: WakeRequest, reason: str, cause_key: str | None = None) -> None:
        """A ticket's wake is held now for `reason`: the stretch of waiting is kept for the numbers (AO-47)."""
        if wake.ticket_id is not None:
            await self.office.waits.track(wake.ticket_id, reason, cause_key)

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
        readiness = await office.preflight.check(office.providers.runtime_name(model))
        if readiness.problem is None:
            return True
        await office.preflight.hold(wake, ticket, readiness)
        return False

    async def _eligible(self, wake: WakeRequest) -> bool:
        office = self.office
        actor = await office.org.get_actor(wake.actor_id)
        if actor.status != ActorStatus.ACTIVE:
            await self._wait(wake, "paused")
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
        if ticket.status in NOT_RUN or ticket.assignee_actor_id != wake.actor_id:
            await office.wakes.drop(wake.id, f"ticket is {ticket.status.value} / reassigned")
            await office.waits.end(ticket.id)  # nothing is left to wait for: the new assignee's wake opens its own
            return False
        if ticket.paused:
            await self._wait(wake, "paused")
            return False  # stays pending until someone resumes the ticket
        if await office.budget.over(ticket):
            await self._wait(wake, "budget")
            return False  # a cost cap is reached (AO-24): paused again until a person raises the cap
        if ticket.status == TicketStatus.BLOCKED and (fronts := await office.tickets.queue_blockers(ticket.id)):
            # waits its turn in the project's queue (SI-31): no run may make its worktree before the ticket in front
            # is closed; the wake runs when BLOCKERS_RESOLVED is coalesced into it
            await self._wait(wake, "queue", fronts[0])
            return False
        if not wake.is_change and (blockers := await office.tickets.open_blockers(ticket.id)):
            # checkout would refuse the run and close the wake with its comments: it stays pending until
            # BLOCKERS_RESOLVED is coalesced into it
            await self._wait(wake, "blocker", blockers[0])
            return False
        # The stage is done and its gate card is open: the comments reach the AI after the answer.
        if ticket.stage and only_comments(wake.payload.get("reasons", [])) and await office.stages.waits_for_card(ticket):
            await office.waits.end(ticket.id)  # a wait for a person: counted from the card itself, never twice
            return False
        if await self._collides(ticket):
            await self._wait(wake, "overlap", self.waiting[ticket.id][0])
            return False
        return True

    async def _collides(self, ticket: Ticket) -> bool:
        """A code stage waits while another ticket that came to its code stage first edits the same part of a file."""
        found = await self._collision(ticket)
        before = self.waiting.get(ticket.id)
        # set or cleared in one step, after the answer is known: the status page reads it between two ticks
        if found is None:
            self.waiting.pop(ticket.id, None)
            return False
        key, why, until = found
        self.waiting[ticket.id] = (key, why)
        if before is None or before[0] != key:  # said once on the ticket, when the wait begins
            await self.office.tickets.add_comment(
                ticket.id, f"⏸ Tạm {why}. Minions tự chạy tiếp khi {key} {until}, bạn không cần làm gì.", author_kind="system", author_id=None
            )
        return True

    async def _collision(self, ticket: Ticket) -> tuple[str, str, str] | None:
        """(key waited for, why, until when) of the first ticket this one must wait for, or None.

        Rivals: the tickets running a code stage (what their plan names and their worktree changed), then the open
        tickets of the project that already had a code stage and whose worktree still differs from main (not merged
        yet). Of two tickets on the same lines, the one that came to its code stage first goes on (CD-3): a ticket that
        finished its build is never held behind one that just started. Only tickets of the same project share a repo,
        so only they can clash (AO-97)."""
        if not ticket.project_id or not ticket.stage or not await self._edits_code(ticket):
            return None
        since = await self._code_since(ticket)
        running = {int(slot.split(":", 1)[1]) for (_, slot) in self._busy if slot.startswith("ticket:")} - {ticket.id}
        for other_id in sorted(running):
            other = await self.office.tickets.get(other_id)
            if other.project_id != ticket.project_id:
                continue
            if not other.stage or not await self._edits_code(other) or _came_first(since, await self._code_since(other)):
                continue
            if files := await self._clash(ticket, other, overlap.footprint_lines):
                return other.key, self._why(ticket, other, files), "xong lượt đang chạy"
        for other in await self._unmerged_rivals(ticket, running):
            theirs = await self._code_since(other)
            if theirs is None or _came_first(since, theirs):
                continue
            if files := await self._clash(ticket, other, overlap.worktree_lines):
                return other.key, self._why(ticket, other, files), "được merge vào nhánh chính"
        return None

    async def _unmerged_rivals(self, ticket: Ticket, running: set[int]) -> list[Ticket]:
        """The other open root tickets of the same project that have no run now (AO-47 AC-7)."""
        if not ticket.project_id:
            return []
        rows = await self.office.db.fetchall(
            "SELECT id FROM tickets WHERE project_id = ? AND id <> ? AND parent_id IS NULL AND stage IS NOT NULL "
            "AND status NOT IN ('done', 'cancelled') ORDER BY id",
            (ticket.project_id, ticket.id),
        )
        return [await self.office.tickets.get(r["id"]) for r in rows if r["id"] not in running]

    async def _clash(self, ticket: Ticket, other: Ticket, read: overlap.FootprintReader) -> list[str]:
        mine, size = await self._footprint(ticket, overlap.footprint_lines)
        theirs, size2 = await self._footprint(other, read)
        return overlap.clashing(mine, theirs, {**size2, **size})

    def _why(self, ticket: Ticket, other: Ticket, files: list[str]) -> str:
        shown = ", ".join(files[:3]) + (f" (+{len(files) - 3})" if len(files) > 3 else "")
        if self.waiting.get(ticket.id, ("", ""))[0] != other.key:
            log.warning("%s waits for %s: both edit %s", ticket.key, other.key, shown)
        return f"chờ {other.key} vì cùng sửa một đoạn code trong {shown}"

    async def _code_since(self, ticket: Ticket) -> str | None:
        """When the ticket first started a stage that edits code (None: never)."""
        tpl = await self.office.teams.template(ticket)
        stages = [s.id for s in tpl.stages if overlap.edits_code(tpl, s.id)] if tpl else []
        if not stages:
            return None
        row = await self.office.db.fetchone(
            f"SELECT MIN(started_at) AS at FROM stage_runs WHERE ticket_id = ? AND stage IN ({','.join('?' * len(stages))})", (ticket.id, *stages)
        )
        return row["at"] if row else None

    async def _footprint(self, ticket: Ticket, read: overlap.FootprintReader) -> tuple[dict[str, overlap.Ranges], dict[str, int]]:
        """The parts of files a ticket touches and their sizes, read again at most every FOOTPRINT_TTL_S (it asks
        git: not on every tick)."""
        at, found = self._prints.get((ticket.id, read.__name__), (0.0, ({}, {})))
        if time.monotonic() - at > FOOTPRINT_TTL_S:
            found = await read(self.office, ticket)
            self._prints[(ticket.id, read.__name__)] = (time.monotonic(), found)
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
