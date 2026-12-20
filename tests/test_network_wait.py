"""AO-36: a turn that failed for the network after every retry waits for the network, then runs again by itself.
No real network: the probe goes to an `httpx.MockTransport`, the AI is a FakeRuntime, the time is passed in."""

from __future__ import annotations

import ssl
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from minions.app import Office
from minions.config import Settings
from minions.domain.run import TurnResult, TurnStatus, Usage, WakeRequest, WakeSource
from minions.domain.work import Ticket, TicketStatus

from .fakes import FakeRuntime, TurnCtx
from .seed import seed_db

FETCH_FAILED = "TypeError: fetch failed"
INIT_TIMEOUT = "Exception: Control request timeout: initialize"
CLAUDE_API = "https://api.anthropic.com"
KIRO_API = "https://q.us-east-1.amazonaws.com"


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
async def office(tmp_path, runtime) -> AsyncIterator[Office]:
    values = {"approval_wait_s": 0.05, "corrective_turns": 0, "transient_retry_delays_s": [0, 0, 0]}
    o = Office(Settings(data_dir=tmp_path / "home", **values), runtime=runtime)
    seed_db(o.settings.db_path)
    await o.open()
    await o.start_notifier()
    yield o
    await o.close()


class Road:
    """The road to the API addresses: answers `status` for the hosts in `up`, raises `failure` for the others."""

    def __init__(self, up: tuple[str, ...] = (), status: int = 200, failure: Exception | None = None) -> None:
        self.up = up
        self.status = status
        self.failure = failure or httpx.ConnectError("[Errno 11001] getaddrinfo failed")
        self.asked: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(str(request.url).rstrip("/"))
        if any(str(request.url).startswith(url) for url in self.up):
            return httpx.Response(self.status)
        raise self.failure


def use_road(office: Office, road: Road) -> None:
    office.network_wait.transport = httpx.MockTransport(road)


def error(text: str):
    async def script(ctx: TurnCtx) -> TurnResult:
        return TurnResult(status=TurnStatus.ERROR, error=text)

    return script


def cut_off_during(command: str):
    async def script(ctx: TurnCtx) -> TurnResult:
        await ctx.sink("tool_use", {"tool": "Bash", "input": {"command": command}, "id": "t1"})
        return TurnResult(status=TurnStatus.ERROR, error=FETCH_FAILED, session_id="sess-A", usage=Usage(input_tokens=50))

    return script


async def ai_error(ctx: TurnCtx) -> TurnResult:
    await ctx.sink("text", {"text": "Sửa executor."})
    return TurnResult(status=TurnStatus.ERROR, error="Exception: CLI process exited")


async def start(office: Office, title: str = "Export CSV", *, model: str | None = None) -> Ticket:
    """A quick-flow ticket started on its own team (the team's model picks the runtime), its runs done."""
    team = await office.teams.create_team(f"Team {title}", jira_project_key=title[:3].lower())
    if model:
        team.settings.model = model
        await office.teams.update_team(team)
    ticket = await office.tickets.create(title, description="x")
    await office.stages.start(ticket.key, template="quick", by="user", team_id=team.id)
    await office.scheduler.wait_idle(timeout=60)
    return await office.tickets.get(ticket.id)


async def waiting(office: Office, title: str = "Export CSV", *, model: str | None = None) -> Ticket:
    """A ticket whose turn failed for the network 4 times (1 + 3 retries): it waits for the network."""
    office.runtime.scripts += [error(FETCH_FAILED)] * 4
    return await start(office, title, model=model)


async def network_wake(office: Office, ticket: Ticket) -> WakeRequest:
    [wake] = [w for w in await office.wakes.network_waits() if w.ticket_id == ticket.id]
    return wake


async def last_due(office: Office) -> datetime:
    """The latest next-probe time of the tickets waiting for the network: every probe is due then."""
    return max(at(w.not_before) for w in await office.wakes.network_waits())


