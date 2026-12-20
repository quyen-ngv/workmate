"""AO-47: every stretch a ticket waits is kept with its reason; fewer tickets are held for nothing."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from minions.app import Office
from minions.config import Settings
from minions.domain.ids import new_id, utcnow
from minions.domain.run import WakeSource
from minions.domain.work import InteractionKind, Priority, Project, ProjectAccess, Ticket, TicketStatus
from minions.engine import scheduler as scheduler_module
from minions.services.metrics import waits

from .fakes import FakeRuntime
from .seed import install_positions, seed_db

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
async def make_office(tmp_path: Path, runtime: FakeRuntime) -> AsyncIterator[Callable[..., Any]]:
    made: list[Office] = []

    async def make(max_runs: int = 5) -> Office:
        office = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05, max_concurrent_runs=max_runs), runtime=runtime)
        seed_db(office.settings.db_path)
        await office.open()
        await install_positions(office)
        made.append(office)
        return office

    yield make
    for office in made:
        await office.scheduler.shutdown()
        await office.db.close()


@pytest.fixture
async def office(make_office: Callable[..., Any]) -> Office:
    return await make_office()


async def _ai(office: Office) -> str:
    return (await office.ensure_ai()).id


async def _ticket(office: Office, title: str, *, stage: str | None = "build", plan: str = "", project_id: str | None = None) -> Ticket:
    """A ticket of the AI on the code workflow at `stage`, with a pending wake (its assignment)."""
    t = await office.tickets.create(title, description="x", project_id=project_id, assignee_actor_id=await _ai(office))
    if stage:
        await office.db.execute("UPDATE tickets SET stage = ?, stage_template = 'code' WHERE id = ?", (stage, t.id))
    if plan:
        await office.db.execute(
            "INSERT INTO documents(ticket_id, key, revision, body, updated_by, updated_at) VALUES (?, 'plan', 1, ?, 'x', ?)", (t.id, plan, utcnow())
        )
    return await office.tickets.get(t.id)


async def _entered(office: Office, ticket: Ticket, stage: str, at: str) -> None:
    await office.db.execute("INSERT INTO stage_runs(ticket_id, stage, attempt, started_at) VALUES (?, ?, 1, ?)", (ticket.id, stage, at))


async def _drop_wakes(office: Office, *tickets: Ticket) -> None:
    for ticket in tickets:
        await office.db.execute("DELETE FROM wake_requests WHERE ticket_id = ?", (ticket.id,))


async def _waits_of(office: Office, ticket: Ticket) -> list[dict[str, Any]]:
    return await office.db.fetchall("SELECT reason, cause_key, ended_at FROM ticket_waits WHERE ticket_id = ? ORDER BY id", (ticket.id,))


def _running(office: Office) -> set[int]:
    return {b["ticket_id"] for b in office.scheduler.busy() if b["kind"] == "ticket"}


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True, text=True)
    return done.stdout.strip()


def _worktree_editing(office: Office, ticket: Ticket, first: int, last: int) -> Path:
    """The ticket's worktree: src/x.py (100 lines) on main, lines first..last changed on its branch, not merged."""
    ws = office.settings.workspaces_dir / ticket.key
    (ws / "src").mkdir(parents=True)
    _git(ws, "init", "-q", "-b", "main")
    lines = [f"value_{n} = {n}\n" for n in range(1, 101)]
    (ws / "src" / "x.py").write_text("".join(lines), encoding="utf-8")
    _git(ws, "add", "-A")
    _git(ws, "commit", "-q", "-m", "base")
    _git(ws, "checkout", "-q", "-b", f"t/{ticket.key.lower()}")
    for n in range(first - 1, last):
        lines[n] = f"value_{n + 1} = {n + 1} * 2\n"
    (ws / "src" / "x.py").write_text("".join(lines), encoding="utf-8")
    _git(ws, "commit", "-q", "-am", "work")
    return ws


async def _code_project(office: Office, tmp_path: Path, *, one_at_a_time: bool | None = None) -> Project:
    project = await office.projects.create("Leave", path=str(tmp_path / "leave"), access=ProjectAccess.WORKTREE)
    if one_at_a_time is not None:
        project = await office.projects.set_one_at_a_time(project.id, one_at_a_time)
    return project


async def _shared_project(office: Office) -> str:
    """Only tickets of one project can clash on code (AO-97)."""
    return (await office.projects.create("Shop", path=None, access=ProjectAccess.READ_ONLY)).id


def _ago(**delta: float) -> str:
    return (datetime.now(UTC) - timedelta(**delta)).isoformat(timespec="seconds")


# ---- AC-1: overlap with a running ticket ---------------------------------------------------------------------------


