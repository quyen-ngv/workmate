"""AO-49: the sign-in and the API are checked before a ticket run; a ticket waits for a sign-in like for the network;
no new ticket run starts while the quota is almost used up. No real CLI or network: the sign-in commands answer
through a fake, the API probe goes to an `httpx.MockTransport`, the AI is a FakeRuntime, the time is passed in."""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import AsyncIterator
from datetime import timedelta

import httpx
import pytest

from minions.app import Office
from minions.config import Settings
from minions.domain.run import RunStatus, TurnResult, TurnStatus, Usage
from minions.domain.work import Ticket, TicketStatus
from minions.engine.scheduler import Scheduler
from minions.services.preflight import Preflight

from .fakes import FakeRuntime, TurnCtx
from .seed import seed_db
from .test_network_wait import CLAUDE_API, Road, at, comments, start

SIGNED_IN = '{"loggedIn": true, "authMethod": "claude.ai", "email": "lan@company.vn"}'
SIGNED_OUT = '{"loggedIn": false}'
OAUTH_EXPIRED = "API Error: 401 OAuth token has expired. Please run /login"


class Cli:
    """The sign-in commands: `claude auth status` prints `claude`, `kiro-cli whoami` exits with `kiro_code`."""

    def __init__(self, claude: str = SIGNED_IN, kiro_code: int = 0, failure: Exception | None = None) -> None:
        self.claude = claude
        self.kiro_code = kiro_code
        self.failure = failure
        self.asked: list[list[str]] = []
        self.envs: list[dict[str, str]] = []

    def __call__(self, argv: list[str], env: dict[str, str]) -> tuple[int, str]:
        self.asked.append(argv[1:])
        self.envs.append(env)
        if self.failure is not None:
            raise self.failure
        if argv[1:] == ["whoami"]:
            return self.kiro_code, ""
        return 0, self.claude


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
def cli() -> Cli:
    return Cli()


@pytest.fixture
def road() -> Road:
    return Road(up=("https://",))


@pytest.fixture
async def office(tmp_path, monkeypatch, runtime, cli, road) -> AsyncIterator[Office]:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    values = {"approval_wait_s": 0.05, "corrective_turns": 0, "transient_retry_delays_s": [0, 0, 0]}
    o = Office(Settings(data_dir=tmp_path / "home", claude_cli_path="claude", kiro_cli_path="kiro-cli", **values), runtime=runtime)
    o.preflight = Preflight(o, run=cli, transport=httpx.MockTransport(road))
    seed_db(o.settings.db_path)
    await o.open()
    await o.start_notifier()
    yield o
    await o.close()


async def ticket_runs(office: Office, ticket: Ticket) -> list:
    return await office.runs.for_ticket(ticket.id)


async def sign_in_wake(office: Office, ticket: Ticket):
    [wake] = [w for w in await office.wakes.sign_in_waits() if w.ticket_id == ticket.id]
    return wake


def auth_error_after_cost(cost: float):
    async def script(ctx: TurnCtx) -> TurnResult:
        await ctx.sink("text", {"text": "Đang sửa executor."})
        return TurnResult(status=TurnStatus.ERROR, error=OAUTH_EXPIRED, usage=Usage(input_tokens=1200), cost_usd=cost)

    return script


async def signed_out_waiting(office: Office, cli: Cli) -> Ticket:
    """A ticket held by the check before its first run: Claude is not signed in."""
    cli.claude = SIGNED_OUT
    return await start(office)


async def chat_with_minions(office: Office) -> None:
    actor = await office.ensure_ai()
    conversation = await office.chat.dm(actor.id)
    await office.chat.post_user(conversation.id, "Hôm nay còn ticket nào chờ không?")
    await office.scheduler.wait_idle(timeout=30)


async def chat_runs(office: Office) -> list:
    rows = await office.db.fetchall("SELECT id FROM runs WHERE kind = 'chat'")
    return list(rows)


# ---- AC-1: not signed in → no run, the ticket says why and how to sign in -----------------------------------------


