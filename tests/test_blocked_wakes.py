"""AO-84: a wake of a ticket blocked by another stays pending instead of starting a run that checkout cancels."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.run import WakeSource
from mimions.domain.work import Ticket, TicketStatus

from .fakes import FakeRuntime
from .seed import install_positions, seed_db


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
async def office(tmp_path: Path, runtime: FakeRuntime) -> AsyncIterator[Office]:
    office = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05), runtime=runtime)
    seed_db(office.settings.db_path)
    await office.open()
    await install_positions(office)
    yield office
    await office.scheduler.shutdown()
    await office.db.close()


async def _blocked_pair(office: Office) -> tuple[Ticket, Ticket]:
    ai = (await office.ensure_ai()).id
    blocker = await office.tickets.create("Thiết kế bảng giá", description="x")
    blocked = await office.tickets.create(
        "Hiển thị chi phí", description="x", assignee_actor_id=ai, status=TicketStatus.BLOCKED, blocked_by=[blocker.id]
    )
    return blocker, blocked


async def _wakes_of(office: Office, ticket: Ticket) -> list[dict[str, Any]]:
    rows = await office.db.fetchall("SELECT status, payload_json FROM wake_requests WHERE ticket_id = ? ORDER BY id", (ticket.id,))
    return [{"status": r["status"], "reasons": json.loads(r["payload_json"])["reasons"]} for r in rows]


def _running(office: Office) -> set[int]:
    return {b["ticket_id"] for b in office.scheduler.busy() if b["kind"] == "ticket"}


async def test_ac1_comment_wake_of_ticket_blocked_by_open_ticket_stays_pending(office: Office) -> None:
    _, blocked = await _blocked_pair(office)
    await office.wakes.enqueue(blocked.assignee_actor_id, WakeSource.COMMENT, ticket_id=blocked.id, payload={"comment_id": 7})

    started = await office.scheduler.tick()

    assert started == []
    assert await _wakes_of(office, blocked) == [{"status": "pending", "reasons": [{"source": "comment", "comment_id": 7}]}]


async def test_ac1_held_wake_is_counted_as_waiting_for_its_blocker_after_another_wait(office: Office) -> None:
    blocker, blocked = await _blocked_pair(office)
    await office.wakes.enqueue(blocked.assignee_actor_id, WakeSource.COMMENT, ticket_id=blocked.id, payload={"comment_id": 7})
    await office.waits.track(blocked.id, "capacity")  # an earlier tick found every slot busy

    await office.scheduler.tick()

    rows = await office.db.fetchall("SELECT reason, cause_key FROM ticket_waits WHERE ticket_id = ? AND ended_at IS NULL", (blocked.id,))
    assert rows == [{"reason": "blocker", "cause_key": blocker.key}]


async def test_ac2_change_wake_of_blocked_ticket_still_runs(office: Office, runtime: FakeRuntime) -> None:
    runtime.hold = asyncio.Event()
    _, blocked = await _blocked_pair(office)
    await office.wakes.enqueue(blocked.assignee_actor_id, WakeSource.COMMENT, ticket_id=blocked.id, payload={"change": True})

    started = await office.scheduler.tick()

    assert len(started) == 1
    assert _running(office) == {blocked.id}


async def test_ac3_held_comment_reaches_the_run_after_the_blocker_closes(office: Office, runtime: FakeRuntime) -> None:
    runtime.hold = asyncio.Event()
    blocker, blocked = await _blocked_pair(office)
    await office.wakes.enqueue(blocked.assignee_actor_id, WakeSource.COMMENT, ticket_id=blocked.id, payload={"comment_id": 7})
    await office.scheduler.tick()

    await office.tickets.transition(blocker.id, TicketStatus.CANCELLED, by="user")
    started = await office.scheduler.tick()

    assert len(started) == 1
    assert _running(office) == {blocked.id}
    assert await _wakes_of(office, blocked) == [
        {"status": "claimed", "reasons": [{"source": "comment", "comment_id": 7}, {"source": "blockers_resolved"}]}
    ]