async def test_ac1_build_on_the_same_lines_as_a_running_build_waits_for_overlap_with_its_key(office: Office, runtime: FakeRuntime) -> None:
    runtime.hold = asyncio.Event()
    shop = await _shared_project(office)
    a = await _ticket(office, "A", plan="sửa `src/app/x.py:10-40`", project_id=shop)
    b = await _ticket(office, "B", plan="sửa `src/app/x.py:20-30`", project_id=shop)

    await office.scheduler.tick()

    assert _running(office) == {a.id}
    assert await _waits_of(office, b) == [{"reason": "overlap", "cause_key": a.key, "ended_at": None}]


async def test_ac1_overlap_wait_ends_when_the_waiting_ticket_starts(office: Office, runtime: FakeRuntime) -> None:
    runtime.hold = asyncio.Event()
    shop = await _shared_project(office)
    a = await _ticket(office, "A", plan="sửa `src/app/x.py:10-40`", project_id=shop)
    b = await _ticket(office, "B", plan="sửa `src/app/x.py:20-30`", project_id=shop)
    await office.scheduler.tick()

    runtime.hold.set()
    await office.scheduler.wait_idle(timeout=20)

    rows = await _waits_of(office, b)
    assert [(r["reason"], r["cause_key"]) for r in rows] == [("overlap", a.key)]
    assert rows[0]["ended_at"] is not None


async def test_ac1_lines_just_beyond_the_margin_do_not_wait(office: Office, runtime: FakeRuntime) -> None:
    runtime.hold = asyncio.Event()
    shop = await _shared_project(office)
    a = await _ticket(office, "A", plan="sửa `src/app/x.py:10-40`", project_id=shop)
    b = await _ticket(office, "B", plan="sửa `src/app/x.py:66-80`", project_id=shop)  # 26 lines after A: MARGIN (25) + 1

    await office.scheduler.tick()

    assert _running(office) == {a.id, b.id}
    assert await _waits_of(office, b) == []


async def test_ac1_waiting_many_ticks_for_the_same_reason_keeps_one_row(office: Office, runtime: FakeRuntime) -> None:
    runtime.hold = asyncio.Event()
    shop = await _shared_project(office)
    await _ticket(office, "A", plan="sửa `src/app/x.py:10-40`", project_id=shop)
    b = await _ticket(office, "B", plan="sửa `src/app/x.py:20-30`", project_id=shop)

    for _ in range(3):
        await office.scheduler.tick()

    assert len(await _waits_of(office, b)) == 1


# ---- CD-3: the ticket that came to its code stage first goes on --------------------------------------------------


async def test_cd3_ticket_that_built_first_goes_on_while_a_later_build_on_the_same_lines_runs(office: Office, runtime: FakeRuntime) -> None:
    # AO-45 finished its build and only has to hand the stage in; AO-39 started its build later and runs for hours
    runtime.hold = asyncio.Event()
    shop = await _shared_project(office)
    first = await _ticket(office, "sửa main đỏ", plan="sửa `services/atlassian.py:100-140`", project_id=shop)
    later = await _ticket(office, "việc mới", plan="sửa `services/atlassian.py:110-130`", project_id=shop)
    await _entered(office, first, "build", _ago(hours=2))
    await _entered(office, later, "build", _ago(minutes=5))
    await _drop_wakes(office, first)
    await office.scheduler.tick()
    await office.wakes.enqueue(await _ai(office), WakeSource.MANUAL, ticket_id=first.id)

    await office.scheduler.tick()

    assert _running(office) == {first.id, later.id}
    assert await _waits_of(office, first) == []


async def test_cd3_ticket_that_came_later_still_waits_for_the_running_one(office: Office, runtime: FakeRuntime) -> None:
    runtime.hold = asyncio.Event()
    shop = await _shared_project(office)
    first = await _ticket(office, "đang build", plan="sửa `services/atlassian.py:100-140`", project_id=shop)
    later = await _ticket(office, "mới tới build", plan="sửa `services/atlassian.py:110-130`", project_id=shop)
    await _entered(office, first, "build", _ago(hours=2))
    await _entered(office, later, "build", _ago(minutes=5))

    await office.scheduler.tick()

    assert _running(office) == {first.id}
    assert await _waits_of(office, later) == [{"reason": "overlap", "cause_key": first.key, "ended_at": None}]


# ---- AC-7: overlap with an open ticket whose changes are not merged -------------------------------------------------


@needs_git
async def test_ac7_build_waits_for_a_ticket_at_pr_with_unmerged_changes_on_the_same_lines(office: Office, tmp_path: Path) -> None:
    project = await _code_project(office, tmp_path)
    a = await _ticket(office, "A", stage="pr", project_id=project.id)
    b = await _ticket(office, "B", plan="sửa `src/x.py:20-30`", project_id=project.id)
    _worktree_editing(office, a, 10, 40)
    await _entered(office, a, "build", _ago(hours=3))
    await _entered(office, b, "build", _ago(minutes=1))
    await _drop_wakes(office, a)

    await office.scheduler.tick()

    assert _running(office) == set()
    assert await _waits_of(office, b) == [{"reason": "overlap", "cause_key": a.key, "ended_at": None}]


