"""AO-92: tickets without a workflow that run or wait for a person are on /api/board; "Đang hẹn" and "Đang chạy n/m"."""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from fastapi.testclient import TestClient

from minions.app import Office
from minions.config import Settings
from minions.domain.ids import new_id
from minions.domain.run import Run, RunKind, RunStatus
from minions.domain.work import InteractionKind, TicketStatus
from minions.web.server import create_app

from .fakes import FakeRuntime
from .seed import install_positions, seed_db
from .test_web import HEADERS, TOKEN, login


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
def office_client(tmp_path, runtime: FakeRuntime):
    """An office with 4 run slots behind the team web app; turns of the fake runtime wait until `runtime.hold` is set."""
    office = Office(Settings(data_dir=tmp_path / "home", max_concurrent_runs=4), runtime=runtime)
    app = create_app(office, TOKEN)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        seed_db(office.settings.db_path)
        await office.open()
        await install_positions(office)
        yield
        if runtime.hold is not None:
            runtime.hold.set()
        await office.scheduler.shutdown()
        await office.db.close()

    app.router.lifespan_context = lifespan
    with TestClient(app, base_url="http://localhost:8765") as c:
        login(c)
        yield office, c


def _call(c: TestClient, fn, *args, **kwargs):
    return c.portal.call(lambda: fn(*args, **kwargs))


def _board(c: TestClient) -> dict:
    return c.get("/api/board", headers=HEADERS).json()


def _keys(rows: list[dict]) -> list[str]:
    return [r["ticket"] for r in rows]


async def _ticket(office: Office, title: str = "Kích job CI rồi chờ", **fields) -> str:
    """A ticket that never started a workflow (stage NULL)."""
    return (await office.tickets.create(title, description=title, **fields)).key


async def _running_run(office: Office, key: str, *, status: TicketStatus = TicketStatus.IN_PROGRESS) -> str:
    """A run of the AI going on the ticket right now, the ticket in `status`."""
    ticket = await office.tickets.get(key)
    ai = (await office.ensure_ai()).id
    run = await office.runs.start(Run(id=new_id("run"), actor_id=ai, kind=RunKind.TICKET, ticket_id=ticket.id))
    await office.db.execute("UPDATE tickets SET status = ? WHERE id = ?", (status.value, ticket.id))
    return run.id


async def _assigned(office: Office, title: str) -> str:
    """A ticket of the AI: creating it queues a wake that no tick has taken yet."""
    return await _ticket(office, title, assignee_actor_id=(await office.ensure_ai()).id)


async def _start_runs(office: Office, runtime: FakeRuntime, titles: list[str]) -> list[str]:
    """Tickets of the AI whose runs the scheduler started and holds."""
    runtime.hold = asyncio.Event()
    keys = [await _assigned(office, title) for title in titles]
    await office.scheduler.tick()
    return keys


def _row(board: dict, key: str) -> dict:
    return next(t for t in board["tickets"] if t["ticket"] == key)


# ---- AC-1 ----------------------------------------------------------------------------------------------------


def test_ac1_ticket_without_workflow_with_a_running_run_is_on_the_board_working(office_client) -> None:
    office, c = office_client
    key = _call(c, _ticket, office)
    _call(c, _running_run, office, key)

    board = _board(c)

    assert _row(board, key)["status"] == "working"


def test_ac1_ticket_without_workflow_leaves_the_board_when_its_run_ends(office_client) -> None:
    office, c = office_client
    key = _call(c, _ticket, office)
    run_id = _call(c, _running_run, office, key)
    _call(c, office.runs.finish, run_id, RunStatus.SUCCEEDED)
    _call(c, office.db.execute, "UPDATE tickets SET status = 'todo' WHERE key = ?", (key,))

    board = _board(c)

    assert key not in _keys(board["tickets"])


def test_ac1_done_ticket_without_workflow_with_a_left_over_running_run_is_off_the_board(office_client) -> None:
    office, c = office_client
    key = _call(c, _ticket, office)
    _call(c, _running_run, office, key, status=TicketStatus.DONE)

    board = _board(c)

    assert key not in _keys(board["tickets"])


# ---- AC-2 ----------------------------------------------------------------------------------------------------


def test_ac2_ticket_without_workflow_with_a_pending_wake_is_on_the_board_queued(office_client) -> None:
    office, c = office_client
    key = _call(c, _assigned, office, "Gọi lại API đối tác")

    board = _board(c)

    assert _row(board, key)["status"] == "queued"


def test_ac2_ticket_without_workflow_whose_wake_is_dropped_is_off_the_board(office_client) -> None:
    office, c = office_client
    key = _call(c, _assigned, office, "Gọi lại API đối tác")
    [wake] = _call(c, office.wakes.pending)
    _call(c, office.wakes.drop, wake.id, "đã xử lý")

    board = _board(c)

    assert key not in _keys(board["tickets"])


# ---- AC-3 ----------------------------------------------------------------------------------------------------