def at(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


def local_hhmm(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone().strftime("%H:%M")


async def comments(office: Office, ticket_id: int) -> str:
    return "\n".join(c.body for c in await office.tickets.comments(ticket_id, limit=50))


# ---- AC-1: out of retries for the network → waits for the network ------------------------------------------------


async def test_ac1_network_failure_after_three_retries_waits_for_network(office: Office) -> None:
    before = datetime.now().astimezone()

    ticket = await waiting(office)

    wake = await network_wake(office, ticket)
    assert ticket.status == TicketStatus.TODO
    assert wake.payload["network"]["api"] == CLAUDE_API
    assert before + timedelta(seconds=59) <= at(wake.not_before) <= datetime.now().astimezone() + timedelta(seconds=61)
    assert f"Chờ mạng, thử lại lúc {local_hhmm(wake.not_before)}" in await comments(office, ticket.id)


async def test_ac1_third_retry_succeeds_no_network_wait(office: Office) -> None:
    office.runtime.scripts += [error(FETCH_FAILED)] * 3

    await start(office)

    assert await office.wakes.network_waits() == []


# ---- AC-2: the status says "chờ mạng, thử lại lúc HH:MM" ------------------------------------------------------------


async def test_ac2_waiting_ticket_status_says_retry_time(office: Office) -> None:
    ticket = await waiting(office)
    wake = await network_wake(office, ticket)
    await office.wakes.delay_network([wake.id], "2026-12-19T03:31:00+00:00")

    status = await office.stages.status(ticket.key)

    assert status["status"] == "waiting_network"
    assert status["status_label"] == f"chờ mạng, thử lại lúc {local_hhmm('2026-12-19T03:31:00+00:00')}"


def test_ac2_team_pane_shows_retry_label_with_grey_dot() -> None:
    static = Path(__file__).resolve().parents[1] / "src" / "minions" / "web" / "static" / "team"
    js = (static / "team.js").read_text(encoding="utf-8")
    css = (static / "team.css").read_text(encoding="utf-8")

    says_more = js[js.index("function labelSaysMore(") :].split("\n}\n")[0]

    assert 't.status === "waiting_network"' in says_more
    assert ".dot.waiting_network { background: var(--muted); }" in css


async def test_ac2_ordinary_wake_stays_queued(office: Office) -> None:
    ticket = await start(office)
    await office.wakes.enqueue(ticket.assignee_actor_id, WakeSource.MANUAL, ticket_id=ticket.id, payload={"retry": True})

    status = await office.stages.status(ticket.key)

    assert status["status"] == "queued"


# ---- AC-3: the probe reaches the API → the ticket runs again, resuming its session --------------------------------


async def test_ac3_probe_ok_runs_ticket_with_resume_note(office: Office, runtime: FakeRuntime) -> None:
    runtime.scripts += [cut_off_during("uv run pytest tests/test_x.py")] * 4
    ticket = await start(office)
    wake = await network_wake(office, ticket)
    use_road(office, Road(up=(CLAUDE_API,)))

    await office.network_wait.poll(at(wake.not_before))
    await office.scheduler.wait_idle(timeout=60)

    resumed = runtime.specs[-1]
    assert len(runtime.specs) == 5
    assert resumed.resume_session_id == "sess-A"
    assert "lost its connection to the API" in resumed.prompt
    assert "`uv run pytest tests/test_x.py`" in resumed.prompt


async def test_ac3_probe_answered_401_counts_as_network_back(office: Office, runtime: FakeRuntime) -> None:
    ticket = await waiting(office)
    wake = await network_wake(office, ticket)
    use_road(office, Road(up=(CLAUDE_API,), status=401))

    await office.network_wait.poll(at(wake.not_before))
    await office.scheduler.wait_idle(timeout=60)

    assert len(runtime.specs) == 5


# ---- AC-4: one probe per API address for every waiting ticket ------------------------------------------------------


async def test_ac4_two_tickets_same_api_one_probe(office: Office) -> None:
    await waiting(office, "Export CSV")
    await waiting(office, "Import CSV")
    road = Road(up=(CLAUDE_API,))
    use_road(office, road)

    await office.network_wait.poll(await last_due(office))

    assert road.asked == [CLAUDE_API]
    assert await office.wakes.network_waits() == []
    assert len(await office.wakes.pending(due_only=True)) == 2


async def test_ac4_only_tickets_of_the_api_that_answers_run(office: Office) -> None:
    await waiting(office, "Export CSV")
    kiro = await waiting(office, "Import CSV", model="kiro")
    use_road(office, Road(up=(CLAUDE_API,)))

    await office.network_wait.poll(await last_due(office))

    assert [w.ticket_id for w in await office.wakes.network_waits()] == [kiro.id]
    assert (await network_wake(office, kiro)).payload["network"]["api"] == KIRO_API


# ---- AC-5: the probe fails → the ticket keeps waiting, 60 s later ---------------------------------------------------


async def test_ac5_probe_fails_retry_time_moves_60s(office: Office) -> None:
    ticket = await waiting(office)
    wake = await network_wake(office, ticket)
    use_road(office, Road())
    now = at(wake.not_before) + timedelta(seconds=2)

    await office.network_wait.poll(now)

    moved = await network_wake(office, ticket)
    assert at(moved.not_before) == now.replace(microsecond=0) + timedelta(seconds=60)
    assert (await office.stages.status(ticket.key))["status_label"] == f"chờ mạng, thử lại lúc {local_hhmm(moved.not_before)}"


async def test_ac5_certificate_error_counts_as_network_down(office: Office) -> None:
    ticket = await waiting(office)
    wake = await network_wake(office, ticket)
    use_road(office, Road(failure=ssl.SSLCertVerificationError("certificate verify failed")))
    now = at(wake.not_before)

    await office.network_wait.poll(now)

    assert at((await network_wake(office, ticket)).not_before) == now.replace(microsecond=0) + timedelta(seconds=60)


async def test_ac5_not_due_yet_is_not_probed(office: Office) -> None:
    ticket = await waiting(office)
    wake = await network_wake(office, ticket)
    road = Road()
    use_road(office, road)

    await office.network_wait.poll(at(wake.not_before) - timedelta(seconds=30))

    assert road.asked == []


# ---- AC-6: 24 hours without the network → a person looks at it ------------------------------------------------------


@pytest.mark.parametrize(("waited", "expected"), [(timedelta(hours=23, minutes=59), TicketStatus.TODO), (timedelta(hours=24), TicketStatus.IN_REVIEW)])
async def test_ac6_wait_limit_24h_boundary(office: Office, waited: timedelta, expected: TicketStatus) -> None:
    ticket = await waiting(office)
    wake = await network_wake(office, ticket)
    use_road(office, Road())

    await office.network_wait.poll(at(wake.payload["network"]["since"]) + waited)

    assert (await office.tickets.get(ticket.id)).status == expected


async def test_ac6_over_24h_moves_to_review_and_stops_probing(office: Office) -> None:
    ticket = await waiting(office)
    wake = await network_wake(office, ticket)
    road = Road()
    use_road(office, road)
    now = at(wake.payload["network"]["since"]) + timedelta(hours=25)

    await office.network_wait.poll(now)
    await office.network_wait.poll(now + timedelta(minutes=5))

    assert (await office.tickets.get(ticket.id)).status == TicketStatus.IN_REVIEW
    assert "chờ mạng quá 24 giờ" in await comments(office, ticket.id)
    assert await office.wakes.network_waits() == []
    assert road.asked == [CLAUDE_API]


# ---- AC-7: other failures do not wait for the network ---------------------------------------------------------------


async def test_ac7_runtime_start_failure_does_not_wait_for_network(office: Office, runtime: FakeRuntime) -> None:
    runtime.scripts += [error(INIT_TIMEOUT)] * 4

    ticket = await start(office)

    assert await office.wakes.network_waits() == []
    assert "Lượt chạy lỗi: Claude · lỗi khởi động" in await comments(office, ticket.id)


async def test_ac7_ai_failure_does_not_wait_for_network(office: Office, runtime: FakeRuntime) -> None:
    runtime.scripts += [ai_error]

    ticket = await start(office)

    assert await office.wakes.network_waits() == []
    assert (await office.stages.status(ticket.key))["status"] == "failed"


# ---- AC-8: paused or moved by a person → no longer waits -------------------------------------------------------------


async def test_ac8_paused_ticket_not_run_when_network_back(office: Office, runtime: FakeRuntime) -> None:
    ticket = await waiting(office)
    wake = await network_wake(office, ticket)
    use_road(office, Road(up=(CLAUDE_API,)))
    await office.stages.pause(ticket.key, by="user")

    await office.network_wait.poll(at(wake.not_before))
    await office.scheduler.wait_idle(timeout=60)

    assert len(runtime.specs) == 4
    assert await office.wakes.network_waits() == []


async def test_ac8_ticket_forced_to_review_drops_wait(office: Office, runtime: FakeRuntime) -> None:
    ticket = await waiting(office)
    wake = await network_wake(office, ticket)
    use_road(office, Road(up=(CLAUDE_API,)))
    await office.stages.force_status(ticket.key, TicketStatus.IN_REVIEW, "người xem", by="user")

    await office.network_wait.poll(at(wake.not_before))
    await office.scheduler.wait_idle(timeout=60)

    assert len(runtime.specs) == 4
    assert await office.wakes.network_waits() == []


# ---- AC-9: "Làm lại" runs at once ----------------------------------------------------------------------------------


async def test_ac9_retry_runs_at_once_without_network_wait(office: Office, runtime: FakeRuntime) -> None:
    ticket = await waiting(office)

    await office.stages.retry(ticket.key, by="user")
    await office.scheduler.wait_idle(timeout=60)

    assert len(runtime.specs) == 5
    assert await office.wakes.network_waits() == []


async def test_ac9_status_after_retry_is_not_waiting_network(office: Office) -> None:
    ticket = await waiting(office)

    await office.stages.retry(ticket.key, by="user")

    assert (await office.stages.status(ticket.key))["status"] == "queued"


# ---- the API address of each runtime -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("runtime_name", "env", "expected"),
    [
        ("Claude", {}, CLAUDE_API),
        ("Claude", {"ANTHROPIC_BASE_URL": "https://llm-proxy.company.vn/anthropic"}, "https://llm-proxy.company.vn/anthropic"),
        ("Kiro", {"ANTHROPIC_BASE_URL": "https://llm-proxy.company.vn/anthropic"}, KIRO_API),
    ],
)
def test_ac4_api_url_of_runtime(runtime_name: str, env: dict[str, Any], expected: str) -> None:
    from minions.engine import failures

    settings = Settings(data_dir="x")

    assert failures.api_url(runtime_name, settings.network_probe_urls, env) == expected


def test_ac4_api_url_missing_from_settings_falls_back_to_default() -> None:
    from minions.engine import failures

    only_kiro = {"Kiro": "https://q.eu-central-1.amazonaws.com"}

    assert failures.api_url("Claude", only_kiro, {}) == CLAUDE_API