async def test_ac1_claude_not_signed_in_starts_no_run(office: Office, runtime: FakeRuntime, cli: Cli) -> None:
    cli.claude = SIGNED_OUT

    ticket = await start(office)

    assert await ticket_runs(office, ticket) == []
    assert runtime.specs == []


async def test_ac1_claude_not_signed_in_comment_names_sign_in_command(office: Office, cli: Cli) -> None:
    cli.claude = SIGNED_OUT

    ticket = await start(office)

    said = await comments(office, ticket.id)
    assert "Claude trên máy chạy office chưa đăng nhập" in said
    assert "`claude rồi gõ /login`" in said


async def test_ac1_kiro_whoami_fails_starts_no_run_and_names_kiro_login(office: Office, runtime: FakeRuntime, cli: Cli) -> None:
    cli.kiro_code = 1

    ticket = await start(office, model="kiro")

    assert runtime.specs == []
    assert "`kiro-cli login`" in await comments(office, ticket.id)


@pytest.mark.parametrize(
    ("answer", "failure", "api_key"),
    [
        ("Usage: claude [options] [command]", None, None),  # a CLI from before `auth status`
        ("", FileNotFoundError("claude"), None),  # no CLI on this machine
        (SIGNED_OUT, None, "sk-ant-test-key"),  # signed in with a key
    ],
)
async def test_ac1_sign_in_unknown_runs_ticket(office: Office, runtime: FakeRuntime, cli: Cli, monkeypatch, answer, failure, api_key) -> None:
    cli.claude, cli.failure = answer, failure
    if api_key:
        monkeypatch.setenv("ANTHROPIC_API_KEY", api_key)

    await start(office)

    assert len(runtime.specs) == 1


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired(["claude", "auth", "status"], 10), PermissionError("access denied")])
async def test_ac1_sign_in_check_fails_runs_ticket_without_comment(office: Office, runtime: FakeRuntime, cli: Cli, failure) -> None:
    cli.failure = failure

    ticket = await start(office)

    assert len(runtime.specs) == 1
    assert "chưa đăng nhập" not in await comments(office, ticket.id)


# ---- AC-2: signed in again → the ticket runs by itself ----------------------------------------------------------------


async def test_ac2_signed_in_after_60s_runs_ticket_marked_after_sign_in(office: Office, runtime: FakeRuntime, cli: Cli) -> None:
    ticket = await signed_out_waiting(office, cli)
    wake = await sign_in_wake(office, ticket)
    cli.claude = SIGNED_IN

    await office.network_wait.poll(at(wake.payload["sign_in"]["since"]) + timedelta(seconds=60))
    await office.scheduler.wait_idle(timeout=30)

    [run] = await ticket_runs(office, ticket)
    claimed = await office.db.fetchone("SELECT payload_json FROM wake_requests WHERE run_id = ?", (run.id,))
    assert len(runtime.specs) == 1
    assert json.loads(claimed["payload_json"])["after_sign_in"] is True


async def test_ac2_check_after_59s_keeps_ticket_waiting(office: Office, runtime: FakeRuntime, cli: Cli) -> None:
    ticket = await signed_out_waiting(office, cli)
    wake = await sign_in_wake(office, ticket)
    cli.claude = SIGNED_IN

    await office.network_wait.poll(at(wake.payload["sign_in"]["since"]) + timedelta(seconds=59))
    await office.scheduler.wait_idle(timeout=30)

    assert runtime.specs == []
    assert [w.id for w in await office.wakes.sign_in_waits()] == [wake.id]


async def test_ac2_paused_ticket_no_longer_waits_for_sign_in(office: Office, cli: Cli) -> None:
    ticket = await signed_out_waiting(office, cli)

    await office.stages.pause(ticket.key, by="user")

    assert await office.wakes.sign_in_waits() == []


async def test_ac2_retry_by_a_person_runs_at_once(office: Office, runtime: FakeRuntime, cli: Cli) -> None:
    ticket = await signed_out_waiting(office, cli)
    cli.claude = SIGNED_IN  # the person signed in, then pressed "Làm lại" within the 60 s

    await office.stages.retry(ticket.key, by="user")
    await office.scheduler.wait_idle(timeout=30)

    assert len(runtime.specs) == 1
    assert await office.wakes.sign_in_waits() == []


