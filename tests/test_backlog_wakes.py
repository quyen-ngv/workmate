"""AO-99: a ticket a person put in the backlog (or closed) is never run by a wake; taking it out wakes the AI again.
The name of a skill keeps the letters of a Vietnamese title without their marks."""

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
from mimions.services.skills import slug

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


async def _ticket(office: Office, status: TicketStatus) -> Ticket:
    ai = (await office.ensure_ai()).id
    return await office.tickets.create("Đo lại chỉ số usage", description="x", assignee_actor_id=ai, status=status)


async def _wakes_of(office: Office, ticket: Ticket) -> list[dict[str, Any]]:
    rows = await office.db.fetchall("SELECT status, payload_json FROM wake_requests WHERE ticket_id = ? ORDER BY id", (ticket.id,))
    return [{"status": r["status"], "dropped": json.loads(r["payload_json"]).get("dropped")} for r in rows]


@pytest.mark.parametrize("status", [TicketStatus.BACKLOG, TicketStatus.DONE, TicketStatus.CANCELLED])
async def test_ac1_pending_wake_of_parked_ticket_starts_no_run(office: Office, status: TicketStatus) -> None:
    ticket = await _ticket(office, status)
    await office.wakes.enqueue(ticket.assignee_actor_id, WakeSource.BLOCKERS_RESOLVED, ticket_id=ticket.id)

    started = await office.scheduler.tick()

    assert started == []
    assert await _wakes_of(office, ticket) == [{"status": "dropped", "dropped": f"ticket is {status.value} / reassigned"}]


async def test_ac1_pending_wake_of_backlog_ticket_leaves_it_in_backlog(office: Office) -> None:
    ticket = await _ticket(office, TicketStatus.BACKLOG)
    await office.wakes.enqueue(ticket.assignee_actor_id, WakeSource.MANUAL, ticket_id=ticket.id, payload={"continuation": True})

    await office.scheduler.tick()

    assert (await office.tickets.get(ticket.id)).status == TicketStatus.BACKLOG


async def test_ac2_force_to_backlog_drops_pending_wakes(office: Office) -> None:
    ticket = await _ticket(office, TicketStatus.TODO)  # its assignment wake is pending

    await office.stages.force_status(ticket.id, TicketStatus.BACKLOG, "để sau", by="Owner")

    assert await _wakes_of(office, ticket) == [{"status": "dropped", "dropped": "ticket backlog"}]


async def test_ac2_transition_to_backlog_drops_pending_wakes(office: Office) -> None:
    ticket = await _ticket(office, TicketStatus.TODO)

    await office.tickets.transition(ticket.id, TicketStatus.BACKLOG, by="user")

    assert await _wakes_of(office, ticket) == [{"status": "dropped", "dropped": "ticket backlog"}]


async def test_ac2_force_from_backlog_to_todo_runs_the_ai(office: Office, runtime: FakeRuntime) -> None:
    runtime.hold = asyncio.Event()
    ticket = await _ticket(office, TicketStatus.TODO)
    await office.stages.force_status(ticket.id, TicketStatus.BACKLOG, "để sau", by="Owner")

    await office.stages.force_status(ticket.id, TicketStatus.TODO, "làm tiếp", by="Owner")
    started = await office.scheduler.tick()

    assert len(started) == 1
    assert {b["ticket_id"] for b in office.scheduler.busy() if b["kind"] == "ticket"} == {ticket.id}


async def test_ac2_transition_from_backlog_to_todo_runs_the_ai(office: Office, runtime: FakeRuntime) -> None:
    runtime.hold = asyncio.Event()
    ticket = await _ticket(office, TicketStatus.TODO)
    await office.tickets.transition(ticket.id, TicketStatus.BACKLOG, by="user")

    await office.tickets.transition(ticket.id, TicketStatus.TODO, by="user")
    started = await office.scheduler.tick()

    assert len(started) == 1
    assert {b["ticket_id"] for b in office.scheduler.busy() if b["kind"] == "ticket"} == {ticket.id}


async def test_ac2_force_from_blocked_to_todo_adds_no_wake(office: Office) -> None:
    ticket = await _ticket(office, TicketStatus.BLOCKED)

    await office.stages.force_status(ticket.id, TicketStatus.TODO, "gỡ kẹt", by="Owner")

    assert await _wakes_of(office, ticket) == []


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Ghi file và xử lý hook trong office", "ghi-file-va-xu-ly-hook-trong-office"),
        ("Checklist trước khi giao ticket", "checklist-truoc-khi-giao-ticket"),
        ("Rà soát giá trị nguồn trước khi đi nhận", "ra-soat-gia-tri-nguon-truoc-khi-di-nhan"),
        ("ĐỌC LẠI ĐỀ BÀI", "doc-lai-de-bai"),
    ],
)
def test_ac3_slug_of_vietnamese_title_drops_marks(title: str, expected: str) -> None:
    assert slug(title) == expected


def test_ac3_slug_longer_than_limit_is_cut_at_48() -> None:
    assert slug("Kiểm tra rò rỉ nguồn nạp prompt của Claude CLI trước khi khẳng định") == "kiem-tra-ro-ri-nguon-nap-prompt-cua-claude-cli-t"