@needs_git
async def test_ac7_build_runs_once_the_other_ticket_is_merged(office: Office, runtime: FakeRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scheduler_module, "FOOTPRINT_TTL_S", 0.0)  # read the worktree again on the next tick
    runtime.hold = asyncio.Event()
    project = await _code_project(office, tmp_path)
    a = await _ticket(office, "A", stage="pr", project_id=project.id)
    b = await _ticket(office, "B", plan="sửa `src/x.py:20-30`", project_id=project.id)
    ws = _worktree_editing(office, a, 10, 40)
    await _entered(office, a, "build", _ago(hours=3))
    await _entered(office, b, "build", _ago(minutes=1))
    await _drop_wakes(office, a)
    await office.scheduler.tick()
    _git(ws, "branch", "-f", "main", "HEAD")  # merged: the worktree no longer differs from main

    await office.scheduler.tick()

    assert _running(office) == {b.id}
    rows = await _waits_of(office, b)
    assert [r["reason"] for r in rows] == ["overlap"] and rows[0]["ended_at"] is not None


@needs_git
async def test_ac7_of_two_unmerged_tickets_on_the_same_lines_the_first_to_build_runs(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    runtime.hold = asyncio.Event()
    project = await _code_project(office, tmp_path)
    a = await _ticket(office, "A", project_id=project.id)
    b = await _ticket(office, "B", project_id=project.id)
    _worktree_editing(office, a, 10, 40)
    _worktree_editing(office, b, 20, 30)
    await _entered(office, a, "build", _ago(hours=3))
    await _entered(office, b, "build", _ago(hours=1))
    await _drop_wakes(office, b)

    await office.scheduler.tick()

    assert _running(office) == {a.id}
    assert await _waits_of(office, a) == []


# ---- AC-2: the project's queue ------------------------------------------------------------------------------------


@needs_git
async def test_ac2_ticket_in_the_project_queue_waits_for_queue_until_the_one_in_front_closes(office: Office, tmp_path: Path) -> None:
    project = await _code_project(office, tmp_path, one_at_a_time=True)
    a = await office.stages.start((await office.tickets.create("A", description="x", project_id=project.id)).id, template="code", by="user")
    b = await office.stages.start((await office.tickets.create("B", description="x", project_id=project.id)).id, template="code", by="user")
    await _drop_wakes(office, a)
    await office.scheduler.tick()
    run_id = new_id("run")
    await office.tickets.checkout(a.id, await _ai(office), run_id)

    await office.tickets.transition(a.id, TicketStatus.DONE, by="Minions", run_id=run_id)

    rows = await _waits_of(office, b)
    assert [(r["reason"], r["cause_key"]) for r in rows] == [("queue", a.key)]
    assert rows[0]["ended_at"] is not None


@needs_git
async def test_ac2_ticket_behind_a_cancelled_one_waits_for_the_ticket_in_front_of_it(office: Office, tmp_path: Path) -> None:
    project = await _code_project(office, tmp_path, one_at_a_time=True)
    started = []
    for title in ("A", "B", "C"):
        ticket = await office.tickets.create(title, description="x", project_id=project.id)
        started.append(await office.stages.start(ticket.id, template="code", by="user"))
    a, b, c = started
    await _drop_wakes(office, a)
    await office.scheduler.tick()

    await office.tickets.transition(b.id, TicketStatus.CANCELLED, by="user")
    await office.scheduler.tick()

    rows = await _waits_of(office, c)
    assert [(r["reason"], r["cause_key"], r["ended_at"] is None) for r in rows] == [("queue", b.key, False), ("queue", a.key, True)]


# ---- AC-3 and AC-4: the numbers -------------------------------------------------------------------------------------


async def _card(office: Office, ticket: Ticket, created_at: str, resolved_at: str | None, status: str = "answered") -> None:
    await office.db.execute(
        "INSERT INTO interactions(id, kind, ticket_id, payload_json, status, created_at, resolved_at) VALUES (?, 'approve_stage', ?, '{}', ?, ?, ?)",
        (new_id("ix"), ticket.id, status, created_at, resolved_at),
    )


async def _wait_row(office: Office, ticket: Ticket, reason: str, started_at: str, ended_at: str | None) -> None:
    await office.db.execute(
        "INSERT INTO ticket_waits(ticket_id, reason, started_at, ended_at) VALUES (?, ?, ?, ?)", (ticket.id, reason, started_at, ended_at)
    )


def _seconds_of(numbers: dict[str, Any], reason: str) -> float:
    return next(r["seconds"] for r in numbers["reasons"] if r["reason"] == reason)


async def test_ac3_gate_card_answered_two_hours_later_counts_two_hours_waiting_for_a_person(office: Office) -> None:
    ticket = await _ticket(office, "A")
    await _card(office, ticket, _ago(hours=3), _ago(hours=1))

    numbers = await waits(office.db, days=7)

    assert _seconds_of(numbers, "human") == 7200
    assert numbers["tickets"] == [{"key": ticket.key, "seconds": 7200, "reasons": {"human": 7200}}]


async def test_ac3_open_gate_card_counts_up_to_now(office: Office) -> None:
    ticket = await _ticket(office, "A")
    await _card(office, ticket, _ago(minutes=30), None, status="pending")

    numbers = await waits(office.db, days=7)

    assert _seconds_of(numbers, "human") == pytest.approx(1800, abs=5)


async def test_ac3_card_cancelled_when_the_ticket_closed_counts_up_to_its_cancel(office: Office) -> None:
    ticket = await _ticket(office, "A")
    await _card(office, ticket, _ago(hours=5), _ago(hours=4), status="cancelled")

    numbers = await waits(office.db, days=7)

    assert _seconds_of(numbers, "human") == 3600


async def test_ac4_numbers_add_up_each_reason_and_each_ticket(office: Office) -> None:
    ticket = await _ticket(office, "A")
    await _wait_row(office, ticket, "capacity", _ago(hours=5), _ago(hours=3))
    await _wait_row(office, ticket, "overlap", _ago(hours=2), _ago(hours=1))

    numbers = await waits(office.db, days=7)

    assert {r["reason"]: (r["seconds"], r["count"]) for r in numbers["reasons"] if r["count"]} == {"capacity": (7200, 1), "overlap": (3600, 1)}
    assert numbers["tickets"] == [{"key": ticket.key, "seconds": 10800, "reasons": {"capacity": 7200, "overlap": 3600}}]


async def test_ac4_only_the_part_of_a_wait_inside_the_window_counts(office: Office) -> None:
    ticket = await _ticket(office, "A")
    await _wait_row(office, ticket, "queue", _ago(days=8), _ago(days=6))

    numbers = await waits(office.db, days=7)

    assert _seconds_of(numbers, "queue") == pytest.approx(86400, abs=5)


async def test_ac4_wait_that_ended_before_the_window_is_not_counted_and_every_reason_shows(office: Office) -> None:
    ticket = await _ticket(office, "A")
    await _wait_row(office, ticket, "budget", _ago(days=9), _ago(days=7, minutes=1))

    numbers = await waits(office.db, days=7)

    assert [(r["reason"], r["seconds"], r["count"]) for r in numbers["reasons"]] == [
        ("queue", 0, 0), ("overlap", 0, 0), ("blocker", 0, 0), ("capacity", 0, 0), ("quota", 0, 0),
        ("budget", 0, 0), ("paused", 0, 0), ("restart", 0, 0), ("human", 0, 0),
    ]  # fmt: skip


# ---- AC-5: a blocked ticket runs as soon as its blocker closes -----------------------------------------------------


async def test_ac5_blocked_ticket_runs_on_the_next_tick_after_its_blocker_closes(office: Office, runtime: FakeRuntime) -> None:
    runtime.hold = asyncio.Event()
    ai = await _ai(office)
    a = await office.tickets.create("A", description="x")
    b = await office.tickets.create("B", description="x", assignee_actor_id=ai, status=TicketStatus.BLOCKED, blocked_by=[a.id])

    await office.tickets.transition(a.id, TicketStatus.CANCELLED, by="user")
    started = await office.scheduler.tick()

    assert len(started) == 1 and _running(office) == {b.id}
    rows = await _waits_of(office, b)
    assert [(r["reason"], r["cause_key"]) for r in rows] == [("blocker", a.key)] and rows[0]["ended_at"] is not None


async def test_ac5_ticket_still_blocked_by_another_does_not_run(office: Office) -> None:
    ai = await _ai(office)
    a = await office.tickets.create("A", description="x")
    c = await office.tickets.create("C", description="x")
    b = await office.tickets.create("B", description="x", assignee_actor_id=ai, status=TicketStatus.BLOCKED, blocked_by=[a.id, c.id])

    await office.tickets.transition(a.id, TicketStatus.CANCELLED, by="user")
    started = await office.scheduler.tick()

    assert started == []
    assert await _waits_of(office, b) == [{"reason": "blocker", "cause_key": a.key, "ended_at": None}]


# ---- AC-6: "Chạy từng ticket một" is off unless chosen --------------------------------------------------------------


@pytest.mark.parametrize(("chosen", "expected"), [(None, False), (True, True), (False, False)])
def test_ac6_a_code_project_runs_one_ticket_at_a_time_only_when_chosen(chosen: bool | None, expected: bool) -> None:
    project = Project(id="p", name="Leave", kind="code", access=ProjectAccess.WORKTREE, one_at_a_time=chosen)

    assert project.runs_one_at_a_time is expected


@needs_git
async def test_ac6_second_ticket_of_a_project_that_never_chose_starts_without_waiting(office: Office, tmp_path: Path) -> None:
    project = await _code_project(office, tmp_path)
    await office.stages.start((await office.tickets.create("A", description="x", project_id=project.id)).id, template="code", by="user")

    b = await office.stages.start((await office.tickets.create("B", description="x", project_id=project.id)).id, template="code", by="user")

    assert b.status == TicketStatus.TODO and b.stage == "understand"
    assert await office.tickets.queue_blockers(b.id) == []


@needs_git
async def test_ac6_start_releases_a_ticket_queued_under_the_old_default(tmp_path: Path, runtime: FakeRuntime) -> None:
    settings = Settings(data_dir=tmp_path / "home", approval_wait_s=0.05)
    before = Office(settings, runtime=runtime)
    seed_db(before.settings.db_path)
    await before.open()
    project = await _code_project(before, tmp_path)
    a = await before.stages.start((await before.tickets.create("A", description="x", project_id=project.id)).id, template="code", by="user")
    b = await before.stages.start((await before.tickets.create("B", description="x", project_id=project.id)).id, template="code", by="user")
    await before.db.execute("INSERT INTO ticket_blockers(ticket_id, blocker_id, kind) VALUES (?, ?, 'queue')", (b.id, a.id))
    await before.db.execute("UPDATE tickets SET status = 'blocked' WHERE id = ?", (b.id,))  # how the old default (on) left it
    await before.close()

    restarted = Office(settings, runtime=runtime)
    await restarted.start(schedule=False)
    try:
        released = await restarted.tickets.get(b.id)
        queue = await restarted.tickets.queue_blockers(b.id)
    finally:
        await restarted.close()

    assert released.status == TicketStatus.TODO and queue == []


async def test_start_ends_the_waits_of_the_scheduler_and_keeps_the_blocker_waits(tmp_path: Path, runtime: FakeRuntime) -> None:
    settings = Settings(data_dir=tmp_path / "home", approval_wait_s=0.05)
    before = Office(settings, runtime=runtime)
    seed_db(before.settings.db_path)
    await before.open()
    held = await before.tickets.create("A", description="x")
    blocked = await before.tickets.create("B", description="x", status=TicketStatus.BLOCKED, blocked_by=[held.id])
    await _wait_row(before, held, "capacity", _ago(hours=1), None)
    await before.close()

    restarted = Office(settings, runtime=runtime)
    await restarted.start(schedule=False)
    try:
        rows = await restarted.db.fetchall("SELECT ticket_id, reason, ended_at IS NULL AS open FROM ticket_waits ORDER BY id")
    finally:
        await restarted.close()

    assert rows == [{"ticket_id": blocked.id, "reason": "blocker", "open": 1}, {"ticket_id": held.id, "reason": "capacity", "open": 0}]


async def test_cd2_ticket_waits_migration_runs_on_a_database_with_every_migration_of_main(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "home")
    first = Office(settings, runtime=FakeRuntime(scripts=[]))
    seed_db(first.settings.db_path)
    await first.open()
    await first.db.execute("DROP TABLE ticket_waits")
    await first.db.execute("DELETE FROM schema_migrations WHERE version = '0036_ticket_waits'")  # main without this ticket
    await first.close()

    again = Office(settings, runtime=FakeRuntime(scripts=[]))
    await again.open()
    try:
        columns = [r["name"] for r in await again.db.fetchall("PRAGMA table_info(ticket_waits)")]
        applied = await again.db.fetchone("SELECT COUNT(*) AS n FROM schema_migrations WHERE version = '0036_ticket_waits'")
    finally:
        await again.close()

    assert columns == ["id", "ticket_id", "reason", "cause_key", "started_at", "ended_at"]
    assert applied == {"n": 1}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_ac4_ac9_page_functions_pass_their_node_tests() -> None:
    script = Path(__file__).parent / "js" / "waits.test.mjs"

    done = subprocess.run(["node", "--test", str(script)], capture_output=True, text=True, encoding="utf-8")

    assert done.returncode == 0, done.stdout + done.stderr


# ---- AC-8: priority -------------------------------------------------------------------------------------------------


async def test_ac8_pending_wakes_come_by_priority_then_by_arrival(office: Office) -> None:
    medium = await _ticket(office, "thường", stage=None)
    high = await _ticket(office, "cao", stage=None)
    later_high = await _ticket(office, "cao 2", stage=None)
    await office.tickets.set_priority(high.id, Priority.HIGH)
    await office.tickets.set_priority(later_high.id, Priority.HIGH)

    pending = await office.wakes.pending(due_only=True)

    assert [w.ticket_id for w in pending] == [high.id, later_high.id, medium.id]


async def test_ac8_one_slot_left_goes_to_the_high_ticket_and_the_medium_one_waits_for_capacity(make_office: Callable[..., Any], runtime: FakeRuntime) -> None:
    office = await make_office(max_runs=1)
    runtime.hold = asyncio.Event()
    medium = await _ticket(office, "thường", stage=None)
    high = await _ticket(office, "cao", stage=None)
    await office.tickets.set_priority(high.id, Priority.HIGH)

    await office.scheduler.tick()

    assert _running(office) == {high.id}
    assert await _waits_of(office, medium) == [{"reason": "capacity", "cause_key": None, "ended_at": None}]


async def test_ac8_running_ticket_with_another_wake_does_not_wait_for_capacity(make_office: Callable[..., Any], runtime: FakeRuntime) -> None:
    # review F1: a comment on a ticket that is running adds a wake; the run is not a wait
    office = await make_office(max_runs=1)
    runtime.hold = asyncio.Event()
    running = await _ticket(office, "đang chạy", stage=None)
    await office.scheduler.tick()
    await office.wakes.enqueue(await _ai(office), WakeSource.COMMENT, ticket_id=running.id, payload={"comment_id": 1})

    await office.scheduler.tick()

    assert await _waits_of(office, running) == []


async def test_r1_wait_ends_when_the_ticket_only_waits_for_its_gate_card(office: Office) -> None:
    # review F2: the time a gate card is open is counted as `human` from the card, never twice
    ticket = await _ticket(office, "chờ duyệt", stage="plan")
    await _drop_wakes(office, ticket)
    await _entered(office, ticket, "plan", _ago(hours=1))
    await office.db.execute("UPDATE stage_runs SET outcome = 'completed', finished_at = ? WHERE ticket_id = ?", (_ago(minutes=30), ticket.id))
    await office.interactions.create(InteractionKind.APPROVE_STAGE, {"stage": "plan"}, ticket_id=ticket.id)
    await office.wakes.enqueue(await _ai(office), WakeSource.COMMENT, ticket_id=ticket.id, payload={"comment_id": 1})
    await office.waits.track(ticket.id, "capacity")

    await office.scheduler.tick()

    rows = await _waits_of(office, ticket)
    assert [r["reason"] for r in rows] == ["capacity"] and rows[0]["ended_at"] is not None


async def test_r1_wait_ends_when_the_wake_of_a_reassigned_ticket_is_dropped(office: Office) -> None:
    # review F2: a dropped wake leaves no wait open for ever
    ticket = await _ticket(office, "giao lại", stage=None)
    await office.waits.track(ticket.id, "capacity")
    await office.db.execute("UPDATE tickets SET assignee_actor_id = NULL WHERE id = ?", (ticket.id,))

    await office.scheduler.tick()

    rows = await _waits_of(office, ticket)
    assert [r["reason"] for r in rows] == ["capacity"] and rows[0]["ended_at"] is not None


async def test_ac8_critical_ticket_never_cuts_a_run_in_progress(make_office: Callable[..., Any], runtime: FakeRuntime) -> None:
    office = await make_office(max_runs=1)
    runtime.hold = asyncio.Event()
    running = await _ticket(office, "đang chạy", stage=None)
    await office.scheduler.tick()
    critical = await _ticket(office, "khẩn", stage=None)
    await office.tickets.set_priority(critical.id, Priority.CRITICAL)

    await office.scheduler.tick()

    assert _running(office) == {running.id}
    assert await _waits_of(office, critical) == [{"reason": "capacity", "cause_key": None, "ended_at": None}]


# ---- AO-79: a ticket held by the AI quota waits for "quota" and says so --------------------------------------------


def _quota_warning(utilization: float, resets_at: int) -> dict[str, Any]:
    return {"status": "allowed_warning", "kind": "five_hour", "utilization": utilization, "resets_at": resets_at}


async def test_ao79_ac1_warning_at_94_percent_with_one_run_of_four_waits_for_quota(make_office: Callable[..., Any], runtime: FakeRuntime) -> None:
    office = await make_office(max_runs=4)
    runtime.hold = asyncio.Event()
    office.scheduler.observe_rate_limit(_quota_warning(0.94, int(time.time() + 3300)))
    running = await _ticket(office, "Hoàn tiền đơn hủy", stage=None)
    held = await _ticket(office, "Xuất hoá đơn VAT", stage=None)

    await office.scheduler.tick()

    assert _running(office) == {running.id}
    assert await _waits_of(office, held) == [{"reason": "quota", "cause_key": None, "ended_at": None}]


async def test_ao79_ac1_every_slot_taken_without_warning_still_waits_for_capacity(make_office: Callable[..., Any], runtime: FakeRuntime) -> None:
    office = await make_office(max_runs=2)
    runtime.hold = asyncio.Event()
    await _ticket(office, "Hoàn tiền đơn hủy", stage=None)
    await _ticket(office, "Đối soát ngân hàng", stage=None)
    held = await _ticket(office, "Xuất hoá đơn VAT", stage=None)

    await office.scheduler.tick()

    assert await _waits_of(office, held) == [{"reason": "capacity", "cause_key": None, "ended_at": None}]


async def test_ao79_ac1_quota_used_to_95_percent_waits_for_quota(office: Office) -> None:
    office.scheduler.observe_rate_limit(_quota_warning(0.95, int(time.time() + 3300)))
    held = await _ticket(office, "Xuất hoá đơn VAT", stage=None)

    await office.scheduler.tick()

    assert await _waits_of(office, held) == [{"reason": "quota", "cause_key": None, "ended_at": None}]


async def test_ao79_ac2_ticket_waiting_for_quota_says_when_it_runs_again(make_office: Callable[..., Any], runtime: FakeRuntime) -> None:
    office = await make_office(max_runs=4)
    runtime.hold = asyncio.Event()
    resets_at = int(time.time() + 3300)
    office.scheduler.observe_rate_limit(_quota_warning(0.94, resets_at))
    await _ticket(office, "Hoàn tiền đơn hủy", stage=None)
    held = await _ticket(office, "Xuất hoá đơn VAT")
    await office.scheduler.tick()

    status = await office.stages.status(held)

    expected = f"chờ hạn mức AI · chạy lại ~{datetime.fromtimestamp(resets_at).astimezone():%H:%M}"
    assert (status["status"], status["status_label"]) == ("waiting_quota", expected)


async def test_ao79_ac2_ticket_waiting_for_a_free_slot_still_reads_queued(make_office: Callable[..., Any], runtime: FakeRuntime) -> None:
    office = await make_office(max_runs=1)
    runtime.hold = asyncio.Event()
    await _ticket(office, "Hoàn tiền đơn hủy", stage=None)
    held = await _ticket(office, "Xuất hoá đơn VAT")
    await office.scheduler.tick()

    status = await office.stages.status(held)

    assert (status["status"], status["status_label"]) == ("queued", "đang xếp hàng")


async def test_ao79_ac3_warning_gives_the_hold_with_its_reset_and_usage(office: Office) -> None:
    resets_at = int(time.time() + 3300)
    office.scheduler.observe_rate_limit(_quota_warning(0.94, resets_at))

    hold = office.scheduler.quota_hold()

    assert hold == {"until": float(resets_at), "utilization": 0.94, "kind": "five_hour"}


async def test_ao79_ac3_report_without_warning_ends_the_hold(office: Office) -> None:
    office.scheduler.observe_rate_limit(_quota_warning(0.94, int(time.time() + 3300)))
    office.scheduler.observe_rate_limit({"status": "allowed", "kind": "five_hour", "utilization": 0.4, "resets_at": int(time.time() + 3300)})

    hold = office.scheduler.quota_hold()

    assert hold is None


# ---- AO-82: a warning lowers the cap by its kind and usage ---------------------------------------------------------

THIRTY_SEVEN_HOURS = 37 * 3600


def _weekly_warning(utilization: float, resets_in_s: int = THIRTY_SEVEN_HOURS) -> dict[str, Any]:
    return {"status": "allowed_warning", "kind": "seven_day", "utilization": utilization, "resets_at": int(time.time() + resets_in_s)}


async def test_ao82_ac1_weekly_warning_at_76_percent_keeps_every_slot(make_office: Callable[..., Any]) -> None:
    office = await make_office(max_runs=4)

    office.scheduler.observe_rate_limit(_weekly_warning(0.76))

    assert office.scheduler.capacity == 4


async def test_ao82_ac1_weekly_warning_at_76_percent_shows_no_band(make_office: Callable[..., Any]) -> None:
    office = await make_office(max_runs=4)

    office.scheduler.observe_rate_limit(_weekly_warning(0.76))

    assert office.scheduler.quota_hold() is None


async def test_ao82_ac1_weekly_warning_at_76_percent_starts_every_waiting_ticket(make_office: Callable[..., Any], runtime: FakeRuntime) -> None:
    office = await make_office(max_runs=4)
    runtime.hold = asyncio.Event()
    office.scheduler.observe_rate_limit(_weekly_warning(0.76))
    refund = await _ticket(office, "Hoàn tiền đơn hủy", stage=None)
    invoice = await _ticket(office, "Xuất hoá đơn VAT", stage=None)

    await office.scheduler.tick()

    assert _running(office) == {refund.id, invoice.id}


@pytest.mark.parametrize(("utilization", "runs"), [(0.849, 4), (0.85, 2), (0.899, 2), (0.90, 1), (0.94, 1)])
async def test_ao82_ac1_weekly_warning_lowers_the_cap_near_the_limit(make_office: Callable[..., Any], utilization: float, runs: int) -> None:
    office = await make_office(max_runs=4)

    office.scheduler.observe_rate_limit(_weekly_warning(utilization))

    assert office.scheduler.capacity == runs


async def test_ao82_ac1_weekly_warning_near_the_limit_names_the_seven_day_limit(make_office: Callable[..., Any]) -> None:
    office = await make_office(max_runs=4)
    warning = _weekly_warning(0.88)
    office.scheduler.observe_rate_limit(warning)

    hold = office.scheduler.quota_hold()

    assert hold == {"until": float(warning["resets_at"]), "utilization": 0.88, "kind": "seven_day"}


async def test_ao82_ac1_weekly_warning_past_its_reset_no_longer_lowers_the_cap(make_office: Callable[..., Any]) -> None:
    office = await make_office(max_runs=4)

    office.scheduler.observe_rate_limit(_weekly_warning(0.92, resets_in_s=-60))

    assert office.scheduler.capacity == 4


async def test_ao82_ac2_five_hour_warning_at_93_percent_drops_the_cap_to_one(make_office: Callable[..., Any]) -> None:
    office = await make_office(max_runs=4)

    office.scheduler.observe_rate_limit(_quota_warning(0.93, int(time.time() + 3300)))

    assert office.scheduler.capacity == 1


async def test_ao82_ac2_rejected_pauses_every_run(make_office: Callable[..., Any]) -> None:
    office = await make_office(max_runs=4)

    office.scheduler.observe_rate_limit({"status": "rejected", "kind": "seven_day", "utilization": 1.0, "resets_at": int(time.time() + 3300)})

    assert office.scheduler.capacity == 0


async def test_ao82_ac2_five_hour_warning_holds_over_a_mild_weekly_one(make_office: Callable[..., Any]) -> None:
    office = await make_office(max_runs=4)
    office.scheduler.observe_rate_limit(_weekly_warning(0.76))
    office.scheduler.observe_rate_limit(_quota_warning(0.93, int(time.time() + 3300)))

    hold = office.scheduler.quota_hold()

    assert (office.scheduler.capacity, hold["kind"]) == (1, "five_hour")


async def test_ao82_ac2_five_hour_report_without_warning_keeps_the_weekly_warning(make_office: Callable[..., Any]) -> None:
    office = await make_office(max_runs=4)
    office.scheduler.observe_rate_limit(_weekly_warning(0.88))
    office.scheduler.observe_rate_limit(_quota_warning(0.93, int(time.time() + 3300)))

    office.scheduler.observe_rate_limit({"status": "allowed", "kind": "five_hour", "utilization": 0.4, "resets_at": int(time.time() + 3300)})

    assert office.scheduler.capacity == 2


def _restarted(office: Office) -> scheduler_module.Scheduler:
    return scheduler_module.Scheduler(office, office.settings.max_concurrent_runs)


@pytest.mark.parametrize(("utilization", "runs"), [(0.87, 2), (0.92, 1)])
async def test_ao100_ac1_weekly_warning_lowers_the_cap_after_a_restart(make_office: Callable[..., Any], utilization: float, runs: int) -> None:
    office = await make_office(max_runs=4)
    office.scheduler.observe_rate_limit(_weekly_warning(utilization))

    scheduler = _restarted(office)

    assert scheduler.capacity == runs


async def test_ao100_ac1_quota_file_saved_before_the_fix_keeps_the_weekly_cap(make_office: Callable[..., Any]) -> None:
    office = await make_office(max_runs=4)
    old_report = {**_weekly_warning(0.87), "seen_at": time.time(), "tickets_held_until": 0.0}
    (office.settings.data_dir / "quota.json").write_text(json.dumps(old_report), encoding="utf-8")

    scheduler = _restarted(office)

    assert scheduler.capacity == 2


async def test_ao100_ac2_weekly_warning_past_its_reset_keeps_every_slot_after_a_restart(make_office: Callable[..., Any]) -> None:
    office = await make_office(max_runs=4)
    office.scheduler.observe_rate_limit(_weekly_warning(0.92, resets_in_s=-60))

    scheduler = _restarted(office)

    assert scheduler.capacity == 4


async def test_ao100_ac3_five_hour_report_after_the_weekly_warning_keeps_its_cap_after_a_restart(make_office: Callable[..., Any]) -> None:
    office = await make_office(max_runs=4)
    office.scheduler.observe_rate_limit(_weekly_warning(0.87))
    office.scheduler.observe_rate_limit({"status": "allowed", "kind": "five_hour", "utilization": 0.4, "resets_at": int(time.time() + 3300)})

    scheduler = _restarted(office)

    assert scheduler.capacity == 2


async def test_ao100_ac3_last_report_after_a_restart_has_no_map_of_warnings(make_office: Callable[..., Any]) -> None:
    office = await make_office(max_runs=4)
    office.scheduler.observe_rate_limit(_weekly_warning(0.87))

    scheduler = _restarted(office)

    assert "warnings" not in scheduler.last_rate_limit