# ---- AC-3: 24 hours without a sign-in → a person -----------------------------------------------------------------------


async def test_ac3_waiting_25h_moves_to_review_and_says_24_hours(office: Office, cli: Cli) -> None:
    ticket = await signed_out_waiting(office, cli)
    wake = await sign_in_wake(office, ticket)

    await office.network_wait.poll(at(wake.payload["sign_in"]["since"]) + timedelta(hours=25))

    assert (await office.tickets.get(ticket.id)).status == TicketStatus.IN_REVIEW
    assert "đã chờ đăng nhập Claude quá 24 giờ" in await comments(office, ticket.id)
    assert await office.wakes.sign_in_waits() == []


@pytest.mark.parametrize(("waited", "expected"), [(timedelta(hours=23, minutes=59), TicketStatus.TODO), (timedelta(hours=24), TicketStatus.IN_REVIEW)])
async def test_ac3_sign_in_wait_limit_24h_boundary(office: Office, cli: Cli, waited: timedelta, expected: TicketStatus) -> None:
    ticket = await signed_out_waiting(office, cli)
    wake = await sign_in_wake(office, ticket)

    await office.network_wait.poll(at(wake.payload["sign_in"]["since"]) + waited)

    assert (await office.tickets.get(ticket.id)).status == expected


async def test_ac3_still_signed_out_next_check_in_60s(office: Office, cli: Cli) -> None:
    ticket = await signed_out_waiting(office, cli)
    wake = await sign_in_wake(office, ticket)
    now = at(wake.payload["sign_in"]["since"]) + timedelta(hours=23, minutes=59)

    await office.network_wait.poll(now)

    assert at((await sign_in_wake(office, ticket)).not_before) == now + timedelta(seconds=60)


# ---- AC-4: the run right after a sign-in wait fails to sign in again → a person ----------------------------------------


async def test_ac4_auth_error_right_after_sign_in_wait_moves_to_review(office: Office, runtime: FakeRuntime, cli: Cli) -> None:
    ticket = await signed_out_waiting(office, cli)
    wake = await sign_in_wake(office, ticket)
    cli.claude = SIGNED_IN
    runtime.scripts += [auth_error_after_cost(0.4)]

    await office.network_wait.poll(at(wake.payload["sign_in"]["since"]) + timedelta(seconds=60))
    await office.scheduler.wait_idle(timeout=30)

    assert (await office.tickets.get(ticket.id)).status == TicketStatus.IN_REVIEW
    assert await office.wakes.sign_in_waits() == []


async def test_ac4_auth_error_of_an_ordinary_run_waits_for_sign_in(office: Office, runtime: FakeRuntime) -> None:
    runtime.scripts += [auth_error_after_cost(0.4)]

    ticket = await start(office)

    assert ticket.status == TicketStatus.TODO
    assert (await sign_in_wake(office, ticket)).payload["sign_in"]["runtime"] == "Claude"


# ---- AC-5: the API does not answer → no run, the ticket waits for the network ------------------------------------------


async def test_ac5_api_unreachable_holds_ticket_for_network(office: Office, runtime: FakeRuntime, road: Road) -> None:
    road.up = ()

    ticket = await start(office)

    [wake] = await office.wakes.network_waits()
    assert runtime.specs == []
    assert ticket.status == TicketStatus.TODO
    assert wake.payload["network"]["api"] == CLAUDE_API


async def test_ac5_api_unreachable_comment_says_waiting_for_network(office: Office, road: Road) -> None:
    road.up = ()

    ticket = await start(office)

    said = await comments(office, ticket.id)
    assert "⏳ Chờ mạng, thử lại lúc" in said
    assert f"không gọi được {CLAUDE_API} (ConnectError" in said


async def test_ac5_api_answers_401_runs_ticket(office: Office, runtime: FakeRuntime, road: Road) -> None:
    road.status = 401

    await start(office)

    assert len(runtime.specs) == 1


# ---- AC-6: one check per runtime for the tickets of the same 60 s -----------------------------------------------------