def test_ac3_idle_ticket_without_workflow_is_neither_on_the_board_nor_scheduled(office_client) -> None:
    office, c = office_client
    key = _call(c, _ticket, office)

    board = _board(c)

    assert (key in _keys(board["tickets"]), key in _keys(board["scheduled"])) == (False, False)


def test_ac3_ticket_without_workflow_in_review_without_a_card_needs_the_viewer(office_client) -> None:
    office, c = office_client
    key = _call(c, _ticket, office, status=TicketStatus.IN_REVIEW)

    board = _board(c)

    row = _row(board, key)
    assert (row["status"], row["needs_viewer"], board["needs_you"]) == ("needs_you", True, 1)


def test_ac3_ticket_without_workflow_with_a_question_stays_on_the_board(office_client) -> None:
    office, c = office_client
    key = _call(c, _ticket, office)
    ticket = _call(c, office.tickets.get, key)
    _call(c, office.interactions.create, InteractionKind.QUESTION, {"question": "Chờ tối đa bao lâu?", "asked_by": "Minions"}, ticket_id=ticket.id)

    board = _board(c)

    assert _row(board, key)["status"] == "needs_you"


# ---- AC-4 ----------------------------------------------------------------------------------------------------


def test_ac4_running_ticket_without_workflow_reads_khong_quy_trinh_dang_chay(office_client) -> None:
    office, c = office_client
    key = _call(c, _ticket, office)
    _call(c, _running_run, office, key)

    board = _board(c)

    row = _row(board, key)
    assert (row["stage_title"], row["status_label"]) == ("Không quy trình", "đang chạy")


def test_ac4_ticket_without_workflow_in_review_reads_cho_nguoi(office_client) -> None:
    office, c = office_client
    key = _call(c, _ticket, office, status=TicketStatus.IN_REVIEW)

    board = _board(c)

    row = _row(board, key)
    assert (row["stage_title"], row["status_label"]) == ("Không quy trình", "chờ người")


# ---- AC-5 ----------------------------------------------------------------------------------------------------


def test_ac5_idle_ticket_without_workflow_with_a_due_date_is_scheduled_not_on_the_board(office_client) -> None:
    office, c = office_client
    key = _call(c, _ticket, office, "Gửi báo cáo quý", due_at="2027-01-03")

    board = _board(c)

    assert (board["scheduled"], key in _keys(board["tickets"])) == ([{"ticket": key, "title": "Gửi báo cáo quý", "due_at": "2027-01-03"}], False)


def test_ac5_scheduled_ticket_with_a_running_run_moves_to_the_board(office_client) -> None:
    office, c = office_client
    key = _call(c, _ticket, office, "Gửi báo cáo quý", due_at="2027-01-03")
    _call(c, _running_run, office, key)

    board = _board(c)

    assert (key in _keys(board["scheduled"]), key in _keys(board["tickets"])) == (False, True)


def test_ac5_cancelled_ticket_with_a_due_date_is_not_scheduled(office_client) -> None:
    office, c = office_client
    _call(c, _ticket, office, "Gửi báo cáo quý", due_at="2027-01-03", status=TicketStatus.CANCELLED)

    board = _board(c)

    assert board["scheduled"] == []


# ---- AC-6 / AC-7 ---------------------------------------------------------------------------------------------


def test_ac6_three_ticket_runs_of_four_slots_read_3_of_4(office_client, runtime: FakeRuntime) -> None:
    office, c = office_client
    _call(c, _start_runs, office, runtime, ["Gọi API A", "Gọi API B", "Gọi API C"])

    board = _board(c)

    assert (board["slots"]["running"], board["slots"]["capacity"]) == (3, 4)


def test_ac6_no_run_reads_0_of_4(office_client) -> None:
    _, c = office_client

    board = _board(c)

    assert board["slots"] == {"running": 0, "capacity": 4, "runs": []}


def test_ac6_a_chat_run_is_not_counted(office_client, runtime: FakeRuntime) -> None:
    office, c = office_client
    _call(c, _start_runs, office, runtime, ["Gọi API A"])
    office.scheduler._busy[("chat-actor", "chat")] = "run-chat-1"

    board = _board(c)

    assert board["slots"]["running"] == 1


def test_ac7_slots_list_the_ticket_of_each_run_even_off_the_board(office_client) -> None:
    office, c = office_client
    key = _call(c, _ticket, office, "Đồng bộ kho")  # todo, no wake: not on VIỆC by itself
    ticket = _call(c, office.tickets.get, key)
    office.scheduler._busy[("ai", f"ticket:{ticket.id}")] = "run-sync-1"

    board = _board(c)

    assert (board["slots"]["runs"], key in _keys(board["tickets"])) == ([{"ticket": key, "title": "Đồng bộ kho", "run_id": "run-sync-1"}], False)


def test_ac7_only_a_chat_run_lists_no_runs(office_client) -> None:
    office, c = office_client
    office.scheduler._busy[("chat-actor", "chat")] = "run-chat-1"

    board = _board(c)

    assert board["slots"]["runs"] == []
