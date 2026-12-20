"""AO-41: restart the office when it is idle, at a person's request (services/restart.py, web/restart_api.py, the CLI
`mimions restart`, the page's restartView)."""

from __future__ import annotations

import argparse
import asyncio
import shutil
import socket
import subprocess
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest
import uvicorn
import yaml

from mimions.__main__ import cmd_restart
from mimions.app import Office
from mimions.config import Settings
from mimions.services.restart import CUT_NOTE, RestartService
from mimions.services.selfimprove import RESTART_EXIT, SUPERVISED_ENV
from mimions.web.server import COOKIE, create_app

from .fakes import FakeRuntime
from .seed import install_positions, seed_db

TOKEN = "t" * 40
HEADERS = {"X-Requested-With": "mimions"}
START = 1_800_000_000.0  # the fake clock's first reading (seconds)


class FakeClock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[], hold=asyncio.Event())


@pytest.fixture
async def office(tmp_path, runtime) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05, max_concurrent_runs=3, ai_review=False), runtime=runtime)
    seed_db(o.settings.db_path)
    await o.open()
    await install_positions(o)
    yield o
    runtime.hold.set()
    await o.close()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def restart(office: Office, clock: FakeClock) -> RestartService:
    office.restart = RestartService(office, clock=clock)
    return office.restart


@pytest.fixture
def supervised(monkeypatch) -> None:
    monkeypatch.setenv(SUPERVISED_ENV, "1")


@pytest.fixture
def unsupervised(monkeypatch) -> None:
    monkeypatch.delenv(SUPERVISED_ENV, raising=False)


@pytest.fixture
async def web(office: Office, restart: RestartService) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app(office, TOKEN))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost", cookies={COOKIE: TOKEN}, headers=HEADERS) as client:
        yield client