async def test_ac6_three_tickets_one_sign_in_check_and_one_probe(office: Office, cli: Cli, road: Road) -> None:
    await start(office, "Export CSV")
    await start(office, "Import CSV")
    await start(office, "Báo cáo tháng")

    assert cli.asked == [["auth", "status"]]
    assert road.asked == [CLAUDE_API]


@pytest.mark.parametrize(("later", "checks"), [(59, 1), (60, 2)])
async def test_ac6_answer_kept_60s(office: Office, cli: Cli, later: int, checks: int) -> None:
    await office.preflight.check("Claude", now=1_797_730_000)

    await office.preflight.check("Claude", now=1_797_730_000 + later)

    assert len(cli.asked) == checks


# ---- AC-7: a chat is never checked ----------------------------------------------------------------------------------


async def test_ac7_chat_runs_while_not_signed_in_without_check(office: Office, cli: Cli) -> None:
    cli.claude = SIGNED_OUT

    await chat_with_minions(office)

    assert len(await chat_runs(office)) == 1
    assert cli.asked == []


async def test_ac7_chat_runs_while_api_unreachable_without_probe(office: Office, road: Road) -> None:
    road.up = ()

    await chat_with_minions(office)

    assert len(await chat_runs(office)) == 1
    assert road.asked == []


# ---- AC-8: a rate limit mid-run stops the run and waits what the API says (regression) --------------------------------


def rate_limited(text: str):
    async def script(ctx: TurnCtx) -> TurnResult:
        return TurnResult(status=TurnStatus.ERROR, error=text)

    return script


async def test_ac8_rate_limit_retry_after_120s_stops_run_and_waits_120s(office: Office, runtime: FakeRuntime) -> None:
    runtime.scripts += [rate_limited("rate_limit_error: retry after 120 seconds")]
    before = time.time()

    ticket = await start(office)

    [run] = await ticket_runs(office, ticket)
    wake = await office.wakes.pending_for(run.actor_id, ticket.id)
    assert (len(runtime.specs), run.status, run.error) == (1, RunStatus.FAILED, "rate limited")
    assert at(wake.not_before).timestamp() >= int(before) + 120


async def test_ac8_rate_limit_without_wait_waits_rate_limit_wait_s(office: Office, runtime: FakeRuntime) -> None:
    office.settings.rate_limit_wait_s = 300
    runtime.scripts += [rate_limited("API Error: 429 Too Many Requests")]
    before = time.time()

    ticket = await start(office)

    [run] = await ticket_runs(office, ticket)
    wake = await office.wakes.pending_for(run.actor_id, ticket.id)
    assert len(runtime.specs) == 1
    assert at(wake.not_before).timestamp() >= int(before) + 300


# ---- AC-9: an auth error mid-run ends the run as "auth" with its cost, the ticket waits for a sign-in ----------------


async def test_ac9_auth_error_after_cost_records_auth_and_cost(office: Office, runtime: FakeRuntime) -> None:
    runtime.scripts += [auth_error_after_cost(1.25)]

    ticket = await start(office)

    [run] = await ticket_runs(office, ticket)
    assert (run.status, run.error_kind, run.cost_usd) == (RunStatus.FAILED, "auth", 1.25)
    assert len(runtime.specs) == 1


async def test_ac9_auth_error_ticket_waits_for_sign_in_with_note(office: Office, runtime: FakeRuntime) -> None:
    runtime.scripts += [auth_error_after_cost(1.25)]

    ticket = await start(office)

    assert len(await office.wakes.sign_in_waits()) == 1
    assert "🔑 Chờ đăng nhập: office kiểm lại mỗi 60 giây" in await comments(office, ticket.id)


async def test_ac9_auth_error_of_a_paused_ticket_does_not_wait_for_sign_in(office: Office, runtime: FakeRuntime) -> None:
    async def paused_then_signed_out(ctx: TurnCtx) -> TurnResult:
        await office.db.execute("UPDATE tickets SET paused = 1")
        return TurnResult(status=TurnStatus.ERROR, error=OAUTH_EXPIRED, usage=Usage(input_tokens=1200), cost_usd=0.3)

    runtime.scripts += [paused_then_signed_out]

    await start(office)

    assert await office.wakes.sign_in_waits() == []


# ---- AC-10 / AC-11: the quota almost used up starts no new ticket run until its reset ---------------------------------


def warning(utilization: float, resets_in_s: float) -> dict:
    return {"status": "allowed_warning", "kind": "five_hour", "utilization": utilization, "resets_at": int(time.time() + resets_in_s)}


async def test_ac10_quota_97_percent_holds_ticket_run(office: Office, runtime: FakeRuntime) -> None:
    office.scheduler.observe_rate_limit(warning(0.97, 3600))

    ticket = await start(office)

    assert await ticket_runs(office, ticket) == []


async def test_ac10_quota_97_percent_chat_still_runs(office: Office) -> None:
    office.scheduler.observe_rate_limit(warning(0.97, 3600))

    await chat_with_minions(office)

    assert len(await chat_runs(office)) == 1


@pytest.mark.parametrize(("utilization", "runs"), [(0.95, 0), (0.94, 1)])
async def test_ac10_quota_hold_threshold_95_percent(office: Office, runtime: FakeRuntime, utilization: float, runs: int) -> None:
    office.scheduler.observe_rate_limit(warning(utilization, 3600))

    await start(office)

    assert len(runtime.specs) == runs


async def test_quota_hold_share_comes_from_the_settings(office: Office, runtime: FakeRuntime) -> None:
    office.settings.quota_hold = 0.99
    office.scheduler.observe_rate_limit(warning(0.97, 3600))

    await start(office)

    assert len(runtime.specs) == 1


async def test_saved_quota_is_judged_again_with_a_new_share_after_restart(office: Office, runtime: FakeRuntime) -> None:
    office.scheduler.observe_rate_limit(warning(0.97, 3600))  # held at the default 0.95
    office.settings.quota_hold = 0.99
    office.scheduler = Scheduler(office, office.settings.max_concurrent_runs)

    await start(office)

    assert len(runtime.specs) == 1


async def test_ac10_quota_97_percent_after_reset_runs_ticket(office: Office, runtime: FakeRuntime) -> None:
    office.scheduler.observe_rate_limit(warning(0.97, -1))

    await start(office)

    assert len(runtime.specs) == 1


async def test_ac10_report_without_utilization_keeps_hold(office: Office, runtime: FakeRuntime) -> None:
    office.scheduler.observe_rate_limit(warning(0.97, 3600))
    office.scheduler.observe_rate_limit({"status": "allowed", "kind": "five_hour", "utilization": None, "resets_at": int(time.time() + 3600)})

    await start(office)

    assert runtime.specs == []


async def test_ac10_report_below_95_percent_lifts_hold(office: Office, runtime: FakeRuntime) -> None:
    office.scheduler.observe_rate_limit(warning(0.97, 3600))
    office.scheduler.observe_rate_limit(warning(0.40, 3600))

    await start(office)

    assert len(runtime.specs) == 1


async def test_ac11_hold_survives_restart_after_report_without_utilization(office: Office, runtime: FakeRuntime) -> None:
    office.scheduler.observe_rate_limit(warning(0.97, 3600))
    office.scheduler.observe_rate_limit({"status": "allowed", "kind": "five_hour", "utilization": None, "resets_at": int(time.time() + 3600)})
    office.scheduler = Scheduler(office, office.settings.max_concurrent_runs)

    await start(office)

    assert runtime.specs == []


async def test_ac11_saved_quota_97_percent_holds_ticket_run_after_restart(office: Office, runtime: FakeRuntime) -> None:
    office.scheduler.observe_rate_limit(warning(0.97, 3600))
    office.scheduler = Scheduler(office, office.settings.max_concurrent_runs)

    ticket = await start(office)

    assert await ticket_runs(office, ticket) == []


async def test_ac11_broken_quota_file_runs_ticket_after_restart(office: Office, runtime: FakeRuntime) -> None:
    (office.settings.data_dir / "quota.json").write_text("{not json", encoding="utf-8")
    office.scheduler = Scheduler(office, office.settings.max_concurrent_runs)

    await start(office)

    assert len(runtime.specs) == 1