async def until(condition: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise TimeoutError("condition not reached")
        await asyncio.sleep(0.01)


async def writer(office: Office, name: str = "Lan"):
    position = await office.org.find_position("writer")
    return await office.org.hire(position.id, name)


async def running_tickets(office: Office, runtime: FakeRuntime, count: int) -> list[int]:
    """`count` ticket runs started and blocked inside the runtime (runtime.hold) until the test releases them."""
    actor = await writer(office)
    tickets = [await office.tickets.create(f"Viết tài liệu phần {n}", assignee_actor_id=actor.id) for n in range(count)]
    await office.scheduler.tick()
    await until(lambda: runtime.active == count)
    return [t.id for t in tickets]


async def queued_ticket(office: Office) -> int:
    actor = await writer(office, "Minh")
    return (await office.tickets.create("Sửa lỗi đăng nhập", assignee_actor_id=actor.id)).id


async def chat_message(office: Office) -> str:
    actor = await writer(office, "Hùng")
    conv = await office.chat.dm(actor.id)
    await office.chat.post_user(conv.id, "Hôm nay còn việc gì?")
    return conv.id


async def finish_all(office: Office, runtime: FakeRuntime) -> None:
    runtime.hold.set()
    await until(lambda: not office.scheduler.busy())


def started_kinds(office: Office) -> list[str]:
    return sorted(item["kind"] for item in office.scheduler.busy())


async def comment_bodies(office: Office, ticket_id: int) -> list[str]:
    return [c.body for c in await office.tickets.comments(ticket_id)]


# ---- AC-1: waiting for the runs in progress --------------------------------------------------------------------


async def test_ac1_graceful_request_reports_two_runs_waiting(office, runtime, web, supervised) -> None:
    await running_tickets(office, runtime, 2)
    response = await web.post("/api/restart", json={"mode": "graceful"})
    assert (response.status_code, response.json()["waiting"], response.json()["pending"]) == (200, 2, True)


async def test_ac1_no_new_ticket_run_starts_while_waiting(office, runtime, web, supervised) -> None:
    await running_tickets(office, runtime, 2)
    await web.post("/api/restart", json={"mode": "graceful"})
    await queued_ticket(office)
    assert await office.scheduler.tick() == []


async def test_ac1_a_second_request_while_waiting_is_refused(office, runtime, web, supervised, clock) -> None:
    await running_tickets(office, runtime, 1)
    first = (await web.post("/api/restart", json={"mode": "graceful"})).json()
    clock.now += 30
    second = await web.post("/api/restart", json={"mode": "graceful"})
    assert (second.status_code, (await web.get("/api/restart")).json()["since"]) == (409, first["since"])


# ---- AC-2: chat is still answered ------------------------------------------------------------------------------


async def test_ac2_a_chat_message_starts_a_chat_run_while_waiting(office, runtime, restart, supervised) -> None:
    await restart.request(graceful=True)
    await chat_message(office)
    await office.scheduler.tick()
    assert started_kinds(office) == ["chat"]


async def test_ac2_only_the_chat_wake_is_claimed_while_waiting(office, runtime, restart, supervised) -> None:
    await restart.request(graceful=True)
    ticket_id = await queued_ticket(office)
    await chat_message(office)
    await office.scheduler.tick()
    assert ([w.ticket_id for w in await office.wakes.pending()], started_kinds(office)) == ([ticket_id], ["chat"])


# ---- AC-3: the exit once idle ------------------------------------------------------------------------------------


async def test_ac3_the_office_exits_for_a_restart_when_the_last_run_ends(office, runtime, restart, supervised) -> None:
    await running_tickets(office, runtime, 1)
    await restart.request(graceful=True)
    await finish_all(office, runtime)
    await restart.tick()
    assert (office.exit_requested.is_set(), office.exit_code) == (True, RESTART_EXIT)


async def test_ac3_a_chat_run_still_going_keeps_the_office_up(office, runtime, restart, supervised) -> None:
    await restart.request(graceful=True)
    await chat_message(office)
    await office.scheduler.tick()
    await until(lambda: runtime.active == 1)
    await restart.tick()
    assert office.exit_requested.is_set() is False


async def test_ac3_the_office_exits_once_the_last_chat_run_ends(office, runtime, restart, supervised) -> None:
    await restart.request(graceful=True)
    await chat_message(office)
    await office.scheduler.tick()
    await finish_all(office, runtime)
    await restart.tick()
    assert office.exit_code == RESTART_EXIT


async def test_ac3_a_queued_ticket_runs_in_the_office_started_again(office, runtime, restart, supervised) -> None:
    await restart.request(graceful=True)
    ticket_id = await queued_ticket(office)
    await restart.tick()
    again = Office(Settings(data_dir=office.settings.data_dir, ai_review=False), runtime=FakeRuntime(scripts=[]))
    await again.open()
    try:
        started = await again.scheduler.tick()
        claimed = await again.db.fetchone("SELECT ticket_id FROM wake_requests WHERE run_id = ?", (started[0],))
    finally:
        await again.scheduler.wait_idle(timeout=10)
        await again.close()
    assert claimed["ticket_id"] == ticket_id


# ---- AC-4 / AC-9 / AC-11: the CLI -------------------------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def served(office: Office, restart: RestartService) -> AsyncIterator[int]:
    """The office's web API on a free loopback port, the token where `mimions restart` reads it."""
    secrets = office.settings.data_dir / "secrets"
    secrets.mkdir(parents=True, exist_ok=True)
    (secrets / "web_token").write_text(TOKEN, encoding="utf-8")
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(office, TOKEN), host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    task = asyncio.create_task(server.serve())
    await until(lambda: server.started)
    yield port
    server.should_exit = True
    await task


def restart_args(office: Office, port: int, *, graceful: bool) -> argparse.Namespace:
    return argparse.Namespace(home=str(office.settings.data_dir), port=port, graceful=graceful)


async def test_ac4_cli_graceful_prints_the_runs_waited_for(office, runtime, served, supervised, capsys) -> None:
    await running_tickets(office, runtime, 1)
    code = await asyncio.to_thread(cmd_restart, restart_args(office, served, graceful=True))
    assert (code, capsys.readouterr().out.strip()) == (0, "Chờ 1 lượt xong để khởi động lại")


async def test_ac4_cli_graceful_puts_the_office_in_waiting(office, runtime, served, supervised) -> None:
    await running_tickets(office, runtime, 1)
    await asyncio.to_thread(cmd_restart, restart_args(office, served, graceful=True))
    assert office.restart.status()["pending"] is True


async def test_ac4_cli_graceful_with_no_run_restarts_at_the_next_tick(office, served, supervised, capsys) -> None:
    await asyncio.to_thread(cmd_restart, restart_args(office, served, graceful=True))
    await office.restart.tick()
    assert (capsys.readouterr().out.strip(), office.exit_code) == ("Không còn lượt nào: khởi động lại ngay", RESTART_EXIT)


async def test_ac9_cli_without_graceful_cuts_the_run_and_restarts(office, runtime, served, supervised) -> None:
    [ticket_id] = await running_tickets(office, runtime, 1)
    code = await asyncio.to_thread(cmd_restart, restart_args(office, served, graceful=False))
    assert (code, office.exit_code, CUT_NOTE in await comment_bodies(office, ticket_id)) == (0, RESTART_EXIT, True)


async def test_ac9_cli_without_graceful_while_waiting_cuts_at_once(office, runtime, served, supervised) -> None:
    await running_tickets(office, runtime, 1)
    await office.restart.request(graceful=True)
    await asyncio.to_thread(cmd_restart, restart_args(office, served, graceful=False))
    assert office.exit_code == RESTART_EXIT


async def test_ac11_cli_prints_the_error_when_the_office_is_not_supervised(office, served, unsupervised, capsys) -> None:
    code = await asyncio.to_thread(cmd_restart, restart_args(office, served, graceful=True))
    assert (code, "mimions supervise" in capsys.readouterr().out) == (1, True)


async def test_ac11_cli_says_the_office_is_not_running(tmp_path, capsys) -> None:
    home = tmp_path / "home"
    (home / "secrets").mkdir(parents=True)
    (home / "secrets" / "web_token").write_text(TOKEN, encoding="utf-8")
    code = await asyncio.to_thread(cmd_restart, argparse.Namespace(home=str(home), port=free_port(), graceful=True))
    assert (code, "office không chạy" in capsys.readouterr().out) == (1, True)


# ---- AC-5: cancel ------------------------------------------------------------------------------------------------


async def test_ac5_cancel_clears_the_wait_and_queued_tickets_start(office, runtime, web, supervised) -> None:
    await web.post("/api/restart", json={"mode": "graceful"})
    await queued_ticket(office)
    response = await web.delete("/api/restart")
    started = await office.scheduler.tick()
    assert (response.json()["pending"], office.scheduler.hold, len(started)) == (False, None, 1)


async def test_ac5_cancel_without_a_wait_is_refused(web, supervised) -> None:
    response = await web.delete("/api/restart")
    assert (response.status_code, response.json()["error"]) == (409, "không có lần khởi động lại nào đang chờ")


async def test_ac5_the_bus_tells_the_page_when_the_wait_is_cancelled(office, restart, supervised) -> None:
    await restart.request(graceful=True)
    async with office.bus.subscribe() as queue:
        await restart.cancel()
        published = [queue.get_nowait() for _ in range(queue.qsize())]
    assert [e.data["pending"] for e in published if e.kind == "office.restart"] == [False]


# ---- AC-6 / AC-7 / AC-13: the wait limit -------------------------------------------------------------------------


async def test_ac6_one_second_before_the_limit_is_not_overdue(office, runtime, restart, clock, supervised) -> None:
    await running_tickets(office, runtime, 1)
    await restart.request(graceful=True)
    clock.now += 10 * 60 - 1
    await restart.tick()
    assert restart.status()["overdue"] is False


async def test_ac6_at_the_limit_the_wait_is_overdue(office, runtime, restart, clock, supervised) -> None:
    await running_tickets(office, runtime, 1)
    await restart.request(graceful=True)
    clock.now += 10 * 60
    await restart.tick()
    assert restart.status()["overdue"] is True


async def test_ac6_overdue_cuts_no_run(office, runtime, restart, clock, supervised) -> None:
    await running_tickets(office, runtime, 1)
    await restart.request(graceful=True)
    clock.now += 60 * 60
    await restart.tick()
    assert (office.exit_requested.is_set(), len(office.scheduler.busy())) == (False, 1)


async def test_ac7_extend_moves_the_deadline_from_now(office, runtime, web, clock, supervised) -> None:
    await running_tickets(office, runtime, 1)
    await web.post("/api/restart", json={"mode": "graceful"})
    clock.now += 11 * 60
    state = (await web.post("/api/restart/extend")).json()
    assert (state["deadline"], state["overdue"]) == (clock.now + 10 * 60, False)


async def test_ac7_after_extend_overdue_comes_back_at_the_new_deadline(office, runtime, restart, clock, supervised) -> None:
    await running_tickets(office, runtime, 1)
    await restart.request(graceful=True)
    clock.now += 10 * 60
    await restart.extend()
    clock.now += 10 * 60 - 1
    before = restart.status()["overdue"]
    clock.now += 1
    assert (before, restart.status()["overdue"]) == (False, True)


async def test_ac7_extend_without_a_wait_is_refused(web, supervised) -> None:
    assert (await web.post("/api/restart/extend")).status_code == 409


async def test_ac13_the_wait_limit_is_saved_in_the_config(office, web) -> None:
    response = await web.post("/api/setup/restart", json={"wait_min": 5})
    saved = yaml.safe_load(office.settings.config_path.read_text(encoding="utf-8"))
    assert (response.status_code, office.settings.restart_wait_min, saved["restart_wait_min"]) == (200, 5, 5)


async def test_ac13_a_five_minute_limit_is_overdue_at_five_minutes(office, runtime, restart, clock, supervised) -> None:
    office.settings.restart_wait_min = 5
    await running_tickets(office, runtime, 1)
    await restart.request(graceful=True)
    clock.now += 5 * 60 - 1
    before = restart.status()["overdue"]
    clock.now += 1
    assert (before, restart.status()["overdue"]) == (False, True)


@pytest.mark.parametrize("wait_min", [0, -3])
async def test_ac13_a_limit_not_above_zero_is_refused(office, web, wait_min) -> None:
    response = await web.post("/api/setup/restart", json={"wait_min": wait_min})
    assert (response.status_code, office.settings.restart_wait_min) == (422, 10)


# ---- AC-8: cut now ---------------------------------------------------------------------------------------------


async def test_ac8_cut_now_comments_on_every_ticket_cut_and_exits(office, runtime, web, supervised) -> None:
    first, second = await running_tickets(office, runtime, 2)
    await web.post("/api/restart", json={"mode": "now"})
    noted = [CUT_NOTE in await comment_bodies(office, t) for t in (first, second)]
    assert (noted, office.exit_code) == ([True, True], RESTART_EXIT)


async def test_ac8_cut_now_queues_a_recovery_wake_for_the_ticket(office, runtime, restart, supervised) -> None:
    [ticket_id] = await running_tickets(office, runtime, 1)
    await restart.request(graceful=False)
    [wake] = await office.wakes.pending()
    assert (wake.ticket_id, [r.get("recovery") for r in wake.payload["reasons"]]) == (ticket_id, [True])


async def test_ac8_cut_now_with_only_a_chat_run_comments_on_no_ticket(office, runtime, restart, supervised) -> None:
    await chat_message(office)
    await office.scheduler.tick()
    await restart.request(graceful=False)
    comments = await office.db.fetchone("SELECT COUNT(*) AS n FROM comments WHERE body = ?", (CUT_NOTE,))
    assert (comments["n"], office.exit_code) == (0, RESTART_EXIT)


# ---- AC-10 / AC-11: not under the supervisor ---------------------------------------------------------------------


async def test_ac10_status_says_the_office_is_not_supervised(web, unsupervised) -> None:
    assert (await web.get("/api/restart")).json()["supervised"] is False


@pytest.mark.parametrize("mode", ["graceful", "now"])
async def test_ac11_a_request_is_refused_and_nothing_held(office, web, unsupervised, mode) -> None:
    response = await web.post("/api/restart", json={"mode": mode})
    assert (response.status_code, office.scheduler.hold, office.exit_requested.is_set()) == (409, None, False)


async def test_ac11_after_a_refused_request_tickets_still_start(office, web, unsupervised) -> None:
    await web.post("/api/restart", json={"mode": "graceful"})
    await queued_ticket(office)
    assert len(await office.scheduler.tick()) == 1


# ---- AC-12: self-improvement leaves a person's wait alone ------------------------------------------------------


async def test_ac12_self_improvement_tick_keeps_a_persons_wait(office, restart, supervised) -> None:
    office.settings.self_improve.enabled = True
    await restart.request(graceful=True)
    await office.self_improve.tick()
    assert office.scheduler.hold is not None


async def test_ac12_self_improvement_off_keeps_a_persons_wait(office, restart, supervised) -> None:
    office.settings.self_improve.enabled = False
    await restart.request(graceful=True)
    await office.self_improve.tick()
    assert office.scheduler.hold is not None


# ---- the page: restartView (node) ------------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_ac1_ac5_ac6_ac10_restart_view_passes_its_node_tests() -> None:
    script = Path(__file__).parent / "js" / "restart.test.mjs"
    done = subprocess.run(["node", "--test", str(script)], capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0, done.stdout + done.stderr
